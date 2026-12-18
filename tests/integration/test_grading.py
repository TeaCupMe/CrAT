"""Grade one serialized analysis per run with the real first-lab rubric."""

import hashlib
import json
from decimal import Decimal
from pathlib import Path

import pytest

from crat_contracts.attempts import CheckVersion, GradeScale
from crat_contracts.hardware import HardwareProfile
from crat_runner.bench import VirtualBench
from crat_runner.execution import execute
from crat_runner.simulation import Firmware, Simulation
from crat_scenario import load_scenario
from crat_scenario.check_hardware import read_document
from crat_server.analysis import Analysis, analyze
from crat_server.grading import evaluate
from crat_server.grading.__main__ import main

EXAMPLES = Path(__file__).resolve().parents[2] / "examples"
RUBRIC = EXAMPLES / "rubrics/uart_gpio_points.yaml"
SOURCE = RUBRIC.read_bytes().decode()
SCALE = GradeScale(maximum="100")


def run_lab(model: Simulation) -> Analysis:
    lab = load_scenario(EXAMPLES / "scenarios/uart_gpio_control.yaml")
    profile = read_document(EXAMPLES / "profiles/bluepill_basic.yaml", HardwareProfile)
    bench = VirtualBench(profile, lab.requirements, model)
    image = b"E4 fixture"
    run = execute(lab, bench, image, sha256=hashlib.sha256(image).hexdigest())
    result = analyze(lab, run.to_dict())
    return Analysis.model_validate_json(result.model_dump_json())


@pytest.fixture(scope="module")
def reference() -> Analysis:
    return run_lab(Simulation())


@pytest.mark.parametrize(
    ("model", "points"),
    [
        (Simulation(), 100),
        (Simulation(firmware=Firmware.PARTIAL), 85),
        (Simulation(firmware=Firmware.FAKE), 0),
        (Simulation(firmware=Firmware.EMPTY), 0),
        (Simulation(silent_commands=frozenset({3})), 80),
        (Simulation(silent_commands=frozenset({2})), 65),
    ],
)
def test_six_grades(model: Simulation, points: int) -> None:
    analysis = run_lab(model)
    result = evaluate(analysis, SOURCE, scale=SCALE)
    assert result.status == "COMPLETED" and result.error is None
    assert result.grade and result.grade.value == f"{points}.00"
    assert result.earned == points and result.maximum == 100
    assert result.normalized == Decimal(points) / 100
    assert result.gate and result.gate.passed == (points != 0)
    by_id = {item.id: item for item in result.criteria}
    assert len(by_id) == 6 and sum(c.earned for c in result.criteria) == points
    if not points:
        assert all(c.earned == 0 and c.reason == "gate_failed" for c in result.criteria)
    if points in (80, 65):
        assert by_id["switching"].earned == (20 if points == 80 else 10)
        replies = by_id["acknowledgments"]
        assert replies.earned == (5 if points == 80 else 0)
        assert replies.checks[-1].reason == "skipped"
        assert replies.checks[1 if points == 80 else 0].reason == "timeout"
    if points == 85:
        assert by_id["invalid_input"].earned == 0
        assert by_id["invalid_input"].maximum == 15
        assert by_id["invalid_input"].checks[0].reason == "timeout"
        scaled = evaluate(analysis, SOURCE, scale=GradeScale(maximum="5"))
        assert scaled.grade and scaled.grade.value == "4.25"


def weighted(passed: str, failed: str) -> str:
    return """
schema_version: "1.0"
kind: rubric
metadata: {id: weighted, name: Weighted}
criteria:
  - id: custom
    name: Fraction
    model: proportional
    points: 10
    checks:
      - condition: "${metrics.first_on_gpio.rose}"
        weight: PASS
      - condition: "${metrics.first_on_gpio.fell}"
        weight: FAIL
""".replace("PASS", passed).replace("FAIL", failed)


@pytest.mark.parametrize(
    ("passed", "failed", "maximum", "expected"),
    [
        ("33", "7", "5", "4.13"),
        ("1", "2", "100", "33.33"),
        ("2", "1", "100", "66.67"),
        ("0.001", "0.002", "12.375", "4.13"),
        ("0.824999999999999999999", "0.175000000000000000001", "5", "4.12"),
    ],
)
def test_round_only_once(
    reference: Analysis, passed: str, failed: str, maximum: str, expected: str
) -> None:
    result = evaluate(reference, weighted(passed, failed), scale=GradeScale(maximum=maximum))
    assert result.grade and result.grade.value == expected
    assert result.criteria[0].checks[0].weight == Decimal(passed)
    assert result.maximum == 10 and result.gate is None


