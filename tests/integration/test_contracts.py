"""Cross-check the public files and the service using the same fixture as Vitest."""

import json
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from struct import pack
from typing import Any

import pytest
from jsonschema import Draft202012Validator
from jsonschema import validate as validate_schema
from openapi_spec_validator import validate
from pydantic import BaseModel, ValidationError

from crat_contracts import api, ipc, jobs, moodle, staff
from crat_contracts.api import StaffAttempt, VersionPage
from crat_contracts.attempts import Attempt, CheckVersion
from crat_contracts.bundle import JournalIndex
from crat_contracts.hardware import HardwareProfile, HardwareRequirements, Platform
from crat_contracts.measurements import Measurement, ResultManifest
from crat_contracts.rest import SUPPORTED, ApiVersions, ErrorResponse, PageQuery
from crat_contracts.runs import Run
from crat_contracts.scenario import Scenario
from crat_runner.resources import RunFiles
from crat_scenario.check_hardware import read_document
from crat_scenario.hardware import get_platform
from crat_scenario.parser import load_scenario
from crat_server.jobs import primary_request
from crat_server.main import app

ROOT = Path(__file__).resolve().parents[2]
SCHEMAS = ROOT / "packages/contracts/schemas/v1"


def read_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def parse[T: BaseModel](model: type[T], payload: dict[str, Any]) -> T:
    schema = read_json(SCHEMAS / f"{model.__name__}.schema.json")
    validate_schema(payload, schema, format_checker=Draft202012Validator.FORMAT_CHECKER)
    result = model.model_validate_json(json.dumps(payload))
    validate_schema(
        result.model_dump(mode="json"), schema, format_checker=Draft202012Validator.FORMAT_CHECKER
    )
    assert model.model_validate_json(result.model_dump_json()) == result
    return result


def test_common_uart_run() -> None:
    data = read_json(ROOT / "examples/contracts/uart-run.json")
    check = parse(CheckVersion, data["check_version"])
    attempt = parse(Attempt, data["attempt"])
    run = parse(Run, data["run"])
    manifest = parse(ResultManifest, data["manifest"])
    assert manifest.run_id == run.id
    assert attempt.submission.student_id == "0019"
    assert attempt.submission.scale.maximum == "5.00"
    assert run.origin.type == "STUDENT"
    assert run.origin.attempt_id == attempt.id
    assert attempt.submission.check_version_id == check.id
    StaffAttempt(schema_version="1.0", check=check, attempt=attempt, runs=(run,), grades=())
    for record, raw in zip(manifest.measurements, data["manifest"]["measurements"], strict=True):
        assert parse(Measurement, raw) == record


def test_local_ipc_documents() -> None:
    data = read_json(ROOT / "examples/contracts/ipc.json")
    runner = read_json(ROOT / "examples/contracts/runner.json")
    assignment = api.Assignment.model_validate(runner["assignment"])
    files = RunFiles(
        (ROOT / "examples/scenarios/uart_gpio_control.yaml").read_bytes(),
        (ROOT / "examples/profiles/bluepill_basic.yaml").read_bytes(),
        bytes.fromhex(runner["firmware_hex"]),
    )
    # The original wire example remains readable but its seven bytes have no vector table.
    wire = parse(ipc.WorkerCommand, data["prepare"]).command
    assert isinstance(wire, ipc.Prepare)
    assert wire.firmware_bytes == assignment.firmware.size_bytes == len(files.firmware)
    assert wire.firmware_sha256 == assignment.firmware.sha256 == sha256(files.firmware).hexdigest()
    with pytest.raises(ValueError, match="векторов"):
        files.prepare(assignment, 1024 * 1024)
    image = pack("<II", 0x20005000, 0x08000009) + bytes(2)
    artifact = assignment.firmware.model_copy(
        update={"size_bytes": len(image), "sha256": sha256(image).hexdigest()}
    )
    valid = assignment.model_copy(update={"firmware": artifact})
    assert replace(files, firmware=image).prepare(valid, 1024 * 1024) == wire.model_copy(
        update={"firmware_bytes": len(image), "firmware_sha256": artifact.sha256}
    )
    for name in ("prepare", "flash", "cancel"):
        cmd = parse(ipc.WorkerCommand, data[name])
        encoded = ipc.encode(cmd)
        assert ipc.decode(ipc.WorkerCommand, encoded) == cmd
        assert cmd.run_id == assignment.run.id
        assert str(assignment.lease.lease_id).encode() not in encoded
        for bad in (encoded[:-1], encoded + encoded, b"x" * ipc.FRAME_LIMIT + b"\n"):
            with pytest.raises(ValueError):
                ipc.decode(ipc.WorkerCommand, bad)
    for key in ("lease_id", "token", "path", "argv", "env"):
        with pytest.raises(ValidationError):
            ipc.WorkerCommand.model_validate(
                data["prepare"] | {"command": data["prepare"]["command"] | {key: "forbidden"}}
            )
    for name in ("prepared", "cancelled"):
        event = parse(ipc.WorkerEvent, data[name])
        assert ipc.decode(ipc.WorkerEvent, ipc.encode(event)) == event
    assert {"WorkerCommand", "WorkerEvent"}.isdisjoint(
        read_json(SCHEMAS / "openapi.json")["components"]["schemas"]
    )


