"""Read one declarative YAML document, preserving text and editor coordinates."""

import math
import re
from dataclasses import dataclass, field
from typing import Any, Never, cast

import yaml
from pydantic import ValidationError
from yaml.error import MarkedYAMLError
from yaml.nodes import MappingNode, Node, ScalarNode, SequenceNode

from crat_contracts.scenario import Scenario

type Address = tuple[str | int, ...]
MAX_BYTES = 1024 * 1024


def format_path(path: Address) -> str:
    return "".join(f"[{p}]" if isinstance(p, int) else f".{p}" for p in path).lstrip(".") or "$"


@dataclass(frozen=True)
class Position:
    line: int
    column: int


class ScenarioError(ValueError):
    def __init__(self, name: str, pos: Position, path: Address, code: str, message: str):
        self.filename, self.line, self.column = name, pos.line, pos.column
        self.path, self.code, self.message = format_path(path), code, message
        super().__init__(f"{name}:{pos.line}:{pos.column}: {self.path} [{code}] {message}")


@dataclass
class Source:
    text: str
    filename: str
    values: dict[Address, Position] = field(default_factory=dict[Address, Position])
    keys: dict[Address, Position] = field(default_factory=dict[Address, Position])

    def fail(self, path: Address, code: str, message: str, *, key: bool = False) -> Never:
        current = path
        while current and current not in self.values:
            current = current[:-1]
        pos = self.values.get(current, Position(1, 1))
        if key:
            pos = self.keys.get(path, pos)
        raise ScenarioError(self.filename, pos, path, code, message)

    def _read(self, node: Node, path: Address) -> Any:
        mark = Position(node.start_mark.line + 1, node.start_mark.column + 1)
        self.values[path] = mark
        if len(path) > 96:
            self.fail(path, "yaml_depth", "Слишком глубокая вложенность YAML")
        if node.tag != "tag:yaml.org,2002:" + (
            "map"
            if isinstance(node, MappingNode)
            else "seq"
            if isinstance(node, SequenceNode)
            else "str"
        ):
            self.fail(path, "yaml_tag", "Недопустимый тег YAML")
        if isinstance(node, MappingNode):
            result: dict[str, Any] = {}
            for k, v in cast(list[tuple[Node, Node]], node.value):
                if not isinstance(k, ScalarNode) or k.tag != "tag:yaml.org,2002:str":
                    self.fail(path, "yaml_key", "Нужен строковый ключ")
                name = str(k.value)
                child = (*path, name)
                self.keys[child] = Position(k.start_mark.line + 1, k.start_mark.column + 1)
                if name in result:
                    self.fail(child, "duplicate_key", f"Повтор ключа {name}", key=True)
                result[name] = self._read(v, child)
            return result
        if isinstance(node, SequenceNode):
            return [
                self._read(child, (*path, i))
                for i, child in enumerate(cast(list[Node], node.value))
            ]
        if not isinstance(node, ScalarNode):
            self.fail(path, "yaml_type", "Неизвестный тип узла")
        value = str(node.value)
        # BaseLoader avoids YAML 1.1 conversions such as ON/NO to booleans or 012 to octal.
        if node.style is not None:
            return value
        if value in ("true", "false"):
            return value == "true"
        if value in ("", "~", "null"):
            self.fail(path, "empty_value", "Нужно значение. Для пустых аргументов укажите {}")
        if re.fullmatch(r"-?(0|[1-9][0-9]*)(\.[0-9]+)?([eE][+-]?[0-9]+)?", value):
            if re.fullmatch("-?[0-9]+", value):
                if len(value) > 17 or abs(int(value)) > 2**53 - 1:
                    self.fail(path, "integer_range", "Целое вне точного диапазона JSON")
                return int(value)
            number = float(value)
            if not math.isfinite(number):
                self.fail(path, "number_range", "Число вне диапазона")
            return number
        return value

    def parse(self) -> Scenario:
        if len(self.text.encode("utf-8")) > MAX_BYTES:
            self.fail((), "size_limit", "Размер YAML превышает 1 МиБ")
        try:
            loader = _Loader(self.text)
            try:
                root = loader.get_single_node()
                if not isinstance(root, MappingNode):
                    self.fail((), "document", "Ожидается один YAML-документ с отображением")
                raw = self._read(root, ())
            finally:
                loader.dispose()  # pyright: ignore[reportUnknownMemberType]  # untyped PyYAML stub
        except MarkedYAMLError as exc:
            mark = exc.problem_mark or exc.context_mark
            pos = Position(mark.line + 1, mark.column + 1) if mark else Position(1, 1)
            raise ScenarioError(self.filename, pos, (), "yaml", str(exc.problem)) from exc
        except (yaml.YAMLError, RecursionError) as exc:
            self.fail((), "yaml", str(exc))
        try:
            return Scenario.model_validate(raw)
        except ValidationError as exc:
            # Pydantic inserts union tags into locations. Only follow actual YAML nodes.
            errors = exc.errors(include_input=False)
            error = errors[0]
            # A comparison or group also tries the short boolean-reference form.
            # Prefer its actual field error over "expected string" on the group.
            if "constrained-str" in error["loc"]:
                start = error["loc"].index("constrained-str")
                prefix = error["loc"][:start]
                for candidate in errors[1:]:
                    loc = candidate["loc"]
                    if loc[:start] != prefix:
                        break
                    if len(loc) > start + 1 and candidate["type"] not in (
                        "missing",
                        "extra_forbidden",
                        "model_type",
                    ):
                        error = candidate
                        break
            path: Address = ()
            for part in error["loc"]:
                if (*path, part) in self.values:
                    path = (*path, part)
            code, message = error["type"], error["msg"]
            if code == "missing":
                path = (*path, error["loc"][-1])
                message = "Отсутствует обязательное поле"
            if code == "extra_forbidden":
                message = "Неизвестное поле"
            if code in ("union_tag_invalid", "union_tag_not_found"):
                message = "Шаг должен содержать ровно одну известную операцию"
                keys = [
                    k
                    for k in self.keys
                    if k[:-1] == path and k[-1] not in ("id", "name", "on_timeout")
                ]
                if keys:
                    path = keys[-1]
                code = "operation"
            if path and path[-1] in (
                "duration",
                "timeout",
                "startup_delay",
                "offset",
                "tolerance",
                "max_channel_skew",
            ):
                code, message = (
                    "duration",
                    "Укажите время с единицей ns, us, ms или s, например 100ms",
                )
            self.fail(path, code, message, key=code in ("extra_forbidden", "operation"))


class _Loader(yaml.BaseLoader):
    def compose_node(self, parent: Node | None, index: int) -> Node | None:
        node = super().compose_node(parent, index)
        if self.anchors and node is not None:
            raise MarkedYAMLError(
                problem="Якоря и ссылки YAML запрещены", problem_mark=node.start_mark
            )
        return node
