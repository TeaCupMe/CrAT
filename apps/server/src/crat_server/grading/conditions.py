"""Evaluate typed rubric conditions without executing user code."""

from collections.abc import Mapping
from dataclasses import dataclass

from crat_contracts import scenario as dsl
from crat_contracts.attempts import AnalysisVersion
from crat_contracts.common import Contract
from crat_scenario.values import REF

from ..analysis import GpioWindow, MetricResult
from ..documents import Proportional, Rubric, WeightedCheck


class MissingData(ValueError):
    """An observation required for a numerical grade is absent or damaged."""


class Inconclusive(ValueError):
    """Measurement uncertainty prevents a decision."""


class Decision(Contract):
    passed: bool
    reason: str | None = None
    references: tuple[str, ...] = ()


@dataclass(frozen=True)
class Operand:
    value: bool | str | None
    kind: type[bool] | type[str]
    reference: str | None = None
    reason: str | None = None


type Metrics = Mapping[str, MetricResult] | Mapping[str, AnalysisVersion]


def _operand(raw: object, metrics: Metrics) -> Operand:
    if isinstance(raw, bool):
        return Operand(raw, bool)
    if not isinstance(raw, str):
        raise ValueError("Для первой лабораторной нужны логические значения или строки")
    match = REF.fullmatch(raw)
    if not match:
        if "${" in raw:
            raise ValueError(f"Некорректная ссылка {raw}")
        return Operand(raw, str)
    reference = match[1]
    scope, name, *fields = reference.split(".")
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
        if kind is not str:
            raise MissingData(f"Неожиданный тайм-аут {name}")
        return Operand(None, kind, reference, "timeout")
    if kind is bool and isinstance(item.value, GpioWindow):
        return Operand(getattr(item.value, fields[0]), kind, reference)
    if kind is str and isinstance(item.value, str):
        return Operand(item.value, kind, reference)
    raise MissingData(f"Неверное значение {name}")


def validate_rubric(rubric: Rubric, algorithms: Mapping[str, AnalysisVersion]) -> None:
    """Check all conditions, including ones which may be skipped during grading."""
    if rubric.gate is not None:
        _inspect(rubric.gate, algorithms)
    for rule in rubric.criteria:
        if not isinstance(rule, Proportional):
            raise ValueError(f"Модель {rule.model} пока не поддерживается")
        for predicate in (rule.applies_if, rule.requires):
            if predicate is not None:
                _inspect(predicate, algorithms)
        for check in rule.checks:
            _inspect(check.condition if isinstance(check, WeightedCheck) else check, algorithms)


def decide(expr: dsl.Condition, metrics: dict[str, MetricResult]) -> Decision:
    return _inspect(expr, metrics)


def _inspect(expr: dsl.Condition, metrics: Metrics) -> Decision:
    if isinstance(expr, (dsl.AllOf, dsl.AnyOf)):
        conjunction = isinstance(expr, dsl.AllOf)
        parts = expr.all if isinstance(expr, dsl.AllOf) else expr.any
        # Inspect every operand: a true sibling must not mask a damaged required record.
        decisions = [_inspect(part, metrics) for part in parts]
        passed = (all if conjunction else any)(item.passed for item in decisions)
        refs = tuple(ref for item in decisions for ref in item.references)
        reasons = {item.reason for item in decisions}
        reason = next((r for r in ("timeout", "skipped") if r in reasons), "condition_failed")
        return Decision(passed=passed, references=refs, reason=None if passed else reason)

    if isinstance(expr, str):
        operand = _operand(expr, metrics)
        if operand.kind is not bool:
            raise ValueError(f"Ожидалось логическое значение {expr}")
        return Decision(
            passed=operand.value is True,
            references=(expr[2:-1],),
            reason=None if operand.value else operand.reason or "condition_failed",
        )

    left = _operand(expr.left, metrics)
    right = _operand(expr.right, metrics)
    if left.kind is not right.kind or expr.operator not in ("eq", "ne"):
        raise ValueError("Несовместимые значения или операция сравнения")
    refs = tuple(v.reference for v in (left, right) if v.reference is not None)
    reason = left.reason or right.reason
    if reason:
        return Decision(passed=False, references=refs, reason=reason)
    passed = (left.value == right.value) == (expr.operator == "eq")
    return Decision(passed=passed, references=refs, reason=None if passed else "mismatch")