def test_requires_and_applies_if(reference: Analysis) -> None:
    predicate = '"${metrics.first_on_gpio.fell}"'
    source = SOURCE.replace("    points: 10", "    points: 10\n    applies_if: " + predicate)
    source = source.replace("    points: 30", "    points: 30\n    requires: " + predicate)
    result = evaluate(reference, source, scale=SCALE)
    assert result.maximum == 90 and result.earned == 60
    assert result.grade and result.grade.value == "66.67"
    assert result.criteria[0].reason == "not_applicable"
    assert not result.criteria[0].applicable and result.criteria[0].maximum == 0
    assert result.criteria[1].reason == "requires_failed"
    assert result.criteria[1].applicable and result.criteria[1].maximum == 30


def test_timeout_does_not_satisfy_inequality() -> None:
    data = run_lab(Simulation(silent_commands=frozenset({1})))
    result = evaluate(data, SOURCE.replace("operator: eq", "operator: ne", 1), scale=SCALE)
    assert result.earned == 95 and result.criteria[0].checks[1].reason == "timeout"


@pytest.mark.parametrize(
    "source",
    [
        weighted("0", "1"),
        weighted("-1", "1"),
        weighted("1", "1").replace(
            "    points: 10", '    points: 10\n    applies_if: "${metrics.first_on_gpio.fell}"'
        ),
        SOURCE.replace("first_on_gpio.rose", "first_on_gpio.absent"),
        SOURCE.replace("first_on_gpio.rose", "first_on_reply"),
        SOURCE.replace("metrics.first_on_gpio.rose", "test.first_on_gpio.rose"),
    ],
)
def test_bad_configuration_has_no_grade(reference: Analysis, source: str) -> None:
    result = evaluate(reference, source, scale=SCALE)
    assert result.status == "CONFIGURATION_ERROR" and result.error
    assert result.earned is None and result.grade is None


def test_lost_required_data_never_becomes_zero(reference: Analysis) -> None:
    # Even a true first disjunct in gate.any cannot mask a missing later operand.
    missing = reference.model_copy(
        update={"metrics": tuple(m for m in reference.metrics if m.id != "first_off_gpio")}
    )
    broken = run_lab(Simulation(lost_edges=frozenset({1})))
    for item in (missing, broken):
        result = evaluate(item, SOURCE, scale=SCALE)
        assert result.status == "TECHNICAL_ERROR" and result.error
        assert result.grade is None and result.earned is None
    uncertain = evaluate(reference.model_copy(update={"status": "uncertain"}), SOURCE, scale=SCALE)
    assert uncertain.status == "INCONCLUSIVE" and uncertain.grade is None


def test_recalculation_has_distinct_inputs(reference: Analysis) -> None:
    original = evaluate(reference, SOURCE, scale=SCALE)
    same = evaluate(reference, SOURCE, scale=SCALE)
    revised = evaluate(reference, weighted("1", "1"), scale=SCALE)
    different_scale = evaluate(reference, SOURCE, scale=GradeScale(maximum="5"))
    assert original == same
    assert original.inputs.run_sha256 and original.inputs.run_sha256 == revised.inputs.run_sha256
    assert original.inputs.rubric_sha256 != revised.inputs.rubric_sha256
    assert len({r.calculation_sha256 for r in (original, revised, different_scale)}) == 3
    assert original.grade and original.grade.value == "100.00"
    assert revised.grade and revised.grade.value == "50.00"


def test_pinned_versions_are_checked(reference: Analysis) -> None:
    raw = json.loads((EXAMPLES / "contracts/uart-run.json").read_bytes())["check_version"]
    raw["rubric"]["sha256"] = hashlib.sha256(SOURCE.encode()).hexdigest()
    raw["scenario"]["sha256"] = reference.scenario_sha256
    check = CheckVersion.model_validate(raw)
    result = evaluate(reference, SOURCE, scale=SCALE, check=check)
    assert result.inputs.check == check and result.grade
    raw["analysis"][0]["version"] = "9.9.9"
    for bad in (
        evaluate(reference, SOURCE + "\n# modified", scale=SCALE, check=check),
        evaluate(reference, SOURCE, scale=SCALE, check=CheckVersion.model_validate(raw)),
        evaluate(reference, SOURCE, scale=SCALE, engine_version="9.9.9"),
    ):
        assert bad.status == "CONFIGURATION_ERROR" and bad.grade is None


def test_cli(reference: Analysis, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = tmp_path / "analysis.json"
    path.write_text(reference.model_dump_json(), encoding="utf8")
    args = [str(RUBRIC), str(path), "--maximum", "5"]
    assert main(args) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["grade"] == {"value": "5.00", "scale": {"maximum": "5"}}
    assert main([*args, "--engine-version", "unsupported"]) == 1
    assert json.loads(capsys.readouterr().out)["grade"] is None
    assert main([*args, "--maximum", "0"]) == 2
    assert capsys.readouterr().err
