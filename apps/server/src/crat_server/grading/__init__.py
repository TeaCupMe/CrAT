"""Reproducible evaluation of one analysis. No publication or database writes."""

import hashlib
import json
from decimal import ROUND_HALF_UP, Decimal, localcontext
from fractions import Fraction
from typing import Literal

from crat_contracts.attempts import AnalysisVersion, CheckVersion, Grade, GradeScale, Submission
from crat_contracts.common import Contract

from .. import pa1
from ..analysis import REPLAY_VERSIONS, SINGLE_VERSIONS, VERSIONS, Analysis, MetricResult
from ..analysis.functions import AggregateValue
from ..analysis.series import REDUCTIONS, consistent_series
from ..content import Content
from ..documents import (
    BinaryCriterion,
    Proportional,
    Rubric,
    Rule,
    WeightedCheck,
    validate_document,
)
from .conditions import Decision, Inconclusive, MissingData, decide, validate_rubric
from .numbers import numeric, score

ENGINE_VERSION = "1.2.0"
SUPPORTED_ENGINES = ("1.0.0", "1.1.0", ENGINE_VERSION)


class Inputs(Contract):
    engine_version: str
    rubric_sha256: str
    scenario_sha256: str
    image_sha256: str
    run_sha256: str | None
    analysis_sha256: str
    algorithms: tuple[AnalysisVersion, ...]
    scale: GradeScale
    check: CheckVersion | None


class CheckResult(Decision):
    weight: Decimal


class CriterionResult(Contract):
    id: str
    name: str
    maximum: Decimal
    earned: Decimal
    applicable: bool
    reason: str | None
    checks: tuple[CheckResult, ...]


class Evaluation(Contract):
    inputs: Inputs
    calculation_sha256: str
    status: Literal["COMPLETED", "TECHNICAL_ERROR", "INCONCLUSIVE", "CONFIGURATION_ERROR"]
    error: str | None = None
    gate: Decision | None = None
    criteria: tuple[CriterionResult, ...] = ()
    earned: Decimal | None = None
    maximum: Decimal | None = None
    normalized: Decimal | None = None
    grade: Grade | None = None


def _digest(document: Contract) -> str:
    encoded = json.dumps(document.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode()).hexdigest()


def analysis_digest(analysis: Analysis) -> str:
    """Canonical digest shared by primary evaluation and saved-run approval."""
    return _digest(analysis)


def _verify(inputs: Inputs, analysis: Analysis) -> dict[str, MetricResult]:
    if inputs.engine_version not in SUPPORTED_ENGINES:
        raise ValueError(f"Недоступная версия расчёта {inputs.engine_version}")
    if inputs.check:
        check = inputs.check
        if (
            check.scenario.sha256 != inputs.scenario_sha256
            or check.rubric.sha256 != inputs.rubric_sha256
        ):
            raise ValueError("Версия сценария или рубрики отличается от зафиксированной")
        if tuple(sorted(check.analysis, key=lambda a: a.function)) != inputs.algorithms:
            raise ValueError("Версии анализа отличаются от зафиксированных")
    catalog = {"1.0.0": VERSIONS, "1.1.0": SINGLE_VERSIONS, "1.2.0": REPLAY_VERSIONS}[
        inputs.engine_version
    ]
    if (
        inputs.check
        and inputs.scenario_sha256 == pa1.SCENARIO
        and inputs.rubric_sha256 == pa1.RUBRIC
        and inputs.image_sha256 == pa1.IMAGE
        and inputs.check.analysis == tuple(pa1.ALGORITHMS.values())
        and inputs.engine_version == ENGINE_VERSION
    ):
        catalog = pa1.ALGORITHMS
    for algorithm in inputs.algorithms:
        if catalog.get(algorithm.function) != algorithm:
            raise ValueError(f"Недоступная версия {algorithm.function} {algorithm.version}")
    if analysis.status in ("technical_error", "limit_exceeded", "aborted"):
        raise MissingData(analysis.error or analysis.status)
    if analysis.status == "uncertain":
        raise Inconclusive(analysis.error or "Погрешность не позволяет определить результат")
    groups: dict[str, list[MetricResult]] = {}
    for metric in analysis.metrics:
        groups.setdefault(metric.id, []).append(metric)
    metrics: dict[str, MetricResult] = {}
    covered: set[str] = set()
    for name, rows in groups.items():
        first = rows[0]
        if any(
            row.iteration != index
            or row.algorithm != first.algorithm
            or row.test != first.test
            or row.measurement != first.measurement
            for index, row in enumerate(rows, 1)
        ):
            raise MissingData(f"Нарушена последовательность наблюдений {name}")
        if first.algorithm.function in REDUCTIONS:
            aggregate = first.value
            source = groups.get(first.measurement)
            if (
                len(rows) != 1
                or not isinstance(aggregate, AggregateValue)
                or first.status != "ok"
                or not source
                or first.measurement != aggregate.source_metric
                or source[0].algorithm.function in REDUCTIONS
                or first.test != source[0].test
                or aggregate.count != len(source)
                or not consistent_series(
                    first.algorithm.function, aggregate, source[0].algorithm.function, source
                )
            ):
                raise MissingData(f"Неполная серия для {name}")
            covered.add(first.measurement)
        # An unaggregated series is never silently projected to its first value.
        if len(rows) == 1:
            metrics[name] = first
    for name, rows in groups.items():
        if len(rows) > 1 and name not in covered:
            raise ValueError(f"Для {name} требуется явное агрегирование")
    return metrics


def _decimal(value: Fraction) -> Decimal:
    # Allow enough guard digits to distinguish either side of a half-cent boundary.
    with localcontext() as context:
        context.prec = max(50, len(str(value.numerator)) + len(str(value.denominator)) + 4)
        return Decimal(value.numerator) / Decimal(value.denominator)


