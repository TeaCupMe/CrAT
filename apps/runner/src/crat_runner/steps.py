"""Instrument operations for the scenario DSL."""

import operator
from contextlib import ExitStack
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, cast

from crat_contracts import scenario as dsl
from crat_scenario.requirements import uart_mode
from crat_scenario.source import MAX_BYTES
from crat_scenario.values import QUANTITY, REF, UNITS

from .bench import Bench
from .instruments import Capture, DriverError, Receiver, Sampling, SendDeadline, Waveform
from .report import StepResult
from .storage import MAX_RESULT
from .timing import DEFAULT_RATE

# Bounded post-deadline drain before a timeout breaks a chain. Never extends the verdict.
LATE_WINDOW_NS = 10_000_000

_COMPARISONS = {
    "eq": operator.eq,
    "ne": operator.ne,
    "lt": operator.lt,
    "le": operator.le,
    "gt": operator.gt,
    "ge": operator.ge,
}


class MissingObservation(ValueError):
    """A statically valid reference has no value on this execution path."""


def _comparable(value: Any) -> Any:
    # The C4 analyzer has already checked the dimensions and allowed operators.
    if isinstance(value, str) and (match := QUANTITY.fullmatch(value)):
        return Decimal(match[1]) * UNITS[match[2]]
    if isinstance(value, dict):
        mapping = cast(dict[str, Any], value)
        if "hex" not in mapping:
            return mapping
        data = mapping["hex"]
        if not isinstance(data, str):
            raise ValueError("Некорректная запись байтов")
        return bytes.fromhex(data)
    return value


def ns(duration: str) -> int:
    match = QUANTITY.fullmatch(duration)
    if not match:
        raise ValueError(f"Неизвестная длительность {duration}")
    return int(Decimal(match[1]) * UNITS[match[2]])


@dataclass
class Scope:
    names: dict[str, Any]
    prefix: str = ""
    receivers: dict[str, tuple[str, Receiver]] = field(
        default_factory=dict[str, tuple[str, Receiver]]
    )
    captures: dict[str, tuple[str, Capture | Sampling]] = field(
        default_factory=dict[str, tuple[str, Capture | Sampling]]
    )
    waves: dict[str, Waveform] = field(default_factory=dict[str, Waveform])

    def resolve(self, raw: Any) -> Any:
        if not isinstance(raw, str):
            return raw

        def lookup(key: str) -> Any:
            if key not in self.names:
                raise MissingObservation(f"Недоступно значение {key}")
            return self.names[key]

        if ref := REF.fullmatch(raw):
            return lookup(ref[1])
        if "${" not in raw:
            return raw
        # Nested calls may expand the same argument many times. Check size before joining.
        parts: list[str] = []
        used = cursor = 0
        for match in REF.finditer(raw):
            literal = raw[cursor : match.start()]
            item = str(lookup(match[1]))
            used += len(literal.encode()) + len(item.encode())
            if used > MAX_BYTES:
                raise TimeoutError("Превышен лимит подстановки")
            parts.extend((literal, item))
            cursor = match.end()
        if used + len(raw[cursor:].encode()) > MAX_BYTES:
            raise TimeoutError("Превышен лимит подстановки")
        parts.append(raw[cursor:])
        return "".join(parts)

    def matches(self, condition: dsl.Condition) -> bool:
        if isinstance(condition, str):
            value = self.resolve(condition)
            if not isinstance(value, bool):
                raise ValueError("Ожидается логическое значение")
            return value
        if isinstance(condition, dsl.AllOf):
            return all(self.matches(part) for part in condition.all)
        if isinstance(condition, dsl.AnyOf):
            return any(self.matches(part) for part in condition.any)
        left = _comparable(self.resolve(condition.left))
        right = _comparable(self.resolve(condition.right))
        return bool(_COMPARISONS[condition.operator](left, right))

    def child(self, args: dsl.CallArgs, path: str) -> "Scope":
        names = {k: v for k, v in self.names.items() if not k.startswith(("iteration.", "params."))}
        names.update({f"params.{k}": self.resolve(v) for k, v in args.args.items()})
        return Scope(names, path + ".")

    def instant(self, point: dsl.TimePoint) -> int:
        anchor = self.names.get("iteration." + point.after)
        if not isinstance(anchor, int):
            raise ValueError(f"Недоступно событие {point.after}")
        return anchor + ns(self.resolve(point.offset))

    def cancel(self, keep: frozenset[str] = frozenset()) -> None:
        with ExitStack() as pending:
            for handle in self.receivers.keys() - keep:
                pending.callback(self.receivers.pop(handle)[1].cancel)
            for handle in self.captures.keys() - keep:
                pending.callback(self.captures.pop(handle)[1].cancel)
            for handle in self.waves.keys() - keep:
                pending.callback(self.waves.pop(handle).cancel)


