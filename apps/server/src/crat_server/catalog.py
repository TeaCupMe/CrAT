"""Export the contract catalog without starting a server or mounting future endpoints."""

import re
from copy import deepcopy
from dataclasses import dataclass, replace
from typing import Any, Literal

from pydantic import BaseModel
from pydantic.json_schema import models_json_schema

from crat_contracts import api, moodle, staff
from crat_contracts.attempts import Attempt, CheckVersion, GradeRevision
from crat_contracts.bundle import JournalIndex, JournalIndexV11
from crat_contracts.hardware import HardwareProfile, HardwareRequirements, Platform
from crat_contracts.ipc import WorkerCommand, WorkerEvent
from crat_contracts.jobs import JobRequest, JobSnapshot
from crat_contracts.measurements import Measurement, ResultManifest
from crat_contracts.rest import (
    API_PREFIX,
    CSRF_HEADER,
    IDEMPOTENCY_KEY,
    SESSION_COOKIE,
    SUPPORTED,
    ApiVersions,
    ErrorResponse,
    PageQuery,
)
from crat_contracts.runs import Run
from crat_contracts.scenario import Scenario
from crat_server.rest import ERRORS, REQUEST_HEADERS, error_spec

DOCUMENTS = (
    CheckVersion,
    Attempt,
    Run,
    Measurement,
    ResultManifest,
    Platform,
    HardwareProfile,
    HardwareRequirements,
    Scenario,
    ErrorResponse,
    ApiVersions,
    PageQuery,
    api.VersionPage,
    api.Assignment,
    api.Heartbeat,
    api.UploadPlan,
    api.RunSnapshot,
    api.RunFailure,
    JournalIndex,
    JournalIndexV11,
    moodle.AssignmentBinding,
    moodle.MoodleSubmission,
    moodle.LmsAttempt,
    moodle.GradeAcknowledgement,
    moodle.GradeConflict,
    moodle.DeliveryState,
    moodle.StudentReport,
    staff.StaffSession,
    staff.Laboratory,
    staff.ContentDraft,
    staff.ValidationResult,
    staff.Bench,
    staff.AttemptPage,
    staff.StaffReport,
    staff.RecalculationPreview,
)
# Database and local process messages have no public HTTP operations.
INTERNAL_DOCUMENTS = (JobRequest, JobSnapshot, WorkerCommand, WorkerEvent)
type Json = dict[str, Any]
type Model = type[BaseModel]


@dataclass(frozen=True)
class Endpoint:
    method: Literal["get", "post", "put"]
    path: str
    operation: str
    request: Model | Literal["binary"] | None
    response: Model | Literal["binary"] | None
    status: int = 200


