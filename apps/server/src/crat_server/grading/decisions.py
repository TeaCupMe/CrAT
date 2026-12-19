"""Decisions shared by range checks and boolean rubric predicates."""

from collections.abc import Mapping

from crat_contracts.attempts import AnalysisVersion
from crat_contracts.common import Contract

from ..analysis import MetricResult

type Metrics = Mapping[str, MetricResult] | Mapping[str, AnalysisVersion]


class MissingData(ValueError):
    """An observation required for a numerical grade is absent or damaged."""


class Inconclusive(ValueError):
    """Measurement uncertainty prevents a decision."""


class Decision(Contract):
    passed: bool
    reason: str | None = None
    references: tuple[str, ...] = ()
