"""Read standalone YAML contracts and print their static DUT bindings."""

import argparse
import sys
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel
from yaml.nodes import MappingNode, Node

from crat_contracts.hardware import HardwareProfile, HardwareRequirements
from crat_scenario.hardware import check_hardware, validate_profile


class _Loader(yaml.SafeLoader):
    def compose_node(self, parent: Node | None, index: int) -> Node | None:
        node = super().compose_node(parent, index)
        if self.anchors:
            raise ValueError("Якоря и ссылки YAML запрещены")
        return node

    def construct_mapping(self, node: MappingNode, deep: bool = False) -> dict[Any, Any]:
        seen: set[str] = set()
        for key, _ in node.value:
            if not isinstance(key, yaml.ScalarNode) or key.tag != "tag:yaml.org,2002:str":
                raise ValueError(f"Строка {key.start_mark.line + 1}: нужен строковый ключ")
            if key.value in seen:
                raise ValueError(f"Строка {key.start_mark.line + 1}: повтор ключа {key.value}")
            seen.add(key.value)
        return super().construct_mapping(node, deep)


class _DecimalLoader(_Loader):
    """Keep the decimal literals of a scoring rubric exact."""

    def decimal_value(self, node: yaml.ScalarNode) -> Decimal:
        try:
            value = Decimal(node.value.replace("_", ""))
        except InvalidOperation as exc:
            raise ValueError("Некорректное десятичное число") from exc
        if not value.is_finite() or not -324 <= value.adjusted() <= 308:
            raise ValueError("Число вне диапазона")
        return value


_DecimalLoader.add_constructor("tag:yaml.org,2002:float", _DecimalLoader.decimal_value)


def parse_document[T: BaseModel](
    source: str, model: type[T], *, decimal_numbers: bool = False
) -> T:
    try:
        loader = _DecimalLoader if decimal_numbers else _Loader
        return model.model_validate(yaml.load(source, Loader=loader))
    except (yaml.YAMLError, RecursionError) as error:
        raise ValueError(str(error)) from error


def read_document[T: BaseModel](path: Path, model: type[T]) -> T:
    try:
        return parse_document(path.read_text(encoding="utf-8"), model)
    except ValueError as error:
        raise ValueError(f"{path}: {error}") from error


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Статическая проверка аппаратного профиля CrAT")
    parser.add_argument("profile", type=Path, help="YAML-профиль")
    parser.add_argument("requirements", nargs="?", type=Path, help="YAML-требования к DUT")
    args = parser.parse_args(argv)
    try:
        profile = read_document(args.profile, HardwareProfile)
        if args.requirements is None:
            validate_profile(profile)
        else:
            request = read_document(args.requirements, HardwareRequirements)
            for binding in check_hardware(profile, request):
                print(
                    f"{binding.endpoint} {binding.capability} -> "
                    f"{binding.instrument}.{binding.channel}"
                )
        print(
            f"{profile.id} v{profile.version}: статическая проверка пройдена. "
            "Физический допуск не проверялся."
        )
    except (ValueError, OSError) as error:
        print(error, file=sys.stderr)
        return 1
    return 0
