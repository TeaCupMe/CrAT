"""First-lab measurement functions. All time comparisons use integer nanoseconds."""

from fractions import Fraction
from typing import Literal

from pydantic import Field

from crat_contracts.common import Contract

from .observations import Observation, Reception, Sample, Trace, Transmission


class GpioWindow(Contract):
    rose: bool
    fell: bool
    rose_stable: bool
    fell_stable: bool
    unchanged_low: bool
    unchanged_high: bool


class Statistics(Contract):
    minimum: float
    maximum: float
    mean: float
    stddev: float


class PwmStats(Contract):
    periods: int
    enough_periods: bool
    constant: bool | None
    window_high_percent: float
    period_ns: Statistics | None
    frequency_hz: Statistics | None
    duty_percent: Statistics | None
    aggregate_frequency_hz: float | None


class AggregateValue(Contract):
    source_metric: str
    count: int = Field(gt=0)
    quantity: str
    percentile: int | float | None = Field(default=None, ge=0, le=100)
    value: Fraction = Field(ge=0)
    error: Fraction = Field(ge=0)


class Outcome(Contract):
    status: Literal["ok", "timeout", "skipped", "uncertain", "technical_error"]
    value: GpioWindow | PwmStats | AggregateValue | str | float | bool | None = None
    reason: str | None = None
    uncertainty_ns: int | None = None
    elapsed_ns: int | None = None
    limit_ns: int | None = None


def _precision(item: Observation) -> int:
    bound = item.quality.timing_uncertainty_ns
    if bound is None:
        raise ValueError("unknown_precision")
    return bound


def _check_tx(tx: Transmission, *records: Observation) -> None:
    if not tx.quality.complete:
        raise ValueError("incomplete_transmission")
    if any(item.clock_id != tx.clock_id for item in records):
        raise ValueError("different_clocks")


def uart_line(
    tx: Transmission,
    rx: Reception,
    timeout_ns: int,
    late: Reception | None = None,
    *,
    expected: bytes | None = None,
) -> Outcome:
    """Use the byte completing the first line or fixed-length binary packet."""
    _check_tx(tx, rx)
    deadline = tx.end_ns + timeout_ns
    if rx.source != tx.source or rx.deadline_ns != deadline or rx.status == "flushed":
        raise ValueError("wrong_receiver_or_deadline")
    if rx.start_ns > tx.start_ns:
        raise ValueError("receiver_started_late")
    data = bytes.fromhex(rx.data_hex)
    times = rx.byte_times_ns
    if times and times[0] < tx.end_ns:
        raise ValueError("ambiguous_reply")
    precision = _precision(tx) + _precision(rx)
    if late is not None:
        if (
            late.source != rx.source
            or late.clock_id != tx.clock_id
            or late.status != "flushed"
            or late.start_ns <= deadline
            or rx.end_ns != deadline
        ):
            raise ValueError("invalid_late_record")
        data += bytes.fromhex(late.data_hex)
        times += late.byte_times_ns
        precision = max(precision, _precision(tx) + _precision(late))
    if expected is not None:
        if not expected:
            raise ValueError("empty_packet")
        length = len(expected)
    else:
        delimiter = data.find(b"\r\n")
        length = delimiter + 2 if delimiter >= 0 else 0
    last = times[length - 1] if 0 < length <= len(times) else None
    required_end = min(deadline, last) if last is not None else deadline
    if rx.end_ns < required_end:
        raise ValueError("short_receive_window")
    rx.require_complete_through(required_end + precision)
    if last is not None:
        elapsed = last - tx.end_ns
        if elapsed + precision <= timeout_ns:
            # Latin-1 preserves all bytes. Non-ASCII lines cannot equal the expected ASCII.
            return Outcome(
                status="ok",
                value=data[:length].decode("latin1")
                if expected is None
                else data[:length] == expected,
                uncertainty_ns=precision,
                elapsed_ns=elapsed,
                limit_ns=timeout_ns,
            )
        if elapsed - precision <= timeout_ns:
            return Outcome(
                status="uncertain",
                reason="lf_near_deadline" if expected is None else "packet_near_deadline",
                uncertainty_ns=precision,
                elapsed_ns=elapsed,
                limit_ns=timeout_ns,
            )
    elif rx.end_ns < deadline + precision:
        return Outcome(
            status="uncertain",
            reason="timeout_boundary",
            uncertainty_ns=precision,
            limit_ns=timeout_ns,
        )
    missing = "no_complete_line" if expected is None else "short_packet"
    delayed = "late_lf" if expected is None else "late_packet"
    return Outcome(
        status="timeout",
        reason=delayed if last is not None else missing,
        elapsed_ns=None if last is None else last - tx.end_ns,
        limit_ns=timeout_ns,
        uncertainty_ns=precision,
    )


def gpio_window(
    tx: Transmission, trace: Trace, sample: Sample, at_ns: int, stable_for_ns: int
) -> Outcome:
    """Replay from the recorded initial level to the *start* of TX, then inspect both windows."""
    _check_tx(tx, trace, sample)
    start = tx.start_ns
    at = tx.end_ns + at_ns
    end = at + stable_for_ns
    if not sample.quality.complete:
        raise ValueError("incomplete_sample")
    if trace.start_ns > start or trace.end_ns < end:
        raise ValueError("short_capture")
    margin = _precision(trace) + _precision(tx)
    trace.require_complete_through(end + margin)
    sample_margin = _precision(sample) + _precision(tx)
    if not sample.start_ns - sample_margin <= at <= sample.end_ns + sample_margin:
        raise ValueError("sample_outside_checkpoint")
    if trace.start_ns + margin > start or trace.end_ns - margin < end:
        return Outcome(status="uncertain", reason="capture_boundary", uncertainty_ns=margin)

    initial = level = previous = trace.initial
    changed = stable_change = False
    transitioned = False
    sample_error = _precision(sample) + _precision(trace)
    for edge in trace.edges:
        t = edge.at_ns
        if t > end + margin:
            break
        if edge.level == previous:
            raise ValueError("inconsistent_edge")
        previous = edge.level
        if margin and any(abs(t - boundary) <= margin for boundary in (start, at, end)):
            return Outcome(status="uncertain", reason="edge_near_boundary", uncertainty_ns=margin)
        if sample_error and sample.start_ns - sample_error <= t <= sample.end_ns + sample_error:
            return Outcome(
                status="uncertain", reason="edge_near_sample", uncertainty_ns=sample_error
            )
        if t < start:
            initial = level = edge.level
            continue
        changed = True
        if t <= at:
            level = edge.level
            if t > start:
                transitioned = True
        if t >= at:
            stable_change = True
    if sample.value != level:
        raise ValueError("sample_trace_mismatch")
    rose = transitioned and not initial and level
    fell = transitioned and initial and not level
    return Outcome(
        status="ok",
        uncertainty_ns=max(margin, sample_margin),
        value=GpioWindow(
            rose=rose,
            fell=fell,
            rose_stable=rose and not stable_change,
            fell_stable=fell and not stable_change,
            unchanged_low=not changed and not initial,
            unchanged_high=not changed and initial,
        ),
    )