# The running FastAPI app exposes only implemented routes. Keep the rest design-only.
_BASE_ENDPOINTS = (
    Endpoint("post", "lms/teacher-links", "linkTeacher", moodle.TeacherCode, moodle.TeacherLink),
    Endpoint(
        "post", "lms/check-catalog", "listLmsChecks", moodle.CourseAccess, moodle.CheckCatalog
    ),
    Endpoint(
        "post", "lms/bindings", "bindAssignment", moodle.BindingRequest, moodle.AssignmentBinding
    ),
    Endpoint(
        "post", "lms/grade-approvals", "approveGrade", moodle.GradeApproval, moodle.AccessReceipt
    ),
    Endpoint(
        "post",
        "lms/access-revocations",
        "revokeCourseAccess",
        moodle.AccessRevocation,
        moodle.AccessReceipt,
    ),
    Endpoint(
        "post",
        "lms/resolution-approvals",
        "approveResolution",
        moodle.ResolutionApproval,
        moodle.AccessReceipt,
    ),
    Endpoint(
        "post",
        "lms/attempts/{id}/conflict-observations",
        "updateGradeConflict",
        moodle.ConflictObservation,
        moodle.DeliveryState,
    ),
    Endpoint("post", "lms/attempts", "submitAttempt", moodle.MoodleSubmission, api.LmsAttempt),
    Endpoint("get", "lms/attempts/{id}", "getLmsAttempt", None, api.LmsAttempt),
    Endpoint("get", "lms/attempts/{id}/report", "getStudentReport", None, moodle.StudentReport),
    Endpoint(
        "post",
        "lms/attempts/{id}/acknowledgements",
        "acknowledgeGrade",
        moodle.GradeAcknowledgement,
        moodle.DeliveryState,
    ),
    Endpoint(
        "post",
        "lms/attempts/{id}/conflicts",
        "reportGradeConflict",
        moodle.GradeConflict,
        moodle.DeliveryState,
    ),
    Endpoint(
        "post", "runner/registrations", "registerRunner", api.Registration, api.RunnerCredentials
    ),
    Endpoint("post", "runner/heartbeats", "reportHeartbeat", api.Heartbeat, api.HeartbeatAck),
    Endpoint(
        "post",
        "runner/monitors/registrations",
        "registerMonitor",
        api.Registration,
        api.RunnerCredentials,
    ),
    Endpoint(
        "post",
        "runner/monitors/heartbeats",
        "reportMonitorHeartbeat",
        api.MonitorHeartbeat,
        api.HeartbeatAck,
    ),
    Endpoint("get", "runner/profiles/{id}", "downloadProfile", None, "binary"),
    Endpoint("get", "runner/runs/{id}", "getRunnerRun", None, api.RunSnapshot),
    Endpoint("get", "runner/runs/{id}/files/{kind}", "downloadRunFile", None, "binary"),
    Endpoint("put", "runner/runs/{id}/progress", "reportProgress", api.Progress, None, 204),
    Endpoint("post", "runner/runs/{id}/failures", "failRun", api.RunFailure, api.RunSnapshot),
    Endpoint("post", "runner/claims", "claimRun", api.Claim, api.Assignment),
    Endpoint("post", "runner/runs/{id}/flashing", "startFlashing", api.LeaseRequest, api.Lease),
    Endpoint("post", "runner/runs/{id}/renewals", "renewLease", api.Renewal, api.Lease),
    Endpoint("put", "runner/runs/{id}/manifest", "putManifest", ResultManifest, api.UploadPlan),
    Endpoint(
        "put", "runner/runs/{id}/objects/{object}/parts/{index}", "putBlock", "binary", None, 204
    ),
    Endpoint("post", "runner/runs/{id}/complete", "completeRun", api.Completion, api.Receipt),
    Endpoint("get", "staff/session", "getSession", None, staff.StaffSession),
    Endpoint("post", "staff/session", "loginStaff", staff.Login, staff.StaffSession),
    Endpoint("post", "staff/logout", "logoutStaff", None, staff.StaffSession),
    Endpoint("get", "staff/laboratories", "listLaboratories", None, staff.LaboratoryPage),
    Endpoint(
        "post", "staff/laboratories", "createLaboratory", staff.CreateLaboratory, staff.Laboratory
    ),
    Endpoint(
        "put",
        "staff/laboratories/{lab}",
        "renameLaboratory",
        staff.RenameLaboratory,
        staff.Laboratory,
    ),
    Endpoint("get", "staff/laboratories/{lab}/members", "listMembers", None, staff.MemberPage),
    Endpoint(
        "put",
        "staff/laboratories/{lab}/members/{id}",
        "setMemberRoles",
        staff.SetRoles,
        staff.Member,
    ),
    Endpoint("get", "staff/laboratories/{lab}/content", "listContent", None, staff.ContentPage),
    Endpoint(
        "post",
        "staff/laboratories/{lab}/content",
        "createContent",
        staff.CreateContent,
        staff.ContentDraft,
    ),
    Endpoint("get", "staff/content/{id}/draft", "getDraft", None, staff.ContentDraft),
    Endpoint("put", "staff/content/{id}/draft", "saveDraft", staff.SaveDraft, staff.ContentDraft),
    Endpoint(
        "post",
        "staff/content/{id}/validate",
        "validateDraft",
        staff.Revision,
        staff.ValidationResult,
    ),
    Endpoint(
        "post",
        "staff/content/{id}/versions",
        "publishDraft",
        staff.PublishDraft,
        staff.PublishedContent,
    ),
    Endpoint("get", "staff/content/{id}/versions", "listVersions", None, api.VersionPage),
    Endpoint("get", "staff/versions/{id}", "getVersion", None, staff.PublishedContent),
    Endpoint(
        "post", "staff/versions/{id}/moodle", "publishMoodleCheck", None, staff.PublishedContent
    ),
    Endpoint(
        "post", "staff/versions/{id}/restore", "restoreDraft", staff.Revision, staff.ContentDraft
    ),
    Endpoint("get", "staff/laboratories/{lab}/benches", "listBenches", None, staff.BenchPage),
    Endpoint(
        "get", "staff/laboratories/{lab}/monitors", "listMonitors", None, staff.BenchMonitorPage
    ),
    Endpoint(
        "post",
        "staff/laboratories/{lab}/monitors",
        "createMonitor",
        staff.BenchConfig,
        staff.BenchMonitor,
    ),
    Endpoint(
        "post",
        "staff/benches/{id}/monitor-registration-tokens",
        "issueMonitorRegistrationToken",
        staff.Revision,
        staff.RegistrationToken,
    ),
    Endpoint("get", "staff/laboratories/{lab}/queue", "listQueue", None, staff.QueuePage),
    Endpoint(
        "get",
        "staff/laboratories/{lab}/notifications",
        "listNotifications",
        None,
        staff.NotificationPage,
    ),
    Endpoint(
        "post",
        "staff/laboratories/{lab}/notifications/{notification}/read",
        "markNotificationRead",
        None,
        staff.StaffNotification,
    ),
    Endpoint(
        "post", "staff/laboratories/{lab}/benches", "createBench", staff.BenchConfig, staff.Bench
    ),
    Endpoint("put", "staff/benches/{id}", "updateBench", staff.UpdateBench, staff.Bench),
    Endpoint("get", "staff/benches/{id}/health", "getBenchHealth", None, staff.BenchHealth),
    Endpoint(
        "get", "staff/attempts/{id}/retention", "getAttemptRetention", None, staff.RetentionView
    ),
    Endpoint(
        "put",
        "staff/attempts/{id}/retention",
        "setAttemptRetention",
        staff.RetentionChange,
        staff.RetentionView,
    ),
    Endpoint(
        "get", "staff/test-runs/{id}/retention", "getTestRetention", None, staff.RetentionView
    ),
    Endpoint(
        "put",
        "staff/test-runs/{id}/retention",
        "setTestRetention",
        staff.RetentionChange,
        staff.RetentionView,
    ),
    Endpoint("get", "staff/benches/{id}/profile", "getBenchProfile", None, staff.BenchProfile),
    Endpoint(
        "post",
        "staff/benches/{id}/drain",
        "scheduleMaintenance",
        staff.BenchDrain,
        api.Operation,
        202,
    ),
    Endpoint("get", "staff/attempts/{id}/run-budget", "getRunBudget", None, staff.RunBudget),
    Endpoint(
        "post",
        "staff/benches/{id}/registration-tokens",
        "issueRegistrationToken",
        staff.Revision,
        staff.RegistrationToken,
    ),
    Endpoint(
        "post",
        "staff/benches/{id}/commands",
        "commandBench",
        staff.BenchCommand,
        api.Operation,
        202,
    ),
    Endpoint(
        "post",
        "staff/laboratories/{lab}/test-runs",
        "launchTest",
        staff.TestLaunch,
        api.Operation,
        202,
    ),
    Endpoint("get", "staff/test-runs/{id}", "getTestRun", None, Run),
    Endpoint("get", "staff/test-runs/{id}/score", "getTestScore", None, staff.TestScore),
    Endpoint(
        "get", "staff/laboratories/{lab}/assignments", "listAssignments", None, staff.AssignmentPage
    ),
    Endpoint(
        "get",
        "staff/assignments/{id}/report-policy",
        "getReportPolicy",
        None,
        staff.AssignmentReportPolicy,
    ),
    Endpoint(
        "put",
        "staff/assignments/{id}/report-policy",
        "setReportPolicy",
        staff.ReportPolicy,
        staff.AssignmentCard,
    ),
    Endpoint("get", "staff/laboratories/{lab}/attempts", "listAttempts", None, staff.AttemptPage),
    Endpoint(
        "get",
        "staff/attempts/{id}/grade-conflict",
        "getGradeConflict",
        None,
        staff.GradeConflictView,
    ),
    Endpoint(
        "post",
        "staff/attempts/{id}/grade-resolutions",
        "resolveGradeConflict",
        staff.GradeResolution,
        GradeRevision,
    ),
    Endpoint("get", "staff/attempts/{id}/report", "getStaffReport", None, staff.StaffReport),
    Endpoint(
        "get", "staff/attempts/{id}/evidence", "getAttemptEvidence", None, staff.AttemptEvidence
    ),
    Endpoint(
        "get",
        "staff/attempts/{id}/measurements",
        "getAttemptMeasurements",
        None,
        staff.MeasurementIndex,
    ),
    Endpoint(
        "get",
        "staff/attempts/{id}/measurements/{fragment}",
        "getMeasurementFragment",
        None,
        staff.MeasurementPage,
    ),
    Endpoint(
        "get",
        "staff/test-runs/{id}/measurements",
        "getTestMeasurements",
        None,
        staff.MeasurementIndex,
    ),
    Endpoint(
        "get",
        "staff/test-runs/{id}/measurements/{fragment}",
        "getTestMeasurementFragment",
        None,
        staff.MeasurementPage,
    ),
    Endpoint(
        "get", "staff/recalculations/{id}", "getRecalculation", None, staff.RecalculationPreview
    ),
    Endpoint(
        "get",
        "staff/laboratories/{lab}/integrations",
        "listIntegrations",
        None,
        staff.IntegrationPage,
    ),
    Endpoint(
        "post", "staff/integrations/{id}/teacher-codes", "issueTeacherCode", None, staff.LinkCode
    ),
    Endpoint("get", "staff/attempts/{id}/firmware", "downloadFirmware", None, "binary"),
    Endpoint("get", "staff/attempts/{id}", "getStaffAttempt", None, api.StaffAttempt),
    Endpoint(
        "post", "staff/attempts/{id}/extra-runs", "requestExtraRun", api.Reason, api.Operation, 202
    ),
    Endpoint(
        "post",
        "staff/attempts/{id}/manual-grades",
        "setManualGrade",
        api.ManualGrade,
        GradeRevision,
    ),
    Endpoint(
        "post",
        "staff/recalculations",
        "previewRecalculation",
        api.Recalculation,
        api.Operation,
        202,
    ),
    Endpoint(
        "post",
        "staff/recalculations/{id}/confirm",
        "confirmRecalculation",
        api.Confirmation,
        api.Operation,
        202,
    ),
    Endpoint("get", "staff/operations/{id}", "getOperation", None, api.Operation),
)