def _grade(ratio: Fraction, scale: GradeScale) -> Grade:
    scaled = _decimal(ratio * Fraction(Decimal(scale.maximum)))
    with localcontext() as context:
        context.prec = max(50, scaled.adjusted() + 4)
        rounded = scaled.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return Grade(value=format(rounded, "f"), scale=scale)


def _criterion(
    rule: Rule, metrics: dict[str, MetricResult], gate: Decision | None
) -> tuple[CriterionResult, Fraction]:
    applies = decide(rule.applies_if, metrics) if rule.applies_if is not None else None
    if applies and not applies.passed and applies.reason not in ("skipped", "timeout"):
        return CriterionResult(
            id=rule.id,
            name=rule.name,
            maximum=Decimal(0),
            earned=Decimal(0),
            applicable=False,
            reason="not_applicable",
            checks=(),
        ), Fraction()
    required = decide(rule.requires, metrics) if rule.requires is not None else None
    checks: list[CheckResult] = []
    if isinstance(rule, Proportional):
        for item in rule.checks:
            if isinstance(item, WeightedCheck):
                decision = decide(item.condition, metrics)
                weight = item.weight
            else:
                decision = decide(item, metrics)
                weight = Decimal(1)
            checks.append(CheckResult(**decision.model_dump(), weight=weight))
        total = sum((Fraction(c.weight) for c in checks), Fraction())
        passed = sum((Fraction(c.weight) for c in checks if c.passed), Fraction())
        earned = Fraction(rule.points) * passed / total
    else:
        if isinstance(rule, BinaryCriterion):
            decision = decide(rule.condition, metrics)
            earned = Fraction(rule.points) if decision.passed else Fraction()
        else:
            decision, earned = score(rule, numeric(rule.value, metrics))
        checks.append(CheckResult(**decision.model_dump(), weight=Decimal(1)))
    reason = None
    if gate and not gate.passed:
        reason = "gate_failed"
        earned = Fraction()
    elif applies and not applies.passed:
        reason = applies.reason
        earned = Fraction()
    elif required and not required.passed:
        reason = "requires_failed"
        earned = Fraction()
    elif not rule.points:
        reason = "zero_maximum"
    elif not all(check.passed for check in checks):
        reason = "checks_failed"
    return CriterionResult(
        id=rule.id,
        name=rule.name,
        maximum=rule.points,
        earned=_decimal(earned),
        applicable=True,
        reason=reason,
        checks=tuple(checks),
    ), earned


def evaluate(
    analysis: Analysis,
    rubric_yaml: str,
    *,
    scale: GradeScale,
    check: CheckVersion | None = None,
    engine_version: str = ENGINE_VERSION,
) -> Evaluation:
    """A new immutable result for exactly one analysis, rubric source and submission scale."""
    versions = {(m.algorithm.function, m.algorithm.version): m.algorithm for m in analysis.metrics}
    algorithms = tuple(versions[key] for key in sorted(versions))
    inputs = Inputs(
        engine_version=engine_version,
        rubric_sha256=hashlib.sha256(rubric_yaml.encode()).hexdigest(),
        scenario_sha256=analysis.scenario_sha256,
        image_sha256=analysis.image_sha256,
        run_sha256=analysis.run_sha256,
        analysis_sha256=analysis_digest(analysis),
        algorithms=algorithms,
        scale=scale,
        check=check,
    )
    digest = _digest(inputs)
    try:
        metrics = _verify(inputs, analysis)
        rubric = validate_document("rubric", rubric_yaml)
        assert isinstance(rubric, Rubric)
        validate_rubric(
            rubric,
            {name: item.algorithm for name, item in metrics.items()},
            legacy=engine_version == "1.0.0",
        )
        gate = decide(rubric.gate, metrics) if rubric.gate is not None else None
        criteria: list[CriterionResult] = []
        earned = maximum = Fraction()
        for rule in rubric.criteria:
            result, points = _criterion(rule, metrics, gate)
            criteria.append(result)
            earned += points
            maximum += Fraction(result.maximum)
        if not maximum:
            raise ValueError("Доступный максимум равен нулю")
        ratio = earned / maximum
        return Evaluation(
            inputs=inputs,
            calculation_sha256=digest,
            status="COMPLETED",
            gate=gate,
            criteria=tuple(criteria),
            earned=_decimal(earned),
            maximum=_decimal(maximum),
            normalized=_decimal(ratio),
            grade=_grade(ratio, scale),
        )
    except MissingData as exc:
        return Evaluation(
            inputs=inputs, calculation_sha256=digest, status="TECHNICAL_ERROR", error=str(exc)
        )
    except Inconclusive as exc:
        return Evaluation(
            inputs=inputs, calculation_sha256=digest, status="INCONCLUSIVE", error=str(exc)
        )
    except ValueError as exc:
        return Evaluation(
            inputs=inputs, calculation_sha256=digest, status="CONFIGURATION_ERROR", error=str(exc)
        )


def evaluate_submission(
    content: Content,
    submission: Submission,
    analysis: Analysis,
    *,
    engine_version: str = ENGINE_VERSION,
) -> Evaluation:
    """Read the exact versions and LMS scale pinned when the firmware was submitted."""
    check = content.check_version(submission.check_version_id)
    source = content.version(check.rubric.id).source_yaml
    if submission.firmware.sha256 != analysis.image_sha256:
        raise ValueError("Комплект измерений относится к другому образу")
    return evaluate(
        analysis, source, scale=submission.scale, check=check, engine_version=engine_version
    )
