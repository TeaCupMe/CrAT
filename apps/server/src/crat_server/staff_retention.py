"""K5 evidence holds. No browser route ever deletes files."""

from uuid import UUID

from fastapi import APIRouter, Depends, Request
from sqlalchemy import Connection, text

from crat_contracts import staff
from crat_contracts.rest import API_PREFIX, ErrorResponse

from . import staff_access as access
from . import staff_journal
from .authorization import Principal
from .idempotency import command_key, execute_once
from .rest import ApiProblem
from .retention import Owner, Policy, plan
from .staff_benches import session

router = APIRouter(
    prefix=API_PREFIX + "/staff",
    dependencies=[Depends(access.private_response)],
    responses={422: {"model": ErrorResponse}},
)


def authorize(db: Connection, actor: Principal, owner: Owner) -> UUID:
    if owner.test:
        lab = db.scalar(
            text("SELECT lab_id FROM test_requests WHERE id=:id AND actor_id=:actor"),
            {"id": owner.id, "actor": actor.id},
        )
        if not lab:
            raise ApiProblem(404, "not_found")
        access.require(db, actor, lab, "test_run")
    else:
        lab = staff_journal.scope(db, actor, owner.id)
        access.require(db, actor, lab, "read_attempts")
        access.require(db, actor, lab, "grade")
    return lab


def _retention(
    request: Request, owner: Owner, body: staff.RetentionChange | None = None
) -> staff.RetentionView:
    with session(request) as (db, actor):
        authorize(db, actor, owner)
        owner.lock(db, write=body is not None)
        lab = authorize(db, actor, owner)
        policy = Policy.configured()
        if body is None:
            return plan(db, owner, policy).view
        if "\x00" in body.reason or not body.reason.strip():
            raise ApiProblem(422, "validation_error")
        operation = "setTestRetention" if owner.test else "setAttemptRetention"

        def apply() -> staff.RetentionView:
            assert body
            before = plan(db, owner, policy).view
            if before.revision != body.expected_revision:
                raise ApiProblem(409, "revision_conflict")
            if not before.can_protect or before.protected == body.protected:
                raise ApiProblem(409, "invalid_transition")
            db.execute(
                text(f"""
                UPDATE {owner.table} SET protected=:value,retention_revision=retention_revision+1
                WHERE id=:id
            """),
                {"value": body.protected, "id": owner.id},
            )
            action = "protect" if body.protected else "release"
            access.audit(db, actor, lab, operation, owner.id, f"{action} {body.reason}")
            return plan(db, owner, policy).view

        return execute_once(
            db, actor, operation, command_key(request), owner.id, body, staff.RetentionView, apply
        )


@router.get("/attempts/{id}/retention", operation_id="getAttemptRetention")
def attempt(request: Request, id: UUID) -> staff.RetentionView:
    return _retention(request, Owner(id, False))


@router.put("/attempts/{id}/retention", operation_id="setAttemptRetention")
def change_attempt(request: Request, id: UUID, body: staff.RetentionChange) -> staff.RetentionView:
    return _retention(request, Owner(id, False), body)


@router.get("/test-runs/{id}/retention", operation_id="getTestRetention")
def trial(request: Request, id: UUID) -> staff.RetentionView:
    return _retention(request, Owner(id, True))


@router.put("/test-runs/{id}/retention", operation_id="setTestRetention")
def change_trial(request: Request, id: UUID, body: staff.RetentionChange) -> staff.RetentionView:
    return _retention(request, Owner(id, True), body)