def physical_operation(operation: str) -> str:
    return "physical" + operation[:1].upper() + operation[1:]


_PHYSICAL = {
    physical_operation(e.operation): e
    for e in _BASE_ENDPOINTS
    if e.path.startswith("runner/") and not e.path.startswith("runner/monitors/")
}
ENDPOINTS = (
    *_BASE_ENDPOINTS,
    *(
        replace(e, operation=name, path=e.path.replace("runner/", "runner/physical/", 1))
        for name, e in _PHYSICAL.items()
    ),
)


def ref(model: Model) -> Json:
    return {"$ref": f"#/components/schemas/{model.__name__}"}


def content(model: Model) -> Json:
    return {"application/json": {"schema": ref(model)}}


def media_content(model: Model | Literal["binary"]) -> Json:
    binary = {"type": "string", "format": "binary"}
    if model == "binary":
        return {"application/octet-stream": {"schema": binary}}
    if model in (moodle.MoodleSubmission, staff.TestLaunch):
        return {
            "multipart/form-data": {
                "schema": {
                    "type": "object",
                    "required": ["metadata", "firmware"],
                    "properties": {"metadata": ref(model), "firmware": binary},
                },
                "encoding": {"metadata": {"contentType": "application/json"}},
            }
        }
    return content(model)


