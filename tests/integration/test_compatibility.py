"""Versioned examples cross the boundary in both directions, including broken peers."""

import json
from pathlib import Path
from typing import Any

import pytest
from jsonschema import Draft202012Validator, validate
from jsonschema import ValidationError as SchemaError
from pydantic import BaseModel, ValidationError
from tools.compatibility import BASELINE, differences, signatures
from tools.export_contracts import export

from crat_contracts import api, ipc, jobs, moodle, rest, staff
from crat_contracts.measurements import ResultManifest

ROOT = Path(__file__).resolve().parents[2]
SCHEMAS = ROOT / "packages/contracts/schemas/v1"
OPENAPI = json.loads((SCHEMAS / "openapi.json").read_bytes())
OPERATIONS = {
    operation["operationId"]: operation
    for group in OPENAPI["paths"].values()
    for operation in group.values()
}


def example(name: str) -> dict[str, Any]:
    return json.loads((ROOT / f"examples/contracts/{name}.json").read_bytes())


def schema_for(model: type[BaseModel], operation: str, side: str) -> dict[str, Any]:
    if not operation:
        return json.loads((SCHEMAS / f"{model.__name__}.schema.json").read_bytes())
    op = OPERATIONS[operation]
    message = op["requestBody"] if side == "request" else op["responses"][side]
    schema = message["content"]["application/json"]["schema"]
    assert schema == {"$ref": f"#/components/schemas/{model.__name__}"}
    return {"components": OPENAPI["components"], **schema}


runner = example("runner")
rest_data = example("rest")
lms = example("moodle")
draft = example("staff")["draft"]
save = {
    "schema_version": "1.0",
    "expected_revision": draft["revision"],
    "source_yaml": draft["source_yaml"],
}
queue = example("jobs")
worker = example("ipc")


@pytest.mark.parametrize(
    "operation,side,model,payload,field",
    [
        pytest.param("", "", rest.PageQuery, rest_data["query"], "limit", id="K1-query"),
        pytest.param("", "", rest.ErrorResponse, rest_data["error"], "code", id="K1-error"),
        pytest.param(
            "getApiVersions",
            "200",
            rest.ApiVersions,
            rest_data["versions"],
            "api_major",
            id="K1-versions",
        ),
        pytest.param(
            "claimRun", "request", api.Claim, runner["claim"], "request_id", id="K2-claim"
        ),
        pytest.param("claimRun", "200", api.Assignment, runner["assignment"], "lease", id="K2-job"),
        pytest.param(
            "putManifest",
            "request",
            ResultManifest,
            example("runner-manifest"),
            "objects",
            id="K3-manifest",
        ),
        pytest.param("putManifest", "200", api.UploadPlan, runner["plan"], "missing", id="K3-plan"),
        pytest.param(
            "getLmsAttempt", "200", moodle.LmsAttempt, lms["corrected"], "address", id="K4-grade"
        ),
        pytest.param(
            "acknowledgeGrade",
            "request",
            moodle.GradeAcknowledgement,
            lms["ack"],
            "grade",
            id="K4-ack",
        ),
        pytest.param(
            "saveDraft", "request", staff.SaveDraft, save, "expected_revision", id="K5-save"
        ),
        pytest.param("saveDraft", "200", staff.ContentDraft, draft, "revision", id="K5-draft"),
        pytest.param(
            "", "", jobs.JobRequest, queue["claimed"]["request"], "payload", id="K6-input"
        ),
        pytest.param("", "", jobs.JobSnapshot, queue["claimed"], "token", id="K6-claim"),
        pytest.param("", "", ipc.WorkerCommand, worker["prepare"], "command", id="K7-command"),
        pytest.param("", "", ipc.WorkerEvent, worker["prepared"], "sequence", id="K7-event"),
    ],
)
def test_wire_examples(
    operation: str, side: str, model: type[BaseModel], payload: dict[str, Any], field: str
) -> None:
    schema = schema_for(model, operation, side)
    checker = Draft202012Validator.FORMAT_CHECKER
    validate(payload, schema, format_checker=checker)
    message = model.model_validate_json(json.dumps(payload))
    validate(json.loads(message.model_dump_json()), schema, format_checker=checker)

    renamed = dict(payload)
    renamed[f"{field}_v2"] = renamed.pop(field)
    broken = [renamed]
    if "schema_version" in payload:
        broken.append({**payload, "schema_version": "2.0"})
    for incompatible in broken:
        with pytest.raises(SchemaError):
            validate(incompatible, schema, format_checker=checker)
        with pytest.raises(ValidationError):
            model.model_validate_json(json.dumps(incompatible))


def test_reviewed_v1_survives_regeneration() -> None:
    previous = json.loads(BASELINE.read_bytes())
    documents = export()
    original = signatures(documents)
    assert previous
    assert not differences(previous, original)

    paths = documents["openapi.json"]["paths"]
    ops = {op["operationId"]: op for methods in paths.values() for op in methods.values()}
    ops["claimRun"].pop("x-implementation-status", None)
    ops["getSession"]["description"] = "Documentation only"
    ops["saveDraft"]["parameters"].reverse()
    paths["/api/v1/system/new"] = {"get": {"operationId": "newOperation"}}
    assert not differences(original, signatures(documents))

    # Both generator and consumer may have been updated in the same change.
    components = documents["openapi.json"]["components"]
    components["securitySchemes"]["staff"]["name"] = "new_cookie"
    ops["claimRun"]["x-idempotency"] = "none"
    documents["JournalIndex.schema.json"]["properties"].pop("transmissions")
    ops["acknowledgeGrade"]["responses"].pop("200")
    components["schemas"]["SaveDraft"]["required"].remove("expected_revision")
    del documents["JobSnapshot.schema.json"]
    documents["WorkerEvent.schema.json"]["properties"]["sequence"]["type"] = "string"
    assert set(differences(original, signatures(documents))) == {
        "changed: components/securitySchemes/staff",
        "changed: operation/claimRun",
        "changed: runner-1.1/operation/claimRun",
        "changed: JournalIndex.schema.json",
        "changed: operation/acknowledgeGrade",
        "changed: components/schemas/SaveDraft",
        "removed: JobSnapshot.schema.json",
        "changed: WorkerEvent.schema.json",
    }


@pytest.mark.parametrize("versions", [["1.0"], ["1.1"], ["1.0", "1.1", "1.2"], []])
def test_runner_header_keeps_both_reviewed_protocols(versions: list[str]) -> None:
    documents = export()
    operation = documents["openapi.json"]["paths"]["/api/v1/runner/claims"]["post"]
    schema = next(
        item["schema"]
        for item in operation["parameters"]
        if item.get("name") == "X-Runner-Protocol"
    )
    assert sorted(schema["enum"]) == ["1.0", "1.1"]
    original = signatures(documents)
    assert sorted(schema["enum"]) == ["1.0", "1.1"]
    schema["enum"] = versions
    problems = differences(original, signatures(documents))
    assert "removed: runner-1.1/operation/claimRun" in problems
    assert ("changed: operation/claimRun" in problems) == (versions != ["1.0"])