def test_internal_job_contracts() -> None:
    schemas = read_json(SCHEMAS / "openapi.json")["components"]["schemas"]
    assert {"JobRequest", "JobSnapshot"}.isdisjoint(schemas)
    data = read_json(ROOT / "examples/contracts/jobs.json")
    claimed = parse(jobs.JobSnapshot, data["claimed"])
    snapshot = api.RunSnapshot.model_validate(
        read_json(ROOT / "examples/contracts/runner.json")["snapshot"]
    )
    attempt = Attempt.model_validate(
        read_json(ROOT / "examples/contracts/uart-run.json")["attempt"]
    )
    assert claimed.request == parse(jobs.JobRequest, data["claimed"]["request"])
    assert claimed.request == primary_request(snapshot, attempt)
    for edit in (
        {"token": None},
        {"job_key": "other"},
        {"status": "FAILED"},
        {"tries": 0},
        {"tries": 4},
    ):
        with pytest.raises(ValidationError):
            jobs.JobSnapshot.model_validate(data["claimed"] | edit)
    with pytest.raises(ValueError):
        primary_request(snapshot, attempt.model_copy(update={"id": attempt.lms_instance_id}))
    delivery = parse(jobs.JobRequest, data["delivery"])
    assert delivery.payload.key == f"deliver_grade:{attempt.id}:1"
    assert (
        parse(jobs.JobRequest, data["maintenance"]).payload.key
        == "cleanup:2026-12-02T10:00:00+00:00"
    )
    for edit in ({"revision": 0}, {"kind": "other"}, {"password": "secret"}):
        with pytest.raises(ValidationError):
            jobs.JobRequest.model_validate(
                {"schema_version": "1.0", "payload": data["delivery"]["payload"] | edit}
            )


def test_staff_demo_documents() -> None:
    data = read_json(ROOT / "examples/contracts/staff.json")
    assert parse(staff.StaffSession, data["session"]).user
    labs = [parse(staff.Laboratory, item) for item in data["labs"]]
    assert ["read_attempts" in lab.permissions for lab in labs] == [True, False, False]
    draft = parse(staff.ContentDraft, data["draft"])
    assert draft.source_yaml == (ROOT / "examples/scenarios/uart_gpio_control.yaml").read_text(
        encoding="utf-8"
    )
    validation = parse(staff.ValidationResult, data["validation"])
    assert validation.revision == draft.revision
    bench = parse(staff.Bench, data["bench"])
    assert bench.id in validation.compatible_benches
    assignment = staff.AssignmentCard.model_validate(data["assignment"])
    rows = {row.id: row for row in parse(staff.AttemptPage, data["attempts"]).items}
    assert all(row.assignment_id == assignment.id for row in rows.values())
    report = parse(staff.StaffReport, data["report"])
    assert rows[report.attempt_id].grade == report.grade
    assert any(not c.visible for c in report.criteria)
    for r in parse(staff.RecalculationPreview, data["preview"]).rows:
        grade = rows[r.attempt_id].grade
        assert (grade.revision if grade else 0) == r.expected_revision