DIGEST = {"type": "string", "pattern": "^[0-9a-f]{64}$"}


def header(name: str, schema: Json) -> Json:
    return {"in": "header", "name": name, "required": True, "schema": schema}


def runner_errors(endpoint: Endpoint) -> dict[str, int]:
    errors = {"incompatible_version": 409}
    if endpoint.request is api.Registration:
        errors["unauthenticated"] = 401
    if endpoint.request is api.MonitorHeartbeat:
        errors["profile_mismatch"] = 409
    if endpoint.request is api.Claim:
        errors.update(
            bench_not_ready=409,
            bench_busy=409,
            profile_mismatch=409,
            request_conflict=409,
            lease_expired=409,
            invalid_transition=409,
        )
    if endpoint.path.startswith("runner/runs/") and endpoint.operation != "getRunnerRun":
        errors.update(lease_mismatch=409, lease_expired=409, invalid_transition=409)
    if endpoint.request is api.Progress:
        errors["sequence_conflict"] = 409
    if endpoint.operation in {"putManifest", "completeRun"}:
        errors.update(manifest_conflict=409, checksum_mismatch=422)
    if endpoint.operation == "completeRun":
        errors["result_incomplete"] = 409
    if endpoint.operation == "putBlock":
        errors.update(invalid_block=422, block_conflict=409, checksum_mismatch=422)
    return errors


