"""Local replay of the four additional DSL examples over measured bytes and sample times."""

from collections.abc import Sequence
from dataclasses import dataclass
from statistics import fmean, pstdev
from typing import Literal, Self

from pydantic import Field, model_validator

from crat_contracts import scenario as dsl
from crat_contracts.attempts import AnalysisVersion
from crat_contracts.common import Contract, PositiveCount, Text
from crat_scenario import ParsedScenario
from crat_scenario.values import quantity

from .functions import Outcome, PwmStats, Statistics, uart_line
from .journal import Address, Records
from .observations import Hex, Reception, Recording, Transmission

NS = 1_000_000_000
FUNCTIONS = {
    name: AnalysisVersion(function=name, version="1.0.0")
    for name in ("edge_delay", "edge_skew", "pwm_stats", "bytes_equal")
}


class Samples(Recording):
    channels: tuple[Text, ...] = Field(min_length=1, max_length=8)
    sample_rate_hz: PositiveCount = Field(le=NS)
    sample_count: PositiveCount = Field(le=1_000_000)
    data_hex: Hex = Field(max_length=2_000_000)

    @model_validator(mode="after")
    def geometry(self) -> Self:
        expected = ((self.end_ns - self.start_ns) * self.sample_rate_hz + NS - 1) // NS
        if (
            expected != self.sample_count
            or len(self.channels) != len(set(self.channels))
            or len(self.data_hex) != 2 * self.sample_count
            or max(bytes.fromhex(self.data_hex)) >= 1 << len(self.channels)
        ):
            raise ValueError("invalid_samples")
        return self

    def time(self, index: int) -> int:
        return self.start_ns + index * NS // self.sample_rate_hz

    def edges(self, pin: str, high: bool, end_ns: int) -> list[int]:
        mask = 1 << self.channels.index(pin)
        raw = bytes.fromhex(self.data_hex)
        last = bool(raw[0] & mask)
        changes: list[int] = []
        for index, level in enumerate(raw[1:], 1):
            if bool(level & mask) == last:
                continue
            last = not last
            when = self.time(index)
            if when >= end_ns:
                break
            if last == high:
                changes.append(when)
        return changes


class EdgeSpec(Contract):
    pin: Text
    edge: Literal["rising", "falling"]


class Delay(Contract):
    stimulus: EdgeSpec
    response: EdgeSpec
    window: Text


class Skew(Contract):
    pins: tuple[Text, Text]
    edge: Literal["rising", "falling"]
    window: Text


class Pwm(Contract):
    pin: Text
    window: Text
    min_periods: PositiveCount


class Packet(Contract):
    expected: dsl.HexData


@dataclass(frozen=True)
class Acquisition:
    args: Delay | Skew | Pwm | Packet
    position: int
    duration: int
    channels: tuple[str, ...] = ()
    rate: int = 0
    tx: str = ""
    interface: str = ""
    policy: dsl.Action = "continue"
    unit_ns: int = 1


def plan_signal(
    parsed: ParsedScenario, metric: dsl.Metric, steps: Sequence[dsl.Step], name: str
) -> Acquisition:
    if metric.function == "bytes_equal":
        packet = Packet.model_validate(metric.args)
        for index, wait in enumerate(steps):
            if not isinstance(wait, dsl.ReceiveWaitStep) or wait.args.save_as != name:
                continue
            point = wait.args.deadline
            receivers = [
                (i, s.args)
                for i, s in enumerate(steps[:index])
                if isinstance(s, dsl.ReceiveStartStep) and s.args.handle == wait.args.handle
            ]
            if not receivers:
                break
            start, rx = receivers[-1]
            sends = [
                s
                for s in steps[start + 1 : index]
                if isinstance(s, dsl.SendStep) and s.args.interface == rx.interface
            ]
            if len(sends) != 1 or not sends[0].id or point.after != f"{sends[0].id}.end":
                break
            if rx.length != len(bytes.fromhex(packet.expected.hex)) or metric.unit is not None:
                break
            return Acquisition(
                packet,
                index,
                quantity(parsed.source, (), point.offset, {}, zero=True),
                tx=sends[0].id,
                interface=rx.interface,
                policy=wait.on_timeout or "continue",
            )
        raise ValueError(f"{metric.id}: требуется приём заданной длины со сроком от конца передачи")
    args: Delay | Skew | Pwm
    if metric.function == "edge_delay":
        args = Delay.model_validate(metric.args)
        pins = (args.stimulus.pin, args.response.pin)
    elif metric.function == "edge_skew":
        args = Skew.model_validate(metric.args)
        pins = args.pins
    else:
        args = Pwm.model_validate(metric.args)
        pins = (args.pin,)
    unit = {"ns": 1, "us": 1000, "ms": 1_000_000, "s": NS}.get(metric.unit or "ns")
    if not unit or (isinstance(args, Pwm) and metric.unit is not None):
        raise ValueError("invalid_signal_unit")
    window = quantity(parsed.source, (), args.window, {})
    for index, stop in enumerate(steps):
        if not isinstance(stop, dsl.CaptureStopStep) or stop.args.save_as != name:
            continue
        for start in reversed(steps[:index]):
            if not isinstance(start, dsl.CaptureStartStep) or start.args.handle != stop.args.handle:
                continue
            capture = start.args
            if (
                not capture.sample_rate
                or len(set(pins)) != len(pins)
                or not set(pins) <= set(capture.pins)
            ):
                break
            return Acquisition(
                args,
                index,
                window,
                capture.pins,
                quantity(parsed.source, (), capture.sample_rate, {}, "frequency"),
                unit_ns=unit,
            )
    raise ValueError(f"{metric.id}: требуется синхронная запись указанных выводов")


