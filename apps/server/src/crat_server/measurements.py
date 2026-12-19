"""Typed U4 views of a verified journal. Never expose K3 object addresses."""

from collections import defaultdict
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from heapq import merge
from itertools import islice
from math import ceil
from typing import Annotated, Literal
from uuid import UUID, uuid5

from pydantic import BaseModel, Field, JsonValue

from crat_contracts import staff
from crat_contracts.bundle import PHASES
from crat_contracts.common import Contract, PositiveCount
from crat_scenario.values import REF

from .analysis import Analysis, MetricResult, Plan
from .analysis.bundle import BlockReception, EmptyTransmission
from .analysis.functions import AggregateValue
from .analysis.journal import Address, Journal
from .analysis.observations import Reception, Sample, Trace, Transmission
from .analysis.series import REDUCTIONS, UNITS
from .analysis.signals import Samples
from .documents import Linear, Rubric, Stepped
from .pagination import Pagination
from .rest import ApiProblem

PAGE_SIZE = 256
type WindowBoundary = Annotated[int, Field(ge=0, le=2**53 - 1)]


class Window(BaseModel, extra="forbid"):
    from_ns: WindowBoundary | None = None
    to_ns: WindowBoundary | None = None
    cursor: Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]+$", max_length=1024)] | None = None


class Offset(Contract):
    offset: PositiveCount


def _references(value: JsonValue) -> Iterator[str]:
    if isinstance(value, str):
        match = REF.fullmatch(value)
        if match and match[1].startswith("metrics."):
            yield match[1].split(".")[1]
    elif isinstance(value, dict):
        for child in value.values():
            yield from _references(child)
    elif isinstance(value, list):
        for child in value:
            yield from _references(child)


def _values(quantity: str, value: JsonValue) -> Iterator[tuple[str, str | bool | None]]:
    if isinstance(value, dict):
        for name, child in value.items():
            yield from _values(f"{quantity}.{name}" if quantity else str(name), child)
    else:
        yield quantity or "value", value if isinstance(value, bool) or value is None else str(value)


def _quantity(metric: MetricResult, plan: Plan | None) -> Iterator[staff.MeasurementMetric]:
    if metric.algorithm.function in REDUCTIONS:
        summary = metric.value
        unit = uncertainty = value = None
        quantity = "series." + metric.algorithm.function
        if isinstance(summary, AggregateValue):
            quantity = "series." + summary.quantity
            suffix = summary.quantity.rpartition(".")[2]
            value = str(summary.value)
            if suffix in UNITS:
                unit = suffix
                uncertainty = ceil(summary.error * UNITS[suffix])
            elif suffix == "percent":
                unit = "%"
        yield staff.MeasurementMetric(
            id=metric.id,
            quantity=quantity,
            unit=unit,
            value=value,
            uncertainty_ns=uncertainty,
            status=metric.status,
        )
        return
    values = list(_values("", metric.model_dump(mode="json")["value"]))
    if metric.elapsed_ns is not None or metric.limit_ns is not None:
        values.append(
            ("elapsed_ns", str(metric.elapsed_ns) if metric.elapsed_ns is not None else None)
        )
    for name, value in values:
        field = name.partition(".")[0]
        unit = (
            "ns"
            if field.endswith("_ns")
            else "Hz"
            if field.endswith("_hz")
            else "%"
            if field.endswith("_percent")
            else None
        )
        if plan and name == "value" and metric.algorithm.function in ("edge_delay", "edge_skew"):
            unit = plan.metric.unit or "ns"
        yield staff.MeasurementMetric(
            id=metric.id,
            quantity=name,
            unit=unit,
            value=value,
            uncertainty_ns=metric.uncertainty_ns,
            status=metric.status,
        )


@dataclass(frozen=True)
class _Reading:
    endpoint: str
    value: Trace | Sample | Samples | Transmission | Reception | EmptyTransmission
    late: Reception | None


@dataclass(frozen=True)
class _Event:
    at: int
    channel: str
    value: bool | str
    direction: Literal["rx", "tx"] | None = None


def _uart_events(item: Transmission | Reception) -> Iterator[_Event]:
    if isinstance(item, Transmission):
        # The journal records one interval per send, not invented byte times.
        for start in range(0, len(item.data_hex), 1024):
            yield _Event(item.start_ns, "", item.data_hex[start : start + 1024].lower(), "tx")
    elif isinstance(item, BlockReception):
        # Linux timestamps a read, not each byte. Preserve even adjacent reads
        # with identical timestamps. K3 has already checked block dimensions.
        start = 0
        for size in item.block_sizes:
            end = start + size
            yield _Event(
                item.byte_times_ns[start], "", item.data_hex[start * 2 : end * 2].lower(), "rx"
            )
            start = end
    else:
        for index, at in enumerate(item.byte_times_ns):
            yield _Event(at, "", item.data_hex[2 * index : 2 * index + 2].lower(), "rx")


