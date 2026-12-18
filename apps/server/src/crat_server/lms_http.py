"""K4 delivery and status. The authenticated integration owns the external identifiers."""

import os
from functools import partial
from pathlib import Path
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Request, Response
from sqlalchemy import Connection
from starlette.concurrency import run_in_threadpool

from crat_contracts.common import Text
from crat_contracts.moodle import LmsAttempt
from crat_contracts.rest import API_PREFIX, ErrorResponse

from .artifacts import LocalFiles
from .attempts import Attempts
from .authorization import authorize
from .lms_keys import verify
from .rest import ApiProblem
from .sessions import staff_engine
from .submission_form import read_submission

router = APIRouter(prefix=API_PREFIX + "/lms", responses={422: {"model": ErrorResponse}})


def _access(request: Request, response: Response) -> tuple[UUID, Attempts]:
    if request.url.scheme != "https":
        raise ApiProblem(403, "forbidden")
    engine = staff_engine()
    with engine.begin() as db:
        actor = authorize(request, "lms", partial(verify, db))

    def guard(connection: Connection, instance: UUID) -> None:
        # Do not hold a DB connection while receiving a file. Lock the current credential
        # in the transaction that actually reads or registers the attempt.
        if authorize(request, "lms", partial(verify, connection)).id != instance:
            raise ApiProblem(403, "forbidden")

    directory = os.getenv("CRAT_ARTIFACT_ROOT")
    if not directory or not Path(directory).is_absolute():
        raise ApiProblem(503, "unavailable")
    response.headers["Cache-Control"] = "no-store"
    return actor.id, Attempts(engine, LocalFiles(Path(directory)), guard=guard)


Access = Annotated[tuple[UUID, Attempts], Depends(_access)]


@router.post("/attempts", operation_id="submitAttempt")
async def submit(request: Request, access: Access) -> LmsAttempt:
    instance, service = access
    metadata, firmware = await read_submission(request)
    return await run_in_threadpool(service.submit, instance, metadata, firmware)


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
    for name in ("course_id", "assignment_id", "student_id"):
        if len(request.query_params.getlist(name)) != 1 or "\x00" in request.query_params[name]:
            raise ApiProblem(400, "bad_request")
    return service.read(
        instance, id, course_id=course_id, assignment_id=assignment_id, student_id=student_id
    )