def test_staff_invalid_projections_and_launch() -> None:
    data = read_json(ROOT / "examples/contracts/staff.json")
    with pytest.raises(ValidationError):
        staff.AttemptRow.model_validate(data["attempts"]["items"][0] | {"grade": None})
    with pytest.raises(ValidationError):
        staff.ReportPolicy(
            schema_version="1.0",
            expected_revision=1,
            mode="minimal",
            visible_criteria=("private",),
            visible_details=(),
        )
    with pytest.raises(ValidationError):
        staff.PreviewRow.model_validate(
            data["preview"]["rows"][0] | {"excluded": "manual_override"}
        )
    bench = data["bench"]["id"]
    command = {
        "schema_version": "1.0",
        "bench_id": bench,
        "firmware": {"object_id": bench, "sha256": "a" * 64, "size_bytes": 1},
    }
    draft = {"draft_item_id": data["draft"]["item_id"], "draft_revision": 1}
    staff.TestLaunch.model_validate(command | draft)
    staff.TestLaunch.model_validate(command | {"scenario_version_id": bench})
    for extra in ({}, {"draft_item_id": bench}, draft | {"scenario_version_id": bench}):
        with pytest.raises(ValidationError):
            staff.TestLaunch.model_validate(command | extra)


def test_staff_routes() -> None:
    paths = read_json(SCHEMAS / "openapi.json")["paths"]
    ops = {
        op["operationId"]: op
        for path, methods in paths.items()
        if "/staff/" in path
        for op in methods.values()
    }
    assert len(ops) == 62
    for operation, resource in (
        ("getAttemptEvidence", "AttemptEvidence"),
        ("getBenchHealth", "BenchHealth"),
        ("getRunBudget", "RunBudget"),
        ("getBenchProfile", "BenchProfile"),
        ("listQueue", "QueuePage"),
        ("listNotifications", "NotificationPage"),
        ("listMonitors", "BenchMonitorPage"),
        ("getAttemptRetention", "RetentionView"),
        ("getTestRetention", "RetentionView"),
    ):
        assert ops[operation]["security"] == [{"staff": []}]
        response = ops[operation]["responses"]["200"]["content"]["application/json"]["schema"]
        assert response["$ref"].endswith("/" + resource)
    assert ops["requestExtraRun"]["security"] == [{"staff": [], "csrf": []}]
    assert ops["requestExtraRun"]["x-idempotency"] == "staff-key"
    for name, status, resource in (
        ("createMonitor", "200", "BenchMonitor"),
        ("issueMonitorRegistrationToken", "200", "RegistrationToken"),
        ("markNotificationRead", "200", "StaffNotification"),
        ("scheduleMaintenance", "202", "Operation"),
        ("setAttemptRetention", "200", "RetentionView"),
        ("setTestRetention", "200", "RetentionView"),
    ):
        op = ops[name]
        assert op["security"] == [{"staff": [], "csrf": []}]
        expected = "single-use" if name == "issueMonitorRegistrationToken" else "staff-key"
        assert op["x-idempotency"] == expected
        response = op["responses"][status]["content"]["application/json"]["schema"]
        assert response["$ref"].endswith("/" + resource)
    for origin, name in (("attempts", "Attempt"), ("test-runs", "Test")):
        routes = paths[f"/api/v1/staff/{origin}/{{id}}/retention"]
        assert routes["get"]["operationId"] == f"get{name}Retention"
        update = routes["put"]
        assert update["operationId"] == f"set{name}Retention"
        assert update["x-staff-errors"]["revision_conflict"] == 409
        schema = update["requestBody"]["content"]["application/json"]["schema"]
        assert schema["$ref"].endswith("/RetentionChange")
    for origin, index_name, page_name in (
        ("attempts", "getAttemptMeasurements", "getMeasurementFragment"),
        ("test-runs", "getTestMeasurements", "getTestMeasurementFragment"),
    ):
        route = f"/api/v1/staff/{origin}/{{id}}/measurements"
        index = paths[route]["get"]
        page = paths[route + "/{fragment}"]["get"]
        assert index["operationId"] == index_name and page["operationId"] == page_name
        assert index["security"] == page["security"] == [{"staff": []}]
        assert {p["name"] for p in page["parameters"] if p["in"] == "query"} == {
            "from_ns",
            "to_ns",
            "cursor",
        }
    trial = paths["/api/v1/staff/test-runs/{id}/score"]["get"]
    assert trial["operationId"] == "getTestScore"
    assert trial["security"] == [{"staff": []}]
    assert trial["responses"]["200"]["content"]["application/json"]["schema"]["$ref"].endswith(
        "/TestScore"
    )
    conflict = paths["/api/v1/staff/attempts/{id}/grade-conflict"]["get"]
    resolution = paths["/api/v1/staff/attempts/{id}/grade-resolutions"]["post"]
    assert conflict["operationId"] == "getGradeConflict" and conflict["security"] == [{"staff": []}]
    assert resolution["operationId"] == "resolveGradeConflict"
    assert resolution["security"] == [{"staff": [], "csrf": []}]
    assert resolution["x-idempotency"] == "staff-key"
    assert resolution["x-staff-errors"]["revision_conflict"] == 409
    policies = paths["/api/v1/staff/assignments/{id}/report-policy"]
    assert policies["get"]["operationId"] == "getReportPolicy"
    assert policies["get"]["security"] == [{"staff": []}]
    assert policies["put"]["operationId"] == "setReportPolicy"
    assert policies["put"]["security"] == [{"staff": [], "csrf": []}]
    assert policies["put"]["x-staff-errors"]["revision_conflict"] == 409
    publish = paths["/api/v1/staff/versions/{id}/moodle"]["post"]
    assert publish["operationId"] == "publishMoodleCheck"
    assert publish["security"] == [{"staff": [], "csrf": []}]
    assert publish["x-idempotency"] == "staff-key"
    assert "requestBody" not in publish
    published = publish["responses"]["200"]["content"]["application/json"]["schema"]
    assert published["$ref"].endswith("/PublishedContent")
    assert ops["issueTeacherCode"]["x-idempotency"] == "single-use"
    assert "application/octet-stream" in ops["downloadFirmware"]["responses"]["200"]["content"]
    assert ops["getSession"]["security"] == [{}, {"staff": []}]
    for name in ("getSession", "loginStaff", "logoutStaff"):
        assert "Set-Cookie" in ops[name]["responses"]["200"]["headers"]
    for name in ("saveDraft", "publishDraft", "confirmRecalculation"):
        assert ops[name]["x-staff-errors"]["revision_conflict"] == 409
    form = ops["launchTest"]["requestBody"]["content"]["multipart/form-data"]
    assert form["schema"]["properties"]["metadata"]["$ref"].endswith("/TestLaunch")
    assert set(form["schema"]["required"]) == {"firmware", "metadata"}