def _gpio_events(item: Trace | Sample | Samples, endpoint: str) -> Iterator[_Event]:
    if isinstance(item, Trace):
        for edge in item.edges:
            yield _Event(edge.at_ns, endpoint, edge.level)
    elif isinstance(item, Samples):
        data = bytes.fromhex(item.data_hex)
        for i in range(1, len(data)):
            changed = data[i - 1] ^ data[i]
            if changed:
                for bit, channel in enumerate(item.channels):
                    if changed & (1 << bit):
                        yield _Event(item.time(i), channel, bool(data[i] & (1 << bit)))


@dataclass(frozen=True)
class Fragment:
    info: staff.MeasurementFragment
    primary: _Reading
    uart: tuple[Transmission | Reception, ...]

    def _events(self, initial: dict[str, bool], start: int, end: int) -> Iterator[_Event]:
        streams: list[Iterable[_Event]] = [_uart_events(u) for u in self.uart]
        item = self.primary.value
        if isinstance(item, Samples):
            raw = int(item.data_hex[:2], 16)
            initial.update(
                {channel: bool(raw & (1 << i)) for i, channel in enumerate(item.channels)}
            )
        elif isinstance(item, (Trace, Sample)):
            initial[self.primary.endpoint] = item.initial if isinstance(item, Trace) else item.value
        if isinstance(item, (Samples, Trace, Sample)):
            streams.append(_gpio_events(item, self.primary.endpoint))
        for event in merge(*streams, key=lambda e: e.at):
            if event.at > end:
                break
            if event.at >= start:
                yield event
            elif isinstance(event.value, bool):
                initial[event.channel] = event.value

    def page(
        self, index: staff.MeasurementIndex, query: Window, pagination: Pagination
    ) -> staff.MeasurementPage:
        start = max(self.info.start_ns, query.from_ns or 0)
        end = min(self.info.end_ns, query.to_ns if query.to_ns is not None else self.info.end_ns)
        if start > end:
            raise ApiProblem(422, "validation_error")
        point = pagination.decode(query.cursor, Offset)
        offset = point.offset if point else 0
        initial: dict[str, bool] = {}
        events = list(islice(self._events(initial, start, end), offset, offset + PAGE_SIZE + 1))
        cursor = None
        if len(events) > PAGE_SIZE:
            events.pop()
            cursor = pagination.encode(Offset(offset=offset + PAGE_SIZE))
        channels = tuple(
            staff.MeasurementChannel(
                name=name,
                initial=level,
                edges=tuple(
                    staff.MeasurementEdge(at_ns=e.at, value=e.value)
                    for e in events
                    if e.channel == name and isinstance(e.value, bool)
                ),
            )
            for name, level in initial.items()
        )
        uart = tuple(
            staff.MeasurementUart(at_ns=e.at, direction=e.direction, hex=e.value)
            for e in events
            if e.direction and isinstance(e.value, str)
        )
        return staff.MeasurementPage(
            schema_version="1.0",
            attempt_id=index.attempt_id,
            test_id=index.test_id,
            run_id=index.run_id,
            fragment_id=self.info.id,
            clock=self.info.clock,
            start_ns=start,
            end_ns=end,
            channels=channels,
            uart=uart,
            next_cursor=cursor,
        )


def _reception(data: dict[str, object]) -> Reception:
    if "block_sizes" in data:
        return BlockReception.model_validate(data)
    return Reception.model_validate(data)


def _readings(journal: Journal) -> dict[Address, _Reading]:
    records: dict[Address, _Reading] = {}
    for position, step in enumerate(journal.steps):
        if not step.reading or not step.endpoint:
            continue
        phase = step.phase in PHASES
        if not phase and (not step.test or not step.measurement):
            continue
        data = step.reading
        if step.operation in ("gpio.capture.stop", "wait_event"):
            value = (
                Samples.model_validate(data)
                if "sample_count" in data
                else Trace.model_validate(data)
            )
        elif step.operation == "gpio.read":
            value = Sample.model_validate(data)
        elif step.operation == "uart.send":
            value = (
                EmptyTransmission.model_validate(data)
                if step.status == "timeout" and data.get("data_hex") == ""
                else Transmission.model_validate(data)
            )
        elif step.operation in ("uart.receive.wait", "uart.flush"):
            value = _reception(data)
        else:
            continue
        late = _reception(step.late) if step.late else None
        # The K3 1.1 namespace is disjoint from per-iteration measurements.
        name = f"@phase/{position}" if phase else step.measurement
        assert name
        key = step.test or "@scenario", step.iteration or 1, name
        if (
            key in records
            or value.clock_id != journal.clock_id
            or (late and late.clock_id != journal.clock_id)
        ):
            raise ValueError("Ambiguous recording")
        records[key] = _Reading(step.endpoint, value, late)
    return records