def _stats(values: Sequence[float]) -> Statistics:
    return Statistics(
        minimum=min(values), maximum=max(values), mean=fmean(values), stddev=pstdev(values)
    )


def pwm_stats(samples: Samples, pin: str, duration: int, minimum: int) -> PwmStats:
    end = samples.start_ns + duration
    if samples.end_ns < end:
        raise ValueError("short_capture")
    samples.require_complete_through(end)
    rising = samples.edges(pin, True, end)
    falling = samples.edges(pin, False, end)
    initial = bool(bytes.fromhex(samples.data_hex)[0] & (1 << samples.channels.index(pin)))
    stops = [*falling, end]
    starts = ([samples.start_ns] if initial else []) + rising
    high = sum(stop - start for start, stop in zip(starts, stops, strict=False))
    constant = initial if not rising and not falling else None
    periods = [b - a for a, b in zip(rising, rising[1:], strict=False)]
    pulses = falling[int(initial) :]
    duties = [100 * (pulses[i] - rising[i]) / period for i, period in enumerate(periods)]
    return PwmStats(
        periods=len(periods),
        enough_periods=len(periods) >= minimum,
        constant=constant,
        window_high_percent=100 * high / duration,
        period_ns=_stats(periods) if periods else None,
        frequency_hz=_stats([NS / p for p in periods]) if periods else None,
        duty_percent=_stats(duties) if periods else None,
        aggregate_frequency_hz=NS * len(periods) / sum(periods) if periods else None,
    )


def _packet(records: Records, key: Address, spec: Acquisition, args: Packet) -> Outcome:
    tx = records.read(Transmission, (key[0], key[1], spec.tx), "uart.send", "uart", spec.interface)
    rx = records.read(Reception, key, "uart.receive.wait", "uart", spec.interface)
    raw_late = records.measurements[key].late
    late = Reception.model_validate(raw_late) if raw_late is not None else None
    return uart_line(tx, rx, spec.duration, late, expected=bytes.fromhex(args.expected.hex))


def _samples(records: Records, key: Address, spec: Acquisition) -> Samples:
    step = records.measurements.get(key)
    if (
        not step
        or step.status != "completed"
        or step.operation != "gpio.capture.stop"
        or not step.reading
    ):
        raise ValueError("missing_measurement")
    data = Samples.model_validate(step.reading)
    if (
        data.clock_id != records.clock_id
        or data.channels != spec.channels
        or step.endpoint != spec.channels[0]
        or data.source.channel is not None
        or step.path.rpartition(".")[0] != key[2].rpartition(".")[0]
        or data.sample_rate_hz != spec.rate
    ):
        raise ValueError("wrong_capture")
    allocated: set[str] = set()
    for channel in spec.channels:
        route = records.routes.get(("logic_capture", channel))
        if not route or route.instrument != data.source.instrument or route.channel in allocated:
            raise ValueError("wrong_source")
        allocated.add(route.channel)
    return data


def calculate_signal(records: Records, key: Address, spec: Acquisition) -> Outcome:
    args = spec.args
    if isinstance(args, Packet):
        return _packet(records, key, spec, args)
    data = _samples(records, key, spec)
    precision = data.quality.timing_uncertainty_ns
    if precision is None:
        raise ValueError("unknown_precision")
    # Each threshold crossing lies somewhere in one sample interval.
    margin = 2 * precision + (NS + data.sample_rate_hz - 1) // data.sample_rate_hz
    if isinstance(args, Pwm):
        stats = pwm_stats(data, args.pin, spec.duration, args.min_periods)
        return Outcome(status="ok", value=stats, uncertainty_ns=margin)
    if isinstance(args, Skew):
        end = data.start_ns + spec.duration
        if data.end_ns < end:
            raise ValueError("short_capture")
        data.require_complete_through(end)
        left, right = (data.edges(pin, args.edge == "rising", end) for pin in args.pins)
        if not left or not right:
            return Outcome(
                status="timeout",
                reason="missing_edge",
                limit_ns=spec.duration,
                uncertainty_ns=margin,
            )
        elapsed = abs(left[0] - right[0])
    else:
        first = data.edges(args.stimulus.pin, args.stimulus.edge == "rising", data.end_ns)
        if not first:
            raise ValueError("missing_stimulus")
        end = first[0] + spec.duration
        replies = data.edges(args.response.pin, args.response.edge == "rising", data.end_ns)
        reply = next((t for t in replies if t >= first[0]), None)
        through = min(end, reply) if reply is not None else end
        if data.end_ns <= through:
            raise ValueError("short_capture")
        data.require_complete_through(through + margin)
        if reply is None or reply - margin > end:
            if data.time(data.sample_count - 1) < end:
                raise ValueError("short_capture")
            return Outcome(
                status="timeout",
                reason="missing_response",
                limit_ns=spec.duration,
                uncertainty_ns=margin,
            )
        elapsed = reply - first[0]
        if reply + margin > end:
            return Outcome(
                status="uncertain",
                reason="response_near_deadline",
                limit_ns=spec.duration,
                uncertainty_ns=margin,
                elapsed_ns=elapsed,
            )
    return Outcome(
        status="ok",
        value=elapsed / spec.unit_ns,
        elapsed_ns=elapsed,
        uncertainty_ns=margin,
        limit_ns=spec.duration,
    )