def test_shared_moodle_documents() -> None:
    data = read_json(ROOT / "examples/contracts/moodle.json")
    for i, item in enumerate(data["submissions"]):
        binding = parse(moodle.AssignmentBinding, data["bindings"][i])
        meta = parse(moodle.MoodleSubmission, item["metadata"])
        view = parse(moodle.LmsAttempt, data["attempts"][i])
        assert meta.binding_id == binding.id
        assert meta.check_version_id == binding.check_version_id == view.check_version_id
        assert view.address == moodle.AttemptAddress.from_submission(meta)
    ack = parse(moodle.GradeAcknowledgement, data["ack"])
    assert ack.grade == parse(moodle.LmsAttempt, data["corrected"]).grade
    assert parse(moodle.GradeConflict, data["conflict"]).address == ack.address
    assert parse(moodle.StudentReport, data["report"]).revision == ack.grade.revision
    assert parse(moodle.DeliveryState, data["delivery"]).acknowledged_revision == ack.grade.revision


def test_lms_scopes_and_multipart() -> None:
    paths = read_json(SCHEMAS / "openapi.json")["paths"]
    ops = {
        op["operationId"]: op
        for path, methods in paths.items()
        if "/lms/" in path
        for op in methods.values()
    }
    assert len(ops) == 12
    assert ops["approveResolution"]["x-idempotency"] == "single-use"
    assert ops["updateGradeConflict"]["x-idempotency"] == "attempt-revision-observation"
    for name in ("approveResolution", "updateGradeConflict"):
        assert ops[name]["security"] == [{"lms": []}]
        assert ops[name]["x-lms-errors"]["revision_conflict"] == 409
    assert ops["approveGrade"]["x-idempotency"] == "single-use"
    assert ops["revokeCourseAccess"]["security"] == [{"lms": []}]
    for name in ("getLmsAttempt", "getStudentReport"):
        query = {p["name"] for p in ops[name]["parameters"] if p["in"] == "query" and p["required"]}
        assert query == {"course_id", "assignment_id", "student_id"}
    form = ops["submitAttempt"]["requestBody"]["content"]["multipart/form-data"]
    assert set(form["schema"]["required"]) == {"metadata", "firmware"}
    assert form["schema"]["properties"]["metadata"]["$ref"].endswith("/MoodleSubmission")
    assert ops["acknowledgeGrade"]["x-lms-errors"]["revision_conflict"] == 409


