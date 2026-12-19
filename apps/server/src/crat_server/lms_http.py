"""K4 delivery and status. The authenticated integration owns the external identifiers."""

from collections.abc import Generator
from contextlib import contextmanager
from functools import partial
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Request, Response
from sqlalchemy import Connection
from starlette.concurrency import run_in_threadpool

from crat_contracts import moodle as m
from crat_contracts.common import Text
from crat_contracts.moodle import LmsAttempt
from crat_contracts.rest import API_PREFIX, ErrorResponse

from . import lms_catalog, lms_results, staff_grades
from .artifacts import configured_files
from .attempts import Attempts
from .authorization import authorize
from .lms_keys import verify
from .rest import ApiProblem
from .sessions import staff_engine
from .submission_form import read_submission

router = APIRouter(prefix=API_PREFIX + "/lms", responses={422: {"model": ErrorResponse}})


@contextmanager
def _transaction(
    request: Request, response: Response
) -> Generator[tuple[Connection, UUID], None, None]:
    if request.url.scheme != "https":
        raise ApiProblem(403, "forbidden")
    response.headers["Cache-Control"] = "no-store"
    with staff_engine().begin() as db:
        actor = authorize(request, "lms", partial(verify, db))
        yield db, actor.id


def _access(request: Request, response: Response) -> tuple[UUID, Attempts]:
    with _transaction(request, response) as (db, principal):
        engine = db.engine

    def guard(connection: Connection, instance: UUID) -> None:
        # Do not hold a DB connection while receiving a file. Lock the current credential
        # in the transaction that actually reads or registers the attempt.
        if authorize(request, "lms", partial(verify, connection)).id != instance:
            raise ApiProblem(403, "forbidden")

    return principal, Attempts(engine, configured_files(), guard=guard)


Access = Annotated[tuple[UUID, Attempts], Depends(_access)]


@router.post("/teacher-links", operation_id="linkTeacher")
def link(request: Request, response: Response, body: m.TeacherCode) -> m.TeacherLink:
    with _transaction(request, response) as (db, instance):
        return lms_catalog.link_teacher(db, instance, body)


@router.post("/check-catalog", operation_id="listLmsChecks")
def catalog(request: Request, response: Response, body: m.CourseAccess) -> m.CheckCatalog:
    with _transaction(request, response) as (db, instance):
        return lms_catalog.catalog(db, instance, body)


@router.post("/grade-approvals", operation_id="approveGrade")
def approve(request: Request, response: Response, body: m.GradeApproval) -> m.AccessReceipt:
    with _transaction(request, response) as (db, instance):
        staff_grades.approve(db, instance, body)
        return m.AccessReceipt(schema_version="1.0", action="approved")


@router.post("/access-revocations", operation_id="revokeCourseAccess")
def revoke(request: Request, response: Response, body: m.AccessRevocation) -> m.AccessReceipt:
    with _transaction(request, response) as (db, instance):
        staff_grades.revoke(db, instance, body)
        return m.AccessReceipt(schema_version="1.0", action="revoked")


@router.post("/resolution-approvals", operation_id="approveResolution")
def approve_resolution(
    request: Request, response: Response, body: m.ResolutionApproval
) -> m.AccessReceipt:
    with _transaction(request, response) as (db, instance):
        staff_grades.approve(db, instance, body)
        return m.AccessReceipt(schema_version="1.0", action="approved")


@router.post("/attempts/{id}/conflict-observations", operation_id="updateGradeConflict")
def update_conflict(
    request: Request, response: Response, id: UUID, body: m.ConflictObservation
) -> m.DeliveryState:
    with _transaction(request, response) as (db, instance):
        return lms_results.observe(db, instance, id, body)


@router.post("/bindings", operation_id="bindAssignment")
def bind(request: Request, response: Response, body: m.BindingRequest) -> m.AssignmentBinding:
    with _transaction(request, response) as (db, instance):
        return lms_catalog.bind(db, instance, body)


@router.post("/attempts", operation_id="submitAttempt")
async def submit(request: Request, access: Access) -> LmsAttempt:
    instance, service = access
    metadata, firmware = await read_submission(request)
    return await run_in_threadpool(service.submit, instance, metadata, firmware)


def _context(request: Request) -> None:
    for name in ("course_id", "assignment_id", "student_id"):
        if len(request.query_params.getlist(name)) != 1 or "\x00" in request.query_params[name]:
            raise ApiProblem(400, "bad_request")


@router.get("/attempts/{id}/report", operation_id="getStudentReport")
def report(
    request: Request,
    response: Response,
    id: UUID,
    course_id: Text,
    assignment_id: Text,
    student_id: Text,
) -> m.StudentReport:
    with _transaction(request, response) as (db, instance):
        _context(request)
        return lms_results.read_report(db, instance, id, course_id, assignment_id, student_id)


@router.post("/attempts/{id}/acknowledgements", operation_id="acknowledgeGrade")
def acknowledge(
    request: Request, response: Response, id: UUID, body: m.GradeAcknowledgement
) -> m.DeliveryState:
    with _transaction(request, response) as (db, instance):
        return lms_results.delivery(db, instance, id, body)


@router.post("/attempts/{id}/conflicts", operation_id="reportGradeConflict")
def conflict(
    request: Request, response: Response, id: UUID, body: m.GradeConflict
) -> m.DeliveryState:
    with _transaction(request, response) as (db, instance):
        return lms_results.delivery(db, instance, id, body)


@router.get("/attempts/{id}", operation_id="getLmsAttempt")
def read(
    request: Request,
    id: UUID,
    course_id: Text,
    assignment_id: Text,
    student_id: Text,
    access: Access,
) -> LmsAttempt:
    instance, service = access
    _context(request)
    return service.read(
        instance, id, course_id=course_id, assignment_id=assignment_id, student_id=student_id
    )