def operation(endpoint: Endpoint) -> Json:
    if endpoint.operation in _PHYSICAL:
        physical = operation(_PHYSICAL[endpoint.operation])
        physical["operationId"] = endpoint.operation
        if endpoint.operation == "physicalStartFlashing":
            physical["x-idempotency"] = "single-use"
        if endpoint.operation in {
            "physicalStartFlashing",
            "physicalRegisterRunner",
            "physicalClaimRun",
            "physicalRenewLease",
            "physicalDownloadRunFile",
        }:
            physical["x-runner-errors"]["forbidden"] = 403
        for parameter in physical["parameters"]:
            if parameter["name"] == api.PROTOCOL_HEADER:
                parameter["schema"]["enum"] = ["1.1"]
        return physical
    group = endpoint.path.split("/")[0]
    staff_command = group == "staff" and endpoint.method != "get"
    result: Json = {"description": "Success", "headers": REQUEST_HEADERS}
    if endpoint.response:
        result["content"] = media_content(endpoint.response)
    if group in ("runner", "lms", "staff"):
        headers: Json = {
            **REQUEST_HEADERS,
            "Cache-Control": {"required": True, "schema": {"type": "string", "const": "no-store"}},
        }
        result["headers"] = headers
    if endpoint.response == "binary":
        result["headers"][api.DIGEST_HEADER] = {"required": True, "schema": DIGEST}
        result["headers"]["Content-Length"] = {
            "required": True,
            "schema": {"type": "integer", "minimum": 0},
        }
    responses: Json = {
        str(endpoint.status): result,
        **{str(status): {"$ref": f"#/components/responses/Error{status}"} for status in ERRORS},
        "default": {
            "description": "Request failed",
            "headers": REQUEST_HEADERS,
            "content": content(ErrorResponse),
        },
    }
    if endpoint.request is api.Claim:
        responses["204"] = {
            "description": "No compatible work available",
            "headers": REQUEST_HEADERS,
        }

    op: Json = {
        "operationId": endpoint.operation,
        "tags": [group],
        "x-implementation-status": "planned",
        "security": []
        if endpoint.request is api.Registration
        else [{"staff": [], "csrf": []}]
        if staff_command
        else [{group: []}],
        "responses": responses,
        "parameters": [
            {
                "name": name,
                "in": "path",
                "required": True,
                "schema": {"type": "integer", "minimum": 0}
                if name == "index"
                else {"type": "string", "enum": list(api.FILE_KINDS)}
                if name == "kind"
                else {"type": "string", "format": "uuid"},
            }
            for name in re.findall(r"{(\w+)}", endpoint.path)
        ],
    }
    if endpoint.request:
        op["requestBody"] = {"required": True, "content": media_content(endpoint.request)}
    if group == "staff":
        op["x-staff-errors"] = {"forbidden": 403, "not_found": 404}
        if staff_command:
            op["x-staff-errors"].update(csrf_failed=403, idempotency_conflict=409)
        if endpoint.operation in (
            "saveDraft",
            "validateDraft",
            "publishDraft",
            "restoreDraft",
            "setMemberRoles",
            "renameLaboratory",
            "setReportPolicy",
            "setTestRetention",
            "setAttemptRetention",
            "resolveGradeConflict",
            "setManualGrade",
            "confirmRecalculation",
            "updateBench",
            "commandBench",
            "scheduleMaintenance",
            "launchTest",
            "issueRegistrationToken",
            "issueMonitorRegistrationToken",
        ):
            op["x-staff-errors"]["revision_conflict"] = 409
        if endpoint.operation == "getSession":
            op["security"] = [{}, {"staff": []}]
        if endpoint.response is staff.StaffSession:
            result["headers"]["Set-Cookie"] = {
                "schema": {"type": "string"},
                "description": "crat_session, Secure, HttpOnly, SameSite=Lax, Path=/",
            }
        if endpoint.operation.startswith("list"):
            props = PageQuery.model_json_schema()["properties"]
            for name in ("limit", "cursor"):
                schema = (
                    props[name]
                    if name == "limit"
                    else {"type": "string", "pattern": "^[A-Za-z0-9_-]+$", "maxLength": 1024}
                )
                op["parameters"].append(
                    {"name": name, "in": "query", "required": False, "schema": schema}
                )
        if endpoint.response is staff.MeasurementPage:
            for name in ("from_ns", "to_ns", "cursor"):
                schema = (
                    {"type": "string", "pattern": "^[A-Za-z0-9_-]+$", "maxLength": 1024}
                    if name == "cursor"
                    else {"type": "integer", "minimum": 0, "maximum": 2**53 - 1}
                )
                op["parameters"].append(
                    {"name": name, "in": "query", "required": False, "schema": schema}
                )
        if endpoint.operation in ("listQueue", "listNotifications"):
            filters = (
                {
                    "bench_id": {"type": "string", "format": "uuid"},
                    "binding_id": {"type": "string", "format": "uuid"},
                    "work_id": {"type": "string", "format": "uuid"},
                    "state": {"type": "string", "enum": ["QUEUED", "ACTIVE", "HISTORY"]},
                }
                if endpoint.operation == "listQueue"
                else {
                    "severity": {"type": "string", "enum": ["WARNING", "CRITICAL"]},
                    "unread": {"type": "boolean"},
                }
            )
            for name, schema in filters.items():
                op["parameters"].append(
                    {"name": name, "in": "query", "required": False, "schema": schema}
                )
        if endpoint.operation == "listAttempts":
            for name, schema in (
                ("assignment_id", {"type": "string", "format": "uuid"}),
                ("status", {"$ref": "#/components/schemas/AttemptStatus"}),
                ("search", {"type": "string", "minLength": 1}),
            ):
                op["parameters"].append(
                    {"name": name, "in": "query", "required": False, "schema": schema}
                )
    if group == "lms":
        if endpoint.method == "get":
            for name in ("course_id", "assignment_id", "student_id"):
                op["parameters"].append(
                    {
                        "name": name,
                        "in": "query",
                        "required": True,
                        "schema": {"type": "string", "pattern": r"\S"},
                    }
                )
        op["x-lms-errors"] = {
            "linkTeacher": {"invalid_link_code": 401, "link_conflict": 409},
            "listLmsChecks": {"forbidden": 403},
            "approveGrade": {"forbidden": 403, "revision_conflict": 409},
            "approveResolution": {"forbidden": 403, "revision_conflict": 409},
            "updateGradeConflict": {"revision_conflict": 409},
            "revokeCourseAccess": {},
            "bindAssignment": {"forbidden": 403, "binding_conflict": 409, "request_conflict": 409},
            "submitAttempt": {
                "binding_mismatch": 409,
                "submission_conflict": 409,
                "checksum_mismatch": 422,
            },
            "getLmsAttempt": {"not_found": 404},
            "getStudentReport": {"not_found": 404},
            "acknowledgeGrade": {"revision_conflict": 409, "delivery_blocked": 409},
            "reportGradeConflict": {"revision_conflict": 409},
        }[endpoint.operation]
    if group == "runner":
        op["x-runner-errors"] = runner_errors(endpoint)
        if endpoint.request is not api.Registration:
            op["parameters"].append(
                header(
                    api.PROTOCOL_HEADER,
                    {"type": "string", "enum": list(SUPPORTED.runner_protocols)},
                )
            )
        if endpoint.operation in {"downloadRunFile", "putManifest", "putBlock"}:
            op["parameters"].append(header(api.LEASE_HEADER, {"type": "string", "format": "uuid"}))
        if endpoint.operation in {"putManifest", "putBlock"}:
            op["parameters"].append(header(api.DIGEST_HEADER, DIGEST))
    if staff_command:
        op["parameters"].append(
            {
                "name": CSRF_HEADER,
                "in": "header",
                "required": True,
                "schema": {"type": "string", "minLength": 1},
            }
        )
        op["parameters"].append(
            {
                "name": IDEMPOTENCY_KEY,
                "in": "header",
                "required": True,
                "schema": {"type": "string", "format": "uuid"},
            }
        )
        op["x-idempotency"] = (
            "session-transition"
            if endpoint.response is staff.StaffSession
            else "single-use"
            if endpoint.response in (staff.RegistrationToken, staff.LinkCode)
            else "staff-key"
        )
    elif endpoint.method == "get":
        op["x-idempotency"] = "safe"
    else:
        op["x-idempotency"] = {
            "submitAttempt": "submission",
            "linkTeacher": "single-use",
            "listLmsChecks": "safe",
            "approveGrade": "single-use",
            "approveResolution": "single-use",
            "updateGradeConflict": "attempt-revision-observation",
            "revokeCourseAccess": "safe",
            "bindAssignment": "request_id",
            "acknowledgeGrade": "attempt-revision",
            "reportGradeConflict": "attempt-revision-observation",
            "registerRunner": "single-use",
            "registerMonitor": "single-use",
            "reportMonitorHeartbeat": "state-snapshot",
            "claimRun": "request_id",
            "startFlashing": "run-lease",
            "renewLease": "lease-request_id",
            "reportHeartbeat": "state-snapshot",
            "reportProgress": "run-sequence",
            "failRun": "run-failure",
            "putManifest": "run-manifest",
            "putBlock": "run-object-index",
            "completeRun": "run-manifest",
        }[endpoint.operation]
    return op


