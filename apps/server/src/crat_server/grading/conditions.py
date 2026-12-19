"""Evaluate typed rubric conditions without executing user code."""

from collections.abc import Mapping
from dataclasses import dataclass
from fractions import Fraction

from crat_contracts import scenario as dsl
from crat_contracts.attempts import AnalysisVersion
from crat_scenario.values import REF

from ..analysis import GpioWindow, MetricResult
from ..analysis.functions import PwmStats
from ..analysis.series import BOOLEAN_SOURCES, REDUCTIONS
from ..documents import BinaryCriterion, Proportional, Rubric, WeightedCheck
from .decisions import Decision as Decision
from .decisions import Inconclusive as Inconclusive
from .decisions import Metrics
from .decisions import MissingData as MissingData
from .numbers import Number, comparison, numeric


@dataclass(frozen=True)
class Operand:
    value: bool | str | None
    kind: type[bool] | type[str]
    reference: str | None = None
    reason: str | None = None


def _operand(raw: object, metrics: Metrics) -> Operand | Number:
    if isinstance(raw, bool):
        return Operand(raw, bool)
    if isinstance(raw, (int, float)):
        return Number("", "", Fraction(str(raw)))
    if not isinstance(raw, str):
        raise ValueError("Для первой лабораторной нужны логические значения или строки")
    match = REF.fullmatch(raw)
    if not match:
        if "${" in raw:
            raise ValueError(f"Некорректная ссылка {raw}")
        return Operand(raw, str)
    reference = match[1]
    parts = reference.split(".")
    if len(parts) < 2:
        raise ValueError(f"Недоступная ссылка {reference}")
    scope, name, *fields = parts
    if scope != "metrics":
        raise ValueError(f"Недоступная область {scope}")
    item = metrics.get(name)
    if item is None:
        raise MissingData(f"Нет обязательной метрики {name}")
    algorithm = item if isinstance(item, AnalysisVersion) else item.algorithm
    if algorithm.function == "gpio_window":
        if len(fields) != 1 or fields[0] not in GpioWindow.model_fields:
            raise ValueError(f"Неизвестное поле {reference}")
        kind = bool
    elif algorithm.function == "uart_line" and not fields:
        kind = str
    elif algorithm.function in BOOLEAN_SOURCES and not fields:
        kind = bool
    elif algorithm.function in REDUCTIONS and not fields:
        return numeric(raw, metrics)
    elif algorithm.function == "pwm_stats" and fields == ["enough_periods"]:
        kind = bool
    elif fields:
        return numeric(raw, metrics)
    else:
        raise ValueError(f"Неверный тип ссылки {reference}")
    if isinstance(item, AnalysisVersion):
        # Validate operand types without manufacturing measurements or issuing a grade.
        return Operand(None, kind, reference)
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
        return Operand(None, kind, reference, "skipped")
    if item.status == "timeout":
        if kind is not str and algorithm.function != "bytes_equal":
            raise MissingData(f"Неожиданный тайм-аут {name}")
        return Operand(None, kind, reference, "timeout")
    if algorithm.function == "gpio_window" and isinstance(item.value, GpioWindow):
        return Operand(getattr(item.value, fields[0]), kind, reference)
    if algorithm.function in BOOLEAN_SOURCES and isinstance(item.value, bool):
        return Operand(item.value, bool, reference)
    if algorithm.function == "pwm_stats" and isinstance(item.value, PwmStats):
        return Operand(item.value.enough_periods, bool, reference)
    if kind is str and isinstance(item.value, str):
        return Operand(item.value, kind, reference)
    raise MissingData(f"Неверное значение {name}")


def validate_rubric(
    rubric: Rubric, algorithms: Mapping[str, AnalysisVersion], *, legacy: bool = False
) -> None:
    """Check all conditions, including ones which may be skipped during grading."""
    if rubric.gate is not None:
        _inspect(rubric.gate, algorithms, legacy=legacy)
    for rule in rubric.criteria:
        if legacy and not isinstance(rule, Proportional):
            raise ValueError(f"Модель {rule.model} требует версии 1.1.0")
        for predicate in (rule.applies_if, rule.requires):
            if predicate is not None:
                _inspect(predicate, algorithms, legacy=legacy)
        if isinstance(rule, Proportional):
            for check in rule.checks:
                _inspect(
                    check.condition if isinstance(check, WeightedCheck) else check,
                    algorithms,
                    legacy=legacy,
                )
        elif isinstance(rule, BinaryCriterion):
            _inspect(rule.condition, algorithms)
        else:
            numeric(rule.value, algorithms)


def decide(expr: dsl.Condition, metrics: dict[str, MetricResult]) -> Decision:
    return _inspect(expr, metrics)


def _inspect(expr: dsl.Condition, metrics: Metrics, *, legacy: bool = False) -> Decision:
    if isinstance(expr, (dsl.AllOf, dsl.AnyOf)):
        conjunction = isinstance(expr, dsl.AllOf)
        parts = expr.all if isinstance(expr, dsl.AllOf) else expr.any
        # Inspect every operand: a true sibling must not mask a damaged required record.
        decisions = [_inspect(part, metrics, legacy=legacy) for part in parts]
        passed = (all if conjunction else any)(item.passed for item in decisions)
        refs = tuple(ref for item in decisions for ref in item.references)
        reasons = {item.reason for item in decisions}
        reason = next((r for r in ("timeout", "skipped") if r in reasons), "condition_failed")
        return Decision(passed=passed, references=refs, reason=None if passed else reason)

    if isinstance(expr, str):
        operand = _operand(expr, metrics)
        if isinstance(operand, Number) or operand.kind is not bool:
            raise ValueError(f"Ожидалось логическое значение {expr}")
        return Decision(
            passed=operand.value is True,
            references=(expr[2:-1],),
            reason=None if operand.value else operand.reason or "condition_failed",
        )

    left = _operand(expr.left, metrics)
    right = _operand(expr.right, metrics)
    if isinstance(left, Number) and isinstance(right, Number):
        if legacy:
            raise ValueError("Числовое сравнение требует версии 1.1.0")
        return comparison(expr.operator, left, right)
    if isinstance(left, Number) or isinstance(right, Number):
        raise ValueError("Числовые метрики требуют числовой границы")
    if left.kind is not right.kind or expr.operator not in ("eq", "ne"):
        raise ValueError("Несовместимые значения или операция сравнения")
    refs = tuple(v.reference for v in (left, right) if v.reference is not None)
    reason = left.reason or right.reason
    if reason:
        return Decision(passed=False, references=refs, reason=reason)
    passed = (left.value == right.value) == (expr.operator == "eq")
    return Decision(passed=passed, references=refs, reason=None if passed else "mismatch")
