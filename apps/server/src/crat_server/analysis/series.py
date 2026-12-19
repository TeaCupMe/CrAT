"""Explicit reductions of repeated scalar observations, including quantified uncertainty."""

from collections.abc import Sequence
from fractions import Fraction
from math import isqrt

from crat_contracts import scenario as dsl
from crat_contracts.attempts import AnalysisVersion
from crat_scenario.analysis import AGGREGATES

from .functions import AggregateValue, Outcome

REDUCTIONS = {name: AnalysisVersion(function=name, version="1.0.0") for name in AGGREGATES}
BOOLEAN_SOURCES = {"identity", "bytes_equal"}
TIMING_SOURCES = {
    "uart_line": "tx_end_to_line_end",
    "edge_delay": "stimulus_to_response",
    "edge_skew": "absolute_output_skew",
    "bytes_equal": "tx_end_to_packet_end",
}
UNITS = {"ns": 1, "us": 1_000, "ms": 1_000_000, "s": 1_000_000_000}


def validate_reduction(rule: dsl.Metric, source: str) -> None:
    if rule.function not in REDUCTIONS or rule.missing != "error":
        raise ValueError(f"{rule.id}: агрегат требует явного missing: error")
    if rule.function == "percentile":
        p = rule.args.get("p")
        if (
            set(rule.args) != {"p"}
            or isinstance(p, bool)
            or not isinstance(p, (int, float))
            or not 0 <= p <= 100
        ):
            raise ValueError(f"{rule.id}: задайте процент p от 0 до 100")
    elif rule.args:
        raise ValueError(f"{rule.id}: лишние аргументы агрегата")
    if rule.function == "success_rate":
        if source not in BOOLEAN_SOURCES or rule.unit not in (None, "%"):
            raise ValueError(f"{rule.id}: ожидается серия логических результатов")
    elif source not in TIMING_SOURCES or (rule.unit or "ns") not in UNITS:
        raise ValueError(f"{rule.id}: ожидается серия измерений времени")


def _statistic(rule: dsl.Metric, values: list[Fraction]) -> Fraction:
    n = len(values)
    if rule.function == "mean":
        return sum(values, Fraction()) / n
    if rule.function == "min":
        return min(values)
    if rule.function == "max":
        return max(values)
    if rule.function == "median":
        ordered = sorted(values)
        return (ordered[(n - 1) // 2] + ordered[n // 2]) / 2
    if rule.function == "percentile":
        # Linear interpolation at (n - 1) * p / 100, including both endpoints.
        position = Fraction(str(rule.args["p"])) * (n - 1) / 100
        lower = position.numerator // position.denominator
        ordered = sorted(values)
        a = ordered[lower]
        return a + (ordered[min(lower + 1, n - 1)] - a) * (position - lower)
    raise ValueError("unknown_aggregate")


def _deviation(values: list[Fraction]) -> tuple[Fraction, Fraction]:
    """Population SD with a rigorous bracket when the exact result is irrational."""
    n = len(values)
    mean = sum(values, Fraction()) / n
    variance = sum(((x - mean) ** 2 for x in values), Fraction()) / n
    a, b = isqrt(variance.numerator), isqrt(variance.denominator)
    if a * a == variance.numerator and b * b == variance.denominator:
        return Fraction(a, b), Fraction()
    scale = 10**24
    floor = isqrt(variance.numerator * scale**2 // variance.denominator)
    return Fraction(2 * floor + 1, 2 * scale), Fraction(1, 2 * scale)


def consistent_series(
    function: str, aggregate: AggregateValue, source: str, records: Sequence[Outcome]
) -> bool:
    """Replay the declared reduction before trusting a persisted scalar."""
    if function == "success_rate":
        unit = "%" if aggregate.quantity == "success_rate.percent" else None
    else:
        unit = aggregate.quantity.rpartition(".")[2]
    try:
        rule = dsl.Metric(
            id="summary",
            function=function,
            missing="error",
            unit=unit,
            source=dsl.MetricSource(metric=aggregate.source_metric),
            args={} if aggregate.percentile is None else {"p": aggregate.percentile},
        )
        return reduce_series(rule, source, records).value == aggregate
    except ValueError:
        return False


def reduce_series(rule: dsl.Metric, source: str, records: Sequence[Outcome]) -> Outcome:
    validate_reduction(rule, source)
    if not isinstance(rule.source, dsl.MetricSource):
        raise ValueError("aggregate_requires_metric")
    if not records or any(r.status in ("technical_error", "skipped") for r in records):
        return Outcome(status="technical_error", reason="missing_iteration")
    if any(r.status == "uncertain" for r in records):
        return Outcome(status="uncertain", reason="uncertain_iteration")
    n = len(records)
    if rule.function == "success_rate":
        # A confirmed packet timeout counts as an unsuccessful trial. The received
        # flag of wait_event is already False for a complete, empty observation.
        if any(
            (source != "bytes_equal" or r.status != "timeout") and not isinstance(r.value, bool)
            for r in records
        ):
            return Outcome(status="technical_error", reason="invalid_boolean_series")
        hits = sum(r.status == "ok" and r.value is True for r in records)
        percent = rule.unit == "%"
        value = Fraction(hits * (100 if percent else 1), n)
        error = Fraction()
        quantity = "success_rate.percent" if percent else "success_rate.fraction"
    else:
        values: list[Fraction] = []
        errors: list[Fraction] = []
        unit = rule.unit or "ns"
        for record in records:
            if (
                record.status != "ok"
                or record.elapsed_ns is None
                or record.uncertainty_ns is None
                or min(record.elapsed_ns, record.uncertainty_ns) < 0
            ):
                return Outcome(status="technical_error", reason="missing_iteration")
            values.append(Fraction(record.elapsed_ns, UNITS[unit]))
            errors.append(Fraction(record.uncertainty_ns, UNITS[unit]))
        quantity = TIMING_SOURCES[source] + "." + unit
        if rule.function == "stddev":
            value, error = _deviation(values)
            # Centering is an orthogonal projection. SD cannot change by more
            # than RMS input error, bounded above by the largest absolute error.
            error += max(errors)
        else:
            value = _statistic(rule, values)
            lo = _statistic(
                rule, [max(Fraction(), v - e) for v, e in zip(values, errors, strict=True)]
            )
            hi = _statistic(rule, [v + e for v, e in zip(values, errors, strict=True)])
            error = max(value - lo, hi - value)
    p = rule.args.get("p")
    return Outcome(
        status="ok",
        value=AggregateValue(
            source_metric=rule.source.metric,
            count=n,
            quantity=quantity,
            value=value,
            error=error,
            percentile=p if isinstance(p, (int, float)) else None,
        ),
    )