def test_shared_bundle_documents() -> None:
    index = parse(JournalIndex, read_json(ROOT / "examples/contracts/journal-index.json"))
    manifest = parse(ResultManifest, read_json(ROOT / "examples/contracts/bundle-manifest.json"))
    assert index.run_id == manifest.run_id and index.steps[-1].reading
    assert manifest.measurements[index.steps[-1].reading.index].root.quality.lost_events == 3


def test_shared_runner_documents() -> None:
    data = read_json(ROOT / "examples/contracts/runner.json")
    assignment = parse(api.Assignment, data["assignment"])
    assert parse(api.Heartbeat, data["heartbeat"]).profile == assignment.profile
    assert parse(api.RunFailure, data["failure"]).lease_id == assignment.lease.lease_id
    plan = parse(api.UploadPlan, data["plan"])
    snapshot = parse(api.RunSnapshot, data["snapshot"])
    assert snapshot.receipt and snapshot.receipt.manifest_sha256 == plan.manifest_sha256
    assert snapshot.run.id == plan.run_id == assignment.run.id


def test_runner_headers_and_binary_operations() -> None:
    document = read_json(SCHEMAS / "openapi.json")
    operations = {
        op["operationId"]: op
        for path, methods in document["paths"].items()
        if "/runner/" in path
        for op in methods.values()
    }
    physical = {k for k in operations if k.startswith("physical")}
    assert len(operations) == 28 and len(physical) == 13
    assert operations["physicalRegisterRunner"]["security"] == []
    assert operations["physicalStartFlashing"]["x-idempotency"] == "single-use"
    assert operations["registerMonitor"]["security"] == []
    heartbeat = operations["reportMonitorHeartbeat"]
    assert heartbeat["security"] == [{"runner": []}]
    model = heartbeat["requestBody"]["content"]["application/json"]["schema"]
    assert model["$ref"].endswith("/MonitorHeartbeat")
    for name, op in operations.items():
        headers = {p["name"] for p in op["parameters"] if p["in"] == "header" and p["required"]}
        registration = name in {"registerRunner", "registerMonitor", "physicalRegisterRunner"}
        assert (api.PROTOCOL_HEADER in headers) == (not registration)
        if not registration:
            protocol = next(p for p in op["parameters"] if p["name"] == api.PROTOCOL_HEADER)
            versions = ["1.1"] if name in physical else ["1.0", "1.1"]
            assert sorted(protocol["schema"]["enum"]) == versions
        base_name = name[8].lower() + name[9:] if name in physical else name
        assert (api.LEASE_HEADER in headers) == (
            base_name in {"downloadRunFile", "putManifest", "putBlock"}
        )
        assert (api.DIGEST_HEADER in headers) == (base_name in {"putManifest", "putBlock"})
        assert op["x-runner-errors"]["incompatible_version"] == 409
    for name in ("downloadProfile", "downloadRunFile"):
        response = operations[name]["responses"]["200"]
        assert "application/octet-stream" in response["content"]
        assert {api.DIGEST_HEADER, "Content-Length", "Cache-Control"} <= response["headers"].keys()
    assert "application/octet-stream" in operations["putBlock"]["requestBody"]["content"]
    for name in ("claimRun", "reportProgress", "putBlock"):
        assert "content" not in operations[name]["responses"]["204"]
    assert operations["completeRun"]["x-runner-errors"]["lease_expired"] == 409


