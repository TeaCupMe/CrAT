"""Public entry points for editor buffers and UTF-8 files."""

import re
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path

from crat_contracts.hardware import HardwareProfile, HardwareRequirements
from crat_contracts.scenario import Scenario

from .analysis import Analyzer
from .hardware import Binding, HardwareError, check_hardware
from .limits import operation_bound
from .source import MAX_BYTES, Address, Position, ScenarioError, Source


@dataclass(frozen=True)
class ParsedScenario:
    source: Source
    model: Scenario
    operations: int
    metric_order: tuple[str, ...]
    requirements: HardwareRequirements
    requirement_paths: tuple[Address, ...]

    @cached_property
    def _execution_checked(self) -> bool:
        Analyzer(self.model, self.source, for_execution=True).validate()
        return True

    def check_execution(self) -> None:
        """Check live control flow without retroactively rejecting archived journals."""
        _ = self._execution_checked

    def check_profile(self, profile: HardwareProfile) -> tuple[Binding, ...]:
        try:
            return check_hardware(profile, self.requirements)
        except HardwareError as error:
            match = re.match(r"requirements\[(\d+)\]", error.path)
            if match:
                self.source.fail(self.requirement_paths[int(match[1])], error.code, str(error))
            if error.code == "platform_mismatch":
                self.source.fail(("target", "platform"), error.code, str(error))
            raise


def parse_scenario(text: str, filename: str = "<scenario>") -> ParsedScenario:
    source = Source(text, filename)
    model = source.parse()
    operations = operation_bound(model, source)
    analyzer = Analyzer(model, source)
    metric_order = analyzer.validate()
    requirements = analyzer.hardware.finish()
    return ParsedScenario(
        source,
        model,
        operations,
        metric_order,
        requirements,
        tuple(analyzer.hardware.needs.values()),
    )


def load_scenario(path: Path) -> ParsedScenario:
    with path.open("rb") as stream:
        data = stream.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise ScenarioError(
            str(path), Position(1, 1), (), "size_limit", "Размер YAML превышает 1 МиБ"
        )
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as error:
        prefix = data[: error.start].decode("utf-8")
        pos = Position(prefix.count("\n") + 1, len(prefix.rpartition("\n")[2]) + 1)
        raise ScenarioError(str(path), pos, (), "encoding", "Ожидается UTF-8") from error
    return parse_scenario(text, str(path))
