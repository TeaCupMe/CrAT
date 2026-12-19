"""Numeric rubric references with explicit semantics and conservative measurement bounds."""

from dataclasses import dataclass
from fractions import Fraction

from crat_contracts.attempts import AnalysisVersion
from crat_scenario.values import REF

from ..analysis import MetricResult
from ..analysis.functions import AggregateValue, PwmStats
from ..analysis.series import REDUCTIONS, TIMING_SOURCES
from ..documents import Linear, Stepped
from .decisions import Decision, Inconclusive, Metrics, MissingData


@dataclass(frozen=True)
class Number:
    reference: str
    quantity: str
    value: Fraction | None
    error: Fraction = Fraction()
    reason: str | None = None


def numeric(raw: str, metrics: Metrics) -> Number:
    match = REF.fullmatch(raw)
    if not match:
        raise ValueError(f"Требуется числовая ссылка {raw}")
    path = match[1]
    parts = path.split(".")
    if len(parts) < 2 or parts[0] != "metrics":
        raise ValueError(f"Требуется поле метрики {path}")
    _, name, *fields = parts
    item = metrics.get(name)
    if item is None:
        raise MissingData(f"Нет обязательной метрики {name}")
    algorithm = item if isinstance(item, AnalysisVersion) else item.algorithm
    label = algorithm.function
    if label in REDUCTIONS and not fields:
        if isinstance(item, AnalysisVersion):
            return Number(path, "", None)
        if item.status == "uncertain":
            raise Inconclusive(f"{name}: {item.reason}")
        if item.status != "ok" or not isinstance(item.value, AggregateValue):
            raise MissingData(f"Не получен агрегат {name}")
        return Number(path, item.value.quantity, item.value.value, item.value.error)
    timing = fields == ["elapsed_ns"] and label in TIMING_SOURCES
    if timing:
        quantity = TIMING_SOURCES[label] + ".ns"
    elif label == "pwm_stats" and fields == ["periods"]:
        quantity = "complete_period_count"
    else:
        raise ValueError(f"Недоступная числовая величина {path}")
    if isinstance(item, AnalysisVersion):
        return Number(path, quantity, None)
    if item.status == "uncertain":
        raise Inconclusive(f"{name}: {item.reason}")
    if item.status == "technical_error":
        raise MissingData(f"{name}: {item.reason}")
    if item.status == "skipped":
        cause = metrics.get(item.reason or "")
        if (
            not isinstance(cause, MetricResult)
            or cause.status != "timeout"
            or cause.test != item.test
        ):
            raise MissingData(f"Не подтверждена причина пропуска {name}")
        return Number(path, quantity, None, reason="skipped")
    if item.status == "timeout":
        if not timing:
            raise MissingData(f"Неожиданный тайм-аут {name}")
        return Number(path, quantity, None, reason="timeout")
    if timing:
        expected_type = {
            "uart_line": str,
            "bytes_equal": bool,
            "edge_delay": float,
            "edge_skew": float,
        }[label]
        if not isinstance(item.value, expected_type):
            raise MissingData(f"Неверное значение {name}")
        if (
            item.elapsed_ns is None
            or item.uncertainty_ns is None
            or min(item.elapsed_ns, item.uncertainty_ns) < 0
        ):
            raise MissingData(f"Неизвестно время или погрешность {name}")
        return Number(path, quantity, Fraction(item.elapsed_ns), Fraction(item.uncertainty_ns))
    if isinstance(item.value, PwmStats) and item.value.periods >= 0:
        return Number(path, quantity, Fraction(item.value.periods))
    raise MissingData(f"Нет записи периодов {name}")


def score(rule: Linear | Stepped, number: Number) -> tuple[Decision, Fraction]:
    """Return points only when the entire admissible range has a single score."""
    refs = (number.reference,)
    if number.value is None:
        return Decision(passed=False, reason=number.reason, references=refs), Fraction()
    value = number.value
    lo = max(Fraction(), value - number.error)
    hi = value + number.error
    maximum = Fraction(rule.points)
    if isinstance(rule, Linear):
        zero = Fraction(str(rule.zero_at))
        full = Fraction(str(rule.full_at))

        def linear(x: Fraction) -> Fraction:
            return maximum * min(Fraction(1), max(Fraction(), (x - zero) / (full - zero)))

        points = linear(value)
        if linear(lo) != linear(hi):
            raise Inconclusive(f"{number.reference}: интервал {lo}…{hi} меняет балл")
    else:
        # A nonmonotone scale can cross two thresholds and return to the same value.
        possible: set[Fraction] = set()
        previous: Fraction | None = None
        for band in rule.bands:
            upper = Fraction(str(band.up_to))
            if upper >= lo and (previous is None or previous < hi):
                possible.add(Fraction(band.points))
            previous = upper
        if previous is None or previous < hi:
            possible.add(Fraction(rule.otherwise))
        if len(possible) != 1:
            raise Inconclusive(f"{number.reference}: интервал {lo}…{hi} пересекает ступень")
        points = possible.pop()
    return Decision(
        passed=points == maximum,
        reason=None if points == maximum else "below_full_score",
        references=refs,
    ), points


def comparison(operator: str, left: Number, right: Number) -> Decision:
    if left.quantity and right.quantity and left.quantity != right.quantity:
        raise ValueError(f"Несовместимые величины {left.quantity} и {right.quantity}")
    references = tuple(x.reference for x in (left, right) if x.reference)
    if left.value is None or right.value is None:
        return Decision(passed=False, reason=left.reason or right.reason, references=references)
    # A known elapsed time or complete-period count cannot be negative.
    a = left.value - left.error
    b = right.value - right.error
    lo = (max(Fraction(), a) if left.reference else a) - (right.value + right.error)
    hi = left.value + left.error - (max(Fraction(), b) if right.reference else b)
    if left.reference and left.reference == right.reference:
        lo = hi = Fraction()
    decisions = {
        "lt": (hi < 0, lo >= 0),
        "le": (hi <= 0, lo > 0),
        "gt": (lo > 0, hi <= 0),
        "ge": (lo >= 0, hi < 0),
        "eq": (lo == hi == 0, hi < 0 or lo > 0),
        "ne": (hi < 0 or lo > 0, lo == hi == 0),
    }
    passed, failed = decisions[operator]
    if not passed and not failed:
        raise Inconclusive(f"{references}: разность от {lo} до {hi} не определяет {operator}")
    return Decision(
        passed=passed, reason=None if passed else "condition_failed", references=references
    )
