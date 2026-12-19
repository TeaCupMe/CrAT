"""Static expression checks. No evaluation of Python or user-defined code."""

import re
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from crat_contracts import scenario as dsl

from .source import Address, Source

REF = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)+)\}")
UNITS = {
    "ns": 1,
    "us": 1000,
    "ms": 1000000,
    "s": 1000000000,
    "Hz": 1,
    "kHz": 1000,
    "MHz": 1000000,
    "%": 1,
}
QUANTITY = re.compile(r"([0-9]+(?:\.[0-9]+)?)(ns|us|ms|s|Hz|kHz|MHz|%)")


@dataclass(frozen=True)
class Value:
    kind: str
    literal: Any = None
    pins: tuple[str, ...] = ()


type Names = dict[str, Value]


def literal(value: Any) -> Value:
    if isinstance(value, bool):
        return Value("boolean", value)
    if isinstance(value, int):
        return Value("integer", value)
    if isinstance(value, float):
        return Value("number", value)
    if isinstance(value, str):
        if match := QUANTITY.fullmatch(value):
            unit = match[2]
            return Value(
                "percent" if unit == "%" else "frequency" if unit.endswith("Hz") else "duration",
                value,
            )
        return Value("string", value)
    if isinstance(value, dict) and "hex" in value:
        return Value("bytes", value)
    return Value("compound", value)


def resolve(source: Source, path: Address, raw: Any, names: Names, expected: str = "") -> Value:
    result = literal(raw)
    if isinstance(raw, str) and "${" in raw:
        if "${" in REF.sub("", raw):
            source.fail(path, "reference", "Некорректная ссылка")
        result = Value("string")
        for match in REF.finditer(raw):
            key = match[1]
            if key not in names:
                source.fail(path, "unknown_reference", f"Недоступная ссылка {key}")
            if match[0] == raw:
                result = names[key]
            elif names[key].kind in {"bytes", "compound", "trace"}:
                source.fail(path, "type", f"Нельзя подставить {key} в строку")
    if result.kind == "bytes" and result.literal is not None:
        try:
            dsl.HexData.model_validate(result.literal)
        except ValueError:
            source.fail(path, "invalid_hex", "Укажите последовательность байтов в hex")
    if (
        expected
        and result.kind != expected
        and not (expected == "number" and result.kind == "integer")
    ):
        source.fail(path, "type", f"Ожидается {expected}, получено {result.kind}")
    return result


def quantity(
    source: Source,
    path: Address,
    raw: Any,
    names: Names,
    kind: str = "duration",
    *,
    zero: bool = False,
) -> int:
    value = resolve(source, path, raw, names, kind)
    match = QUANTITY.fullmatch(str(value.literal))
    if not match or len(match[1]) > 24:
        source.fail(path, "unit", f"Требуется константа с единицей {kind}")
    amount = Decimal(match[1]) * UNITS[match[2]]
    if kind == "percent":
        if amount > 100:
            source.fail(path, "range", "Заполнение превышает 100%")
        return int(amount)
    if (not zero and not amount) or amount > 2**53 - 1 or amount != int(amount):
        source.fail(path, "range", "Недопустимое значение или точность величины")
    return int(amount)


def condition(source: Source, path: Address, expr: dsl.Condition, names: Names) -> None:
    if isinstance(expr, str):
        resolve(source, path, expr, names, "boolean")
    elif isinstance(expr, dsl.Compare):
        a = resolve(source, (*path, "left"), expr.left, names)
        b = resolve(source, (*path, "right"), expr.right, names)
        numeric = {"integer", "number"}
        if a.kind != b.kind and not {a.kind, b.kind} <= numeric:
            source.fail(path, "dimension", f"Несовместимые величины {a.kind} и {b.kind}")
        if expr.operator not in ("eq", "ne") and a.kind not in numeric | {
            "duration",
            "frequency",
            "percent",
        }:
            source.fail(path, "comparison", f"Порядок не определён для {a.kind}")
    else:
        key, parts = ("all", expr.all) if isinstance(expr, dsl.AllOf) else ("any", expr.any)
        for i, part in enumerate(parts):
            condition(source, (*path, key, i), part, names)