def describe(document: Json, *, planned: bool) -> Json:
    """Keep K1 headers and K5 command semantics identical in both OpenAPI documents."""
    spec = deepcopy(document)
    models: set[Model] = {*DOCUMENTS, api.ApiError} if planned else {ErrorResponse}
    for endpoint in ENDPOINTS:
        path = API_PREFIX + "/" + endpoint.path
        live = spec["paths"].get(path, {}).get(endpoint.method)
        if live is None and not planned:
            continue
        op = operation(endpoint)
        if live is not None:
            if live["operationId"] != endpoint.operation:
                raise ValueError(f"Operation mismatch for {endpoint.method} {path}")
            op.pop("x-implementation-status")
        for model in (endpoint.request, endpoint.response):
            if isinstance(model, type):
                models.add(model)
        spec["paths"].setdefault(path, {})[endpoint.method] = op

    _, schema = models_json_schema(
        [(model, "validation") for model in sorted(models, key=lambda m: m.__name__)],
        ref_template="#/components/schemas/{model}",
    )
    schemas = spec["components"]["schemas"]
    for name, definition in schema["$defs"].items():
        if name in schemas and schemas[name] != definition:
            # FastAPI omits explicit null defaults when serializing its OpenAPI model.
            # Compare the other fields strictly and keep the complete v1 wire schema.
            normalized = deepcopy(definition)
            for prop in normalized.get("properties", {}).values():
                if prop.get("default") is None:
                    prop.pop("default", None)
            if schemas[name] != normalized:
                raise ValueError(f"Conflicting schema for {name}")
        schemas[name] = definition
    spec["components"]["responses"] = {
        f"Error{status}": {**error_spec(status), "content": content(ErrorResponse)}
        for status in ERRORS
    }
    spec["components"]["securitySchemes"] = {
        "lms": {"type": "http", "scheme": "bearer"},
        "runner": {"type": "http", "scheme": "bearer"},
        "staff": {"type": "apiKey", "in": "cookie", "name": SESSION_COOKIE},
        "csrf": {"type": "apiKey", "in": "header", "name": CSRF_HEADER},
    }
    return spec