def _limit(
    metric: MetricResult, plan: Plan, origin: int, rubric: Rubric | None
) -> Iterator[staff.MeasurementLimit]:
    if metric.limit_ns is not None:
        name, minimum, maximum = "elapsed_ns", 0, metric.limit_ns
    elif plan.metric.function == "gpio_window":
        name, minimum, maximum = "stable_window", plan.at, plan.at + plan.duration
    else:
        return
    yield staff.MeasurementLimit(
        criterion_id=None,
        metric_id=metric.id,
        quantity=name,
        origin_ns=origin,
        min_ns=minimum,
        max_ns=maximum,
        min_inclusive=True,
        max_inclusive=True,
    )
    if rubric is None or name != "elapsed_ns":
        return
    # Keep the scenario timeout distinct from the rubric's score boundaries.
    # K5 v1 represents only exact, non-negative integer nanoseconds.
    for rule in rubric.criteria:
        if not isinstance(rule, (Linear, Stepped)):
            continue
        reference = REF.fullmatch(rule.value)
        if not reference or reference[1] != f"metrics.{metric.id}.elapsed_ns":
            continue
        thresholds = (
            [("up_to", band.up_to) for band in rule.bands]
            if isinstance(rule, Stepped)
            else [("full_at", rule.full_at), ("zero_at", rule.zero_at)]
        )
        for key, value in thresholds:
            if value.is_integer() and 0 <= value < 2**53:
                yield staff.MeasurementLimit(
                    criterion_id=rule.id,
                    metric_id=metric.id,
                    quantity=key,
                    origin_ns=origin,
                    min_ns=None if key == "up_to" else int(value),
                    max_ns=int(value),
                    min_inclusive=True,
                    max_inclusive=True,
                )


def fragments(
    run: UUID,
    evaluation: UUID | None,
    journal: Journal,
    analysis: Analysis | None,
    plans: list[Plan],
    rubric: Rubric | None,
) -> Iterator[Fragment]:
    readings = _readings(journal)
    rules: dict[str, list[str]] = defaultdict(list)
    if rubric:
        for rule in rubric.criteria:
            for metric in set(_references(rule.model_dump(mode="json"))):
                rules[metric].append(rule.id)
    results: dict[Address, list[MetricResult]] = defaultdict(list)
    if analysis:
        series: dict[str, list[MetricResult]] = defaultdict(list)
        for metric in analysis.metrics:
            if metric.algorithm.function in REDUCTIONS:
                series[metric.measurement].append(metric)
        for metric in analysis.metrics:
            if metric.algorithm.function in REDUCTIONS:
                continue
            measurement = metric.measurement
            if metric.algorithm.function == "identity":
                measurement = measurement.removesuffix(".received")
            results[metric.test, metric.iteration, measurement].extend([metric, *series[metric.id]])
    plans_by_id = {plan.metric.id: plan for plan in plans}
    for address, record in readings.items():
        test, iteration, name = address
        item = record.value
        start, end = item.start_ns, item.end_ns
        uart: list[Transmission | Reception] = []
        metrics: list[staff.MeasurementMetric] = []
        limits: list[staff.MeasurementLimit] = []
        criteria: set[str] = set()
        if isinstance(item, (Transmission, Reception)):
            uart.append(item)
        if record.late:
            uart.append(record.late)
            end = max(end, record.late.end_ns)
        for metric in results[address]:
            plan = plans_by_id.get(metric.id)
            metrics.extend(_quantity(metric, plan))
            criteria.update(rules[metric.id])
            if plan and plan.tx:
                tx = readings.get((test, iteration, plan.tx))
                if tx and isinstance(tx.value, Transmission):
                    if tx.value not in uart:
                        uart.append(tx.value)
                    if isinstance(item, Reception):
                        start = min(start, tx.value.start_ns)
                    limits.extend(_limit(metric, plan, tx.value.end_ns, rubric))
        ref = uuid5(run, f"measurement/{evaluation}/{test}/{iteration}/{name}")
        info = staff.MeasurementFragment(
            id=ref,
            test=test,
            iteration=iteration,
            measurement=name,
            start_ns=start,
            end_ns=end,
            clock=item.clock_id,
            channels=item.channels if isinstance(item, Samples) else (record.endpoint,),
            criteria_ids=tuple(sorted(criteria)),
            metrics=tuple(metrics),
            limits=tuple(limits),
        )
        yield Fragment(info, record, tuple(uart))
