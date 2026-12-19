"""Operations for the UART/GPIO subset of the scenario DSL."""

import operator
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, cast

from crat_contracts import scenario as dsl
from crat_scenario.requirements import uart_mode
from crat_scenario.values import QUANTITY, REF, UNITS

from .bench import Bench
from .instruments import Capture, DriverError, Receiver, SendDeadline
from .report import StepResult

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


def validate_subset(doc: dsl.Scenario) -> None:
    """Reject unsupported semantics before opening or flashing a device."""
    blocks = [doc.setup, doc.teardown]
    for test in doc.tests:
        blocks.extend((test.setup, test.before_each, test.steps, test.after_each, test.teardown))
    seen: set[str] = set()
    while blocks:
        for step in blocks.pop():
            if isinstance(step, dsl.CallStep):
                name = step.args.sequence
                if name not in seen:
                    seen.add(name)
                    blocks.append(doc.sequences[name].steps)
            elif isinstance(step, dsl.BranchStep):
                blocks.extend((step.args.then, step.args.otherwise))
            elif isinstance(step, dsl.RepeatStep):
                blocks.append(step.args.steps)
            elif isinstance(step, dsl.CaptureStartStep):
                args = step.args
                if len(args.pins) != 1 or args.sample_rate or args.max_channel_skew:
                    raise ValueError("Поддерживается только одноканальная регистрация фронтов")
            elif not isinstance(
                step,
                (
                    dsl.SendStep,
                    dsl.ConfigureStep,
                    dsl.FlushStep,
                    dsl.ReceiveStartStep,
                    dsl.ReceiveWaitStep,
                    dsl.ReadStep,
                    dsl.WriteStep,
                    dsl.WaitEventStep,
                    dsl.CaptureStopStep,
                    dsl.WaitUntilStep,
                    dsl.DelayStep,
                    dsl.ResetStep,
                    dsl.LogStep,
                    dsl.SkipIterationStep,
                    dsl.SkipTestStep,
                    dsl.AbortScenarioStep,
                ),
            ):
                raise ValueError(f"Операция {step.operation} пока не поддерживается")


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
    captures: dict[str, tuple[str, Capture]] = field(default_factory=dict[str, tuple[str, Capture]])

    def resolve(self, raw: Any) -> Any:
        if not isinstance(raw, str):
            return raw

        def lookup(key: str) -> Any:
            if key not in self.names:
                raise MissingObservation(f"Недоступно значение {key}")
            return self.names[key]

        if ref := REF.fullmatch(raw):
            return lookup(ref[1])
        return REF.sub(lambda match: str(lookup(match[1])), raw)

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

    def cancel(self) -> None:
        for _, receiver in self.receivers.values():
            receiver.cancel()
        for _, capture in self.captures.values():
            capture.cancel()
        self.receivers.clear()
        self.captures.clear()


class Operations:
    def __init__(self, bench: Bench, deadline: int):
        self.bench = bench
        self.clock = bench.clock
        self.deadline = deadline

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
        if reply.status == "timeout" and deadline > self.deadline:
            raise TimeoutError("Срок сценария истёк до конца наблюдения UART")
        record.reading = reply
        record.measurement = scope.prefix + args.save_as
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
                    raise
                record.reading = error.transmission
                record.status = "timeout"
                action = step.on_timeout or "continue"
                record.detail = action
                return action
        elif isinstance(step, dsl.CaptureStartStep):
            pin = step.args.pins[0]
            record.endpoint = pin
            scope.captures[step.args.handle] = (pin, self.bench.capture(pin))
        elif isinstance(step, dsl.CaptureStopStep):
            if step.args.handle not in scope.captures:
                raise ValueError(f"Не запущен захват {step.args.handle}")
            pin, capture = scope.captures[step.args.handle]
            record.endpoint = pin
            record.reading = capture.stop()
            del scope.captures[step.args.handle]
            record.measurement = scope.prefix + step.args.save_as
            scope.names["iteration." + step.args.save_as] = record.reading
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
            record.detail = str(scope.resolve(step.args.message))
        elif isinstance(step, (dsl.SkipIterationStep, dsl.SkipTestStep, dsl.AbortScenarioStep)):
            record.detail = str(scope.resolve(step.args.reason))
            if isinstance(step, dsl.SkipIterationStep):
                return "skip_iteration"
            if isinstance(step, dsl.SkipTestStep):
                return "skip_test"
            return "abort_scenario"
        else:
            raise ValueError(f"Операция {step.operation} пока не поддерживается")
        if record.reading and not record.reading.quality.complete:
            raise DriverError(record.reading.source.instrument, step.operation, "incomplete")
        return "continue"
