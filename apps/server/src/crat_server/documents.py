"""Document validation at the publication boundary. Draft text is always editable."""

from decimal import Decimal
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import Field, StrictFloat, model_validator

from crat_contracts.attempts import AnalysisVersion
from crat_contracts.common import Contract, Document, Text
from crat_contracts.hardware import HardwareProfile, HardwareRequirements
from crat_contracts.scenario import Condition, Id, Metadata, Reference, Scenario
from crat_scenario import parse_scenario
from crat_scenario.check_hardware import parse_document
from crat_scenario.hardware import get_platform, validate_profile

type Kind = Literal["scenario", "hardware_profile", "hardware_requirements", "rubric", "check"]
type Points = Annotated[Decimal, Field(ge=0)]


class Criterion(Contract):
    id: Id
    name: Text
    points: Points
    group: Id | None = None
    requires: Condition | None = None
    applies_if: Condition | None = None


class BinaryCriterion(Criterion):
    model: Literal["binary"]
    condition: Condition


class WeightedCheck(Contract):
    condition: Condition
    weight: Annotated[Decimal, Field(gt=0)] = Decimal(1)


class Proportional(Criterion):
    model: Literal["proportional"]
    checks: Annotated[tuple[Condition | WeightedCheck, ...], Field(min_length=1)]


class Band(Contract):
    up_to: StrictFloat
    points: Points


class Stepped(Criterion):
    model: Literal["stepped"]
    value: Reference
    bands: Annotated[tuple[Band, ...], Field(min_length=1)]
    otherwise: Points

    @model_validator(mode="after")
    def ordered(self) -> Self:
        limits = [b.up_to for b in self.bands]
        if limits != sorted(set(limits)):
            raise ValueError("Границы ступеней должны возрастать")
        if max(self.otherwise, *(b.points for b in self.bands)) > self.points:
            raise ValueError("Баллы превышают максимум критерия")
        return self


class Linear(Criterion):
    model: Literal["linear"]
    value: Reference
    zero_at: StrictFloat
    full_at: StrictFloat

    @model_validator(mode="after")
    def distinct_bounds(self) -> Self:
        if self.zero_at == self.full_at:
            raise ValueError("Границы линейного критерия совпадают")
        return self


type Rule = Annotated[
    BinaryCriterion | Proportional | Stepped | Linear, Field(discriminator="model")
]


class Rubric(Document):
    kind: Literal["rubric"]
    metadata: Metadata
    gate: Condition | None = None
    criteria: Annotated[tuple[Rule, ...], Field(min_length=1)]

    @model_validator(mode="after")
    def validate_criteria(self) -> Self:
        if len({c.id for c in self.criteria}) != len(self.criteria):
            raise ValueError("Повтор идентификатора критерия")
        if not any(c.points for c in self.criteria):
            raise ValueError("Максимум рубрики должен быть положительным")
        return self


class Check(Document):
    kind: Literal["check"]
    scenario_version_id: UUID
    rubric_version_id: UUID
    requirements_version_id: UUID
    analysis: tuple[AnalysisVersion, ...]


type PublishedDocument = Scenario | HardwareProfile | HardwareRequirements | Rubric | Check


def validate_document(kind: Kind, source: str) -> PublishedDocument:
    if kind == "scenario":
        return parse_scenario(source).model
    if kind == "hardware_profile":
        profile = parse_document(source, HardwareProfile)
        validate_profile(profile)
        return profile
    if kind == "hardware_requirements":
        requirements = parse_document(source, HardwareRequirements)
        platform = get_platform(requirements.target.platform)
        for need in requirements.requirements:
            if need.capability == "uart":
                if need.interface not in platform.uart:
                    raise ValueError(f"Неизвестный интерфейс {need.interface}")
            elif len(set(need.pins)) != len(need.pins) or any(
                p not in platform.gpio or p in platform.reserved for p in need.pins
            ):
                raise ValueError(f"Недопустимые выводы {need.pins}")
        return requirements
    if kind == "rubric":
        return parse_document(source, Rubric, decimal_numbers=True)
    return parse_document(source, Check)
