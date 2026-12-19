"""L3. Grade time intervals and sampled signals without conflating the measured quantities."""

import json

import pytest
from tests.integration.test_grading import EXAMPLES, SCALE, SOURCE, run_lab
from tests.integration.test_signals import F103, F411, capture

from crat_runner.simulation import Simulation
from crat_server.analysis import Analysis, analyze
from crat_server.grading import evaluate


@pytest.mark.parametrize(("delay", "expected"), [(5, "100.00"), (30, "62.50")])
def test_mixed_example(delay: int, expected: str) -> None:
    source = (EXAMPLES / "rubrics/uart_gpio_models.yaml").read_text("utf8")
    data = run_lab(Simulation(reply_end_ns=delay * 1_000_000))
    result = evaluate(data, source, scale=SCALE)
    assert result.grade and result.grade.value == expected, result.error
    assert len(result.criteria) == 4 and result.maximum == 100


def rubric(**options: object) -> str:
    return json.dumps(
        {
            "schema_version": "1.0",
            "kind": "rubric",
            "metadata": {"id": "signal", "name": "Signal"},
            "criteria": [{"id": "metric", "name": "Score", "points": 10, **options}],
        }
    )


def recorded(example: str, target: str = F411) -> Analysis:
    scenario, run, _ = capture(example, target)
    result = analyze(scenario, run)
    assert result.status == "ok"
    return result


@pytest.mark.parametrize("target", [F103, F411])
@pytest.mark.parametrize(
    ("sample", "path", "operator", "threshold"),
    [
        ("input_response", "elapsed_ns", "le", 126000),
        ("paired_outputs", "elapsed_ns", "lt", 4001),
        ("uart_packet", "", "eq", True),
        ("uart_packet", "elapsed_ns", "le", 10000000),
        ("pwm_output", "enough_periods", "eq", True),
        ("pwm_output", "periods", "eq", 9),
    ],
)
def test_grade_recorded_signals(
    target: str, sample: str, path: str, operator: str, threshold: int | bool
) -> None:
    data = recorded(sample, target)
    field = "metrics." + data.metrics[0].id + ("." + path if path else "")
    source = rubric(
        model="binary",
        condition={"left": "${" + field + "}", "operator": operator, "right": threshold},
    )
    result = evaluate(data, source, scale=SCALE)
    assert result.grade and result.grade.value == "100.00", result.error
    assert result.criteria[0].checks[0].references == (field,)
    assert (
        evaluate(data, source, scale=SCALE, engine_version="1.0.0").status == "CONFIGURATION_ERROR"
    )


@pytest.mark.parametrize(
    ("operator", "threshold", "status", "grade"),
    [
        ("lt", 126000, "INCONCLUSIVE", None),
        ("le", 126000, "COMPLETED", "100.00"),
        ("gt", 124000, "INCONCLUSIVE", None),
        ("ge", 124000, "COMPLETED", "100.00"),
        ("ne", 125000, "INCONCLUSIVE", None),
        ("eq", 125000, "INCONCLUSIVE", None),
        ("gt", 126000, "COMPLETED", "0.00"),
        ("ne", 126001, "COMPLETED", "100.00"),
        ("lt", True, "CONFIGURATION_ERROR", None),
    ],
)
def test_uncertainty(operator: str, threshold: int | bool, status: str, grade: str | None) -> None:
    data = recorded("input_response")
    ref = "${metrics." + data.metrics[0].id + ".elapsed_ns}"
    source = rubric(
        model="binary", condition={"left": ref, "operator": operator, "right": threshold}
    )
    result = evaluate(data, source, scale=SCALE)
    assert result.status == status and (result.grade.value if result.grade else None) == grade


def test_possible_scores_check_all_steps() -> None:
    data = recorded("input_response")
    ref = "${metrics." + data.metrics[0].id + ".elapsed_ns}"

    def stepped(limit: int) -> str:
        return rubric(
            model="stepped",
            value=ref,
            bands=[{"up_to": limit, "points": 4}, {"up_to": limit + 1, "points": 9}],
            otherwise=4,
        )

    # Both ends have the same score. An internal band makes the result inconclusive.
    assert evaluate(data, stepped(125000), scale=SCALE).status == "INCONCLUSIVE"
    result = evaluate(data, stepped(126000), scale=SCALE)
    assert result.grade and result.grade.value == "40.00"
    varying = rubric(model="linear", value=ref, zero_at=200000, full_at=100000)
    assert evaluate(data, varying, scale=SCALE).status == "INCONCLUSIVE"


@pytest.mark.parametrize(
    ("zero", "full", "expected"),
    [(0, 12, "75.00"), (12, 0, "25.00"), (2, 6, "100.00"), (11, 14, "0.00")],
)
def test_linear_both_directions(zero: int, full: int, expected: str) -> None:
    data = recorded("pwm_output")
    ref = "${metrics." + data.metrics[0].id + ".periods}"
    result = evaluate(
        data, rubric(model="linear", value=ref, zero_at=zero, full_at=full), scale=SCALE
    )
    assert result.grade and result.grade.value == expected


def test_elapsed_measures_must_match() -> None:
    data = recorded("input_response")
    other = recorded("paired_outputs").metrics[0].model_copy(update={"id": "other"})
    combined = data.model_copy(update={"metrics": (*data.metrics, other)})
    source = rubric(
        model="binary",
        condition={
            "left": "${metrics." + data.metrics[0].id + ".elapsed_ns}",
            "operator": "le",
            "right": "${metrics.other.elapsed_ns}",
        },
    )
    result = evaluate(combined, source, scale=SCALE)
    assert result.status == "CONFIGURATION_ERROR" and result.grade is None
    assert result.error and "Несовместимые" in result.error


def test_timeout_remains_failure_and_measurement_requires_precision() -> None:
    data = recorded("input_response")
    metric = data.metrics[0]
    ref = "${metrics." + metric.id + ".elapsed_ns}"
    rule = rubric(model="stepped", value=ref, bands=[{"up_to": 200000, "points": 10}], otherwise=5)
    bad = data.model_copy(update={"metrics": (metric.model_copy(update={"uncertainty_ns": None}),)})
    assert evaluate(bad, rule, scale=SCALE).status == "TECHNICAL_ERROR"
    silent = data.model_copy(
        update={
            "metrics": (
                metric.model_copy(update={"status": "timeout", "elapsed_ns": None, "value": None}),
            )
        }
    )
    result = evaluate(silent, rule, scale=SCALE)
    assert result.grade and result.grade.value == "0.00"
    assert result.criteria[0].checks[0].reason == "timeout"


def test_versioned_replay_uses_original_conditions() -> None:
    data = run_lab(Simulation())
    old = evaluate(data, SOURCE, scale=SCALE, engine_version="1.0.0")
    current = evaluate(data, SOURCE, scale=SCALE)
    assert old.grade == current.grade and old.grade is not None
    assert old.criteria == current.criteria and old.calculation_sha256 != current.calculation_sha256
    intermediate = evaluate(data, SOURCE, scale=SCALE, engine_version="1.1.0")
    assert intermediate.grade == old.grade and intermediate.criteria == current.criteria
    assert old.inputs.engine_version == "1.0.0" and current.inputs.engine_version == "1.2.0"
    updated = rubric(
        model="proportional",
        checks=[{"left": "${metrics.boot_reply.elapsed_ns}", "operator": "lt", "right": 100000000}],
    )
    assert (
        evaluate(data, updated, scale=SCALE, engine_version="1.0.0").status == "CONFIGURATION_ERROR"
    )
    assert evaluate(data, updated, scale=SCALE).status == "COMPLETED"
