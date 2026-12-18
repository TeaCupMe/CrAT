import json
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from crat_contracts.api import Assignment, LmsAttempt, ManualGrade
from crat_contracts.attempts import Attempt, CheckVersion
from crat_contracts.measurements import Measurement, ResultManifest
from crat_contracts.runs import Run

ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture
def example() -> dict[str, Any]:
    return json.loads((ROOT / "examples/contracts/uart-run.json").read_text(encoding="utf-8"))


@pytest.mark.parametrize(
    "change",
    [
        {"schema_version": "2.0"},
        {"unexpected": 1},
        {"status": "DONE"},
        {"grade": {"value": "0", "scale": {"maximum": "5"}, "revision": 1}},
    ],
)
def test_invalid_attempt(example: dict[str, Any], change: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        Attempt.model_validate(example["attempt"] | change)


@pytest.mark.parametrize(
    "change",
    [
        {"student_id": 19},
        {"submitted_at": "2026-12-01T10:00:00"},
        {"scale": {"maximum": "0"}},
        {"attempt_number": -1},
    ],
)
def test_invalid_submission(example: dict[str, Any], change: dict[str, Any]) -> None:
    example["attempt"]["submission"].update(change)
    with pytest.raises(ValidationError):
        Attempt.model_validate(example["attempt"])


def test_integrity_and_unique_algorithm(example: dict[str, Any]) -> None:
    check = example["check_version"]
    with pytest.raises(ValidationError):
        CheckVersion.model_validate(check | {"sha256": "not-a-digest"})
    with pytest.raises(ValidationError):
        CheckVersion.model_validate(check | {"analysis": check["analysis"] * 2})


def test_lms_does_not_accept_internal_fields(example: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        LmsAttempt.model_validate(example["attempt"])


def test_manual_grade_requires_reason_and_matching_scale() -> None:
    raw = {
        "schema_version": "1.0",
        "value": "4.25",
        "scale": {"maximum": "5"},
        "expected_revision": 2,
        "reason": "Corrected report",
    }
    assert ManualGrade.model_validate(raw).value == "4.25"
    for change in ({"value": "5.01"}, {"value": 4.25}, {"reason": " "}):
        with pytest.raises(ValidationError):
            ManualGrade.model_validate(raw | change)


@pytest.mark.parametrize(
    ("kind", "field"), [("TEST", "request_id"), ("DIAGNOSTIC", "procedure_id")]
)
def test_exclusive_run_origin(example: dict[str, Any], kind: str, field: str) -> None:
    run = example["run"]
    origin = {"type": kind, field: run["id"]}
    assert Run.model_validate(run | {"origin": origin}).origin.type == kind
    with pytest.raises(ValidationError):
        Run.model_validate(run | {"origin": origin | {"attempt_id": example["attempt"]["id"]}})


def test_wrong_lease() -> None:
    assignment = json.loads((ROOT / "examples/contracts/runner.json").read_bytes())["assignment"]
    Assignment.model_validate(assignment)
    assignment["lease"]["run_id"] = assignment["run"]["bench_id"]
    with pytest.raises(ValidationError, match="Lease belongs"):
        Assignment.model_validate(assignment)


def test_all_measurement_kinds(example: dict[str, Any]) -> None:
    trace, _, _, sample = example["manifest"]["measurements"]
    samples = trace | {"kind": "digital_samples", "sample_rate_hz": 1000000, "sample_count": 100}
    del samples["initial_levels"]
    event = sample | {"kind": "event", "name": "rising"}
    del event["value"]
    binary = event | {
        "kind": "binary",
        "object_id": trace["object_id"],
        "media_type": "application/octet-stream",
    }
    del binary["name"]
    for raw in [*example["manifest"]["measurements"], samples, event, binary]:
        assert Measurement.model_validate(raw).root.kind == raw["kind"]


@pytest.mark.parametrize(
    "change",
    [
        {"kind": "other"},
        {"initial_levels": []},
        {"channels": ["PA5", "PA5"], "initial_levels": [True, True]},
        {"iteration": 0},
        {"iteration": True},
        {"end_ns": 0},
        {"end_ns": 2**53},
        {"quality": {"complete": True, "lost_events": 1}},
        {"quality": {"complete": True, "buffer_overflow": True}},
    ],
)
def test_invalid_trace(example: dict[str, Any], change: dict[str, Any]) -> None:
    trace = example["manifest"]["measurements"][0]
    with pytest.raises(ValidationError):
        Measurement.model_validate(trace | change)


def test_manifest_references(example: dict[str, Any]) -> None:
    manifest = example["manifest"]
    changes: tuple[dict[str, Any], ...] = (
        {"objects": []},
        {"objects": manifest["objects"] * 2},
        {"measurements": manifest["measurements"] * 2},
        {"run_id": example["attempt"]["id"]},
    )
    for change in changes:
        with pytest.raises(ValidationError):
            ResultManifest.model_validate(manifest | change)
    manifest["measurements"][0]["source"]["instrument"] = "missing"
    with pytest.raises(ValidationError, match="Unknown instrument"):
        ResultManifest.model_validate(manifest)
