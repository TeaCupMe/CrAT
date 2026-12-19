"""K5 staff recalculation endpoints."""

from uuid import UUID

from fastapi import APIRouter, Depends, Request

from crat_contracts import api, staff
from crat_contracts.rest import API_PREFIX, ErrorResponse

from . import recalculations as rec
from . import staff_access as access
from .idempotency import command_key, execute_once
from .rest import ApiProblem

router = APIRouter(
    prefix=API_PREFIX + "/staff",
    dependencies=[Depends(access.private_response)],
    responses={422: {"model": ErrorResponse}},
)


@router.post("/recalculations", operation_id="previewRecalculation", status_code=202)
def preview(request: Request, body: api.Recalculation) -> api.Operation:
    with access.staff_engine().begin() as db:
        actor = access.teacher(request, db)
        lab = rec.authorize(db, actor, body.attempt_ids, body.rubric_version_id)
        return execute_once(
            db,
            actor,
            "previewRecalculation",
            command_key(request),
            None,
            body,
            api.Operation,
            lambda: rec.enqueue(db, actor, lab, body.rubric_version_id, body.attempt_ids),
        )


@router.get("/recalculations/{id}", operation_id="getRecalculation")
def read(request: Request, id: UUID) -> staff.RecalculationPreview:
    with access.staff_engine().begin() as db:
        actor = access.teacher(request, db)
        return rec.preview(db, actor, id)[1]


@router.post("/recalculations/{id}/confirm", operation_id="confirmRecalculation", status_code=202)
def confirm(request: Request, id: UUID, body: api.Confirmation) -> api.Operation:
    with access.staff_engine().begin() as db:
        actor = access.teacher(request, db)
        row = rec.lookup(db, actor, id)
        if not row or row["preview_id"]:
            raise ApiProblem(404, "not_found")

        def apply() -> api.Operation:
            selected = rec.selection(db, id, body.evaluation_ids)
            attempts = tuple(s["attempt_id"] for s in selected)
            lab = rec.authorize(db, actor, attempts, row["rubric_id"])
            rec.validate_selection(db, selected)
            return rec.enqueue(
                db,
                actor,
                lab,
                row["rubric_id"],
                attempts,
                preview_id=id,
                selected=body.evaluation_ids,
            )

        return execute_once(
            db, actor, "confirmRecalculation", command_key(request), id, body, api.Operation, apply
        )