class Operations:
    def __init__(self, bench: Bench, deadline: int):
        self.bench = bench
        self.clock = bench.clock
        self.deadline = deadline
        self.text_remaining = MAX_RESULT

    def message(self, scope: Scope, raw: str) -> str:
        value = str(scope.resolve(raw))
        self.text_remaining -= len(value.encode())
        if self.text_remaining < 0:
            raise TimeoutError("Превышен лимит сообщений сценария")
        return value

    def wait(self, at: int) -> None:
        self.clock.wait_until(min(self.deadline, at))
        if at > self.deadline:
            raise TimeoutError("Исчерпан лимит времени сценария")

    def receive(self, step: dsl.ReceiveWaitStep, scope: Scope, record: StepResult) -> dsl.Action:
        args = step.args
        if args.handle not in scope.receivers:
            raise ValueError(f"Не запущен приём {args.handle}")
        interface, reader = scope.receivers[args.handle]
        record.endpoint = interface
        deadline = scope.instant(args.deadline)
        reply = reader.wait(min(deadline, self.deadline))
        del scope.receivers[args.handle]
        record.reading = reply
        record.measurement = scope.prefix + args.save_as
        if reply.status == "timeout" and deadline > self.deadline:
            raise TimeoutError("Срок сценария истёк до конца наблюдения UART")
        scope.names["iteration." + args.save_as] = reply.data
        if reply.status == "incomplete" or not reply.quality.complete:
            raise DriverError(reply.source.instrument, "receive", "incomplete")
        if reply.status == "timeout":
            record.status = "timeout"
            action = step.on_timeout or "continue"
            record.detail = action
            if action != "continue":
                self.wait(min(self.deadline, deadline + LATE_WINDOW_NS))
                late = self.bench.uart(interface).flush()
                if late.data or not late.quality.complete:
                    record.late = late
                if not late.quality.complete:
                    raise DriverError(late.source.instrument, "flush", "incomplete")
            return action
        return "continue"

    def perform(self, step: dsl.Step, scope: Scope, record: StepResult) -> dsl.Action:
        if isinstance(step, dsl.ConfigureStep):
            record.endpoint = step.args.interface
            mode = uart_mode(step.args)
            self.bench.uart(record.endpoint).configure(mode)
            record.detail = (
                f"{mode.baudrate} {mode.data_bits}{mode.parity[0].upper()}{mode.stop_bits}"
            )
        elif isinstance(step, dsl.FlushStep):
            record.endpoint = step.args.interface
            record.reading = self.bench.uart(step.args.interface).flush()
        elif isinstance(step, dsl.ReceiveStartStep):
            start = step.args
            record.endpoint = start.interface
            until = scope.resolve(start.until).encode() if start.until else None
            receiver = self.bench.uart(start.interface).receive(until=until, length=start.length)
            scope.receivers[start.handle] = (start.interface, receiver)
        elif isinstance(step, dsl.ReceiveWaitStep):
            return self.receive(step, scope, record)
        elif isinstance(step, dsl.SendStep):
            send = step.args
            record.endpoint = send.interface
            if isinstance(send.data, dsl.HexData):
                payload = bytes.fromhex(send.data.hex)
            else:
                value = scope.resolve(send.data)
                if isinstance(value, str):
                    payload = value.encode()
                elif isinstance(value, bytes):
                    payload = value
                else:
                    payload = bytes.fromhex(value["hex"])
            record.measurement = record.path
            deadline = self.deadline
            if send.timeout is not None:
                deadline = min(deadline, self.clock.now_ns + ns(scope.resolve(send.timeout)))
            try:
                record.reading = self.bench.uart(send.interface).send(payload, deadline_ns=deadline)
            except SendDeadline as error:
                if deadline >= self.deadline:
                    # A nonempty prefix is evidence even when the global budget ended the step.
                    # K3 reserves an empty TX event for a local, confirmed timeout only.
                    if error.transmission.data:
                        record.reading = error.transmission
                    raise TimeoutError("Срок сценария истёк во время передачи UART") from error
                record.reading = error.transmission
                record.status = "timeout"
                action = step.on_timeout or "continue"
                record.detail = action
                return action
        elif isinstance(step, dsl.CaptureStartStep):
            args = step.args
            pin = args.pins[0]
            record.endpoint = pin
            if len(args.pins) == 1 and args.sample_rate is None and args.max_channel_skew is None:
                capture = self.bench.capture(pin)
            else:
                rate = ns(scope.resolve(args.sample_rate)) if args.sample_rate else DEFAULT_RATE
                skew = ns(scope.resolve(args.max_channel_skew)) if args.max_channel_skew else None
                capture = self.bench.sample(
                    args.pins, rate, skew, self.deadline - self.clock.now_ns
                )
            scope.captures[args.handle] = (pin, capture)
        elif isinstance(step, dsl.CaptureStopStep):
            if step.args.handle not in scope.captures:
                raise ValueError(f"Не запущен захват {step.args.handle}")
            pin, capture = scope.captures[step.args.handle]
            record.endpoint = pin
            record.reading = capture.stop()
            del scope.captures[step.args.handle]
            record.measurement = scope.prefix + step.args.save_as
            scope.names["iteration." + step.args.save_as] = record.reading
        elif isinstance(step, dsl.PulseStep):
            pulse = step.args
            record.endpoint = pulse.pin
            duration = ns(scope.resolve(pulse.duration))
            if self.clock.now_ns + duration > self.deadline:
                raise TimeoutError("Импульс выходит за пределы сценария")
            self.bench.pulse(pulse.pin, duration, ns(scope.resolve(pulse.tolerance)))
        elif isinstance(step, dsl.PwmStartStep):
            pwm = step.args
            record.endpoint = pwm.pin
            scope.waves[pwm.handle] = self.bench.pwm(
                pwm.pin,
                ns(scope.resolve(pwm.frequency)),
                float(scope.resolve(pwm.duty_cycle).removesuffix("%")),
                ns(scope.resolve(pwm.tolerance)),
            )
        elif isinstance(step, dsl.PwmStopStep):
            if step.args.handle not in scope.waves:
                raise ValueError(f"Не запущен ШИМ {step.args.handle}")
            wave = scope.waves[step.args.handle]
            wave.stop()
            del scope.waves[step.args.handle]
        elif isinstance(step, dsl.WriteStep):
            record.endpoint = step.args.pin
            value = scope.resolve(step.args.value)
            if not isinstance(value, bool):
                raise ValueError("Ожидается логический уровень GPIO")
            self.bench.write(step.args.pin, value)
            record.detail = "HIGH" if value else "LOW"
        elif isinstance(step, dsl.WaitEventStep):
            event = step.args
            record.endpoint = event.pin
            record.measurement = scope.prefix + event.save_as
            deadline = self.clock.now_ns + ns(scope.resolve(event.timeout))
            trace = self.bench.wait_edge(event.pin, event.edge, min(deadline, self.deadline))
            record.reading = trace
            if not trace.quality.complete:
                raise DriverError(trace.source.instrument, "wait_event", "incomplete")
            received = any(
                event.edge == "both" or edge.level == (event.edge == "rising")
                for edge in trace.edges
            )
            if not received and deadline > self.deadline:
                raise TimeoutError("Срок сценария истёк до конца наблюдения GPIO")
            scope.names["iteration." + event.save_as] = {"received": received}
            scope.names["iteration." + event.save_as + ".received"] = received
            if not received:
                record.status = "timeout"
                action = step.on_timeout or "continue"
                record.detail = action
                return action
        elif isinstance(step, dsl.ReadStep):
            record.endpoint = step.args.pin
            record.reading = self.bench.read(step.args.pin)
            record.measurement = scope.prefix + step.args.save_as
            scope.names["iteration." + step.args.save_as] = record.reading.value
        elif isinstance(step, dsl.WaitUntilStep):
            self.wait(scope.instant(step.args))
        elif isinstance(step, dsl.DelayStep):
            self.wait(self.clock.now_ns + ns(scope.resolve(step.args.duration)))
        elif isinstance(step, dsl.LogStep):
            record.detail = self.message(scope, step.args.message)
        elif isinstance(step, (dsl.SkipIterationStep, dsl.SkipTestStep, dsl.AbortScenarioStep)):
            record.detail = self.message(scope, step.args.reason)
            if isinstance(step, dsl.SkipIterationStep):
                return "skip_iteration"
            if isinstance(step, dsl.SkipTestStep):
                return "skip_test"
            return "abort_scenario"
        if record.reading and not record.reading.quality.complete:
            raise DriverError(record.reading.source.instrument, step.operation, "incomplete")
        return "continue"
