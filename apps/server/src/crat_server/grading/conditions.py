"""Evaluate typed rubric conditions without executing user code."""

from dataclasses import dataclass

from crat_contracts import scenario as dsl
from crat_contracts.common import Contract
from crat_scenario.values import REF

from ..analysis import GpioWindow, MetricResult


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


def _operand(raw: object, metrics: dict[str, MetricResult]) -> Operand:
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
    if item.algorithm.function == "gpio_window":
        if len(fields) != 1 or fields[0] not in GpioWindow.model_fields:
            raise ValueError(f"Неизвестное поле {reference}")
        kind = bool
    elif item.algorithm.function == "uart_line" and not fields:
        kind = str
    else:
        raise ValueError(f"Неверный тип ссылки {reference}")
    if item.status == "uncertain":
        raise Inconclusive(f"{name}: {item.reason}")
    if item.status == "technical_error":
        raise MissingData(f"{name}: {item.reason}")
    if item.status == "skipped":
        cause = metrics.get(item.reason or "")
        if cause is None or cause.status != "timeout" or cause.test != item.test:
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


def decide(expr: dsl.Condition, metrics: dict[str, MetricResult]) -> Decision:
    if isinstance(expr, (dsl.AllOf, dsl.AnyOf)):
        conjunction = isinstance(expr, dsl.AllOf)
        parts = expr.all if isinstance(expr, dsl.AllOf) else expr.any
        # Inspect every operand: a true sibling must not mask a damaged required record.
        decisions = [decide(part, metrics) for part in parts]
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