def test_shared_rest_documents() -> None:
    data = read_json(ROOT / "examples/contracts/rest.json")
    assert parse(ApiVersions, data["versions"]) == SUPPORTED
    assert parse(ErrorResponse, data["error"]).issues[0].path == ("limit",)
    query = parse(PageQuery, data["query"])
    page = parse(VersionPage, data["page"])
    assert len(page.items) == query.limit and page.next_cursor is None


def test_planned_operations_specify_retry_and_authentication() -> None:
    document = read_json(SCHEMAS / "openapi.json")
    for url, methods in document["paths"].items():
        for method, op in methods.items():
            if op.get("x-implementation-status") != "planned":
                continue
            group = url.split("/")[3]
            assert op["x-idempotency"]
            if op["operationId"] in {"registerRunner", "registerMonitor", "physicalRegisterRunner"}:
                assert op["security"] == [] and op["x-idempotency"] == "single-use"
            elif op["operationId"] == "getSession":
                assert op["security"] == [{}, {"staff": []}]
            elif group == "staff" and method != "get":
                assert op["security"] == [{"staff": [], "csrf": []}]
                headers = {
                    p["name"] for p in op["parameters"] if p["in"] == "header" and p["required"]
                }
                assert headers == {"X-CSRF-Token", "Idempotency-Key"}
            else:
                assert op["security"] == [{group: []}]
            assert op["responses"]["409"]["$ref"] == "#/components/responses/Error409"
            assert "X-Request-ID" in op["responses"]["default"]["headers"]


def test_bluepill_lab_matches_scenario_and_result_manifest() -> None:
    examples = ROOT / "examples"
    profile = read_document(examples / "profiles/bluepill_basic.yaml", HardwareProfile)
    request = read_document(examples / "requirements/uart_gpio_control.yaml", HardwareRequirements)
    platform = get_platform(profile.target.platform)
    parse(Platform, platform.model_dump(mode="json"))
    parse(HardwareProfile, profile.model_dump(mode="json"))
    parse(HardwareRequirements, request.model_dump(mode="json"))

    lab = load_scenario(examples / "scenarios/uart_gpio_control.yaml")
    assert parse(Scenario, lab.model.model_dump(mode="json")) == lab.model
    assert lab.requirements == request
    bindings = lab.check_profile(profile)
    manifest = ResultManifest.model_validate(
        read_json(examples / "contracts/uart-run.json")["manifest"]
    )
    assert profile.version == manifest.hardware.profile.version
    assert {(b.instrument, b.channel) for b in bindings} == {
        (device.instrument, channel)
        for device in manifest.hardware.instruments
        for channel in device.channels
    }
    for device in manifest.hardware.instruments:
        assert profile.instruments[device.instrument].driver == device.driver


def test_openapi_matches_live_routes_and_marks_future_operations() -> None:
    document = read_json(SCHEMAS / "openapi.json")
    validate(document)
    live = app.openapi()
    assert document["openapi"] == live["openapi"]
    for url, methods in live["paths"].items():
        assert document["paths"][url] == methods
    for name, schema in live["components"]["schemas"].items():
        assert document["components"]["schemas"][name] == schema
    for url, methods in document["paths"].items():
        if url not in live["paths"]:
            assert all(op["x-implementation-status"] == "planned" for op in methods.values())
    assert "204" in document["paths"]["/api/v1/runner/claims"]["post"]["responses"]
    assert "firmware" not in document["components"]["schemas"]["LmsAttempt"]["properties"]
