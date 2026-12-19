"""U5. Commands and immutable K6 proposals for one Moodle assignment."""

from typing import Literal
from uuid import UUID, uuid4

from sqlalchemy import Connection, RowMapping, text

from crat_contracts import api, staff
from crat_contracts.attempts import GradeRevision
from crat_contracts.jobs import JobRequest, JobSnapshot, StaffOperation

from . import pa1
from . import staff_access as access
from .authorization import Principal
from .grading import ENGINE_VERSION
from .jobs import Jobs
from .rest import ApiProblem
from .staff_journal import assignment_scope


def authorize(db: Connection, actor: Principal, attempts: tuple[UUID, ...], rubric: UUID) -> UUID:
    lab = assignment_scope(db, actor, attempts)
    access.require(db, actor, lab, "grade")
    if lab == pa1.LAB:
        raise ApiProblem(403, "forbidden")
    if not db.scalar(
        text("""
        SELECT 1 FROM published_versions p JOIN staff_content s USING(item_id)
        JOIN content_items c ON c.id=p.item_id
        WHERE p.id=:rubric AND c.kind='rubric'
        AND (s.visibility='GLOBAL' OR (s.visibility='LABORATORY' AND s.lab_id=:lab))
        FOR SHARE OF s
    """),
        {"lab": lab, "rubric": rubric},
    ):
        raise ApiProblem(404, "not_found")
    return lab


def lookup(db: Connection, actor: Principal, id: UUID) -> RowMapping | None:
    row = (
        db.execute(
            text("""
        SELECT * FROM staff_recalculations WHERE id=:id AND actor_id=:actor
    """),
            {"id": id, "actor": actor.id},
        )
        .mappings()
        .one_or_none()
    )
    if row:
        authorize(db, actor, tuple(row["attempt_ids"]), row["rubric_id"])
    return row


def progress(id: UUID, job: JobSnapshot, total: int) -> api.Operation:
    errors = ()
    if job.status == "FAILED":
        errors = (
            api.ApiError(code=job.last_error or "worker_error", message="Перерасчёт не применён"),
        )
    return api.Operation(
        schema_version="1.0",
        id=id,
        status="PENDING" if job.status == "RETRY_WAIT" else job.status,
        processed=total if job.status == "SUCCEEDED" else 0,
        total=total,
        errors=errors,
    )


def preview(
    db: Connection, actor: Principal, id: UUID
) -> tuple[RowMapping, staff.RecalculationPreview]:
    row = lookup(db, actor, id)
    if not row or row["preview_id"]:
        raise ApiProblem(404, "not_found")
    if Jobs(db).get(row["job_id"]).status != "SUCCEEDED":
        raise ApiProblem(409, "invalid_transition")
    proposals = db.scalars(
        text("""
        SELECT proposal FROM recalculation_rows WHERE operation_id=:id
        ORDER BY array_position(CAST(:attempts AS uuid[]),attempt_id)
    """),
        {"id": id, "attempts": row["attempt_ids"]},
    )
    return row, staff.RecalculationPreview(
        schema_version="1.0",
        operation_id=id,
        rows=tuple(staff.PreviewRow.model_validate(p) for p in proposals),
    )


def selection(db: Connection, preview_id: UUID, ids: tuple[UUID, ...]) -> list[RowMapping]:
    if not 1 <= len(ids) <= 100 or len(ids) != len(set(ids)):
        raise ApiProblem(422, "validation_error")
    rows = list(
        db.execute(
            text("""
        SELECT * FROM recalculation_rows WHERE operation_id=:preview AND evaluation_id=ANY(:ids)
        ORDER BY attempt_id
    """),
            {"preview": preview_id, "ids": list(ids)},
        ).mappings()
    )
    if len(rows) != len(ids):
        raise ApiProblem(422, "validation_error")
    return rows


def lock_grades(db: Connection, ids: tuple[UUID, ...], *, write: bool) -> dict[UUID, RowMapping]:
    # Lock in stable order. Read conflicts in a fresh statement after a concurrent
    # Moodle acknowledgement, manual decision or another batch has committed.
    params = {"ids": list(ids)}
    db.execute(
        text(
            "SELECT id FROM attempts WHERE id=ANY(:ids) ORDER BY id FOR "
            + ("UPDATE" if write else "SHARE")
        ),
        params,
    ).all()
    rows = db.execute(
        text("""
        SELECT a.id,a.status,a.grade,
               EXISTS (
                    SELECT FROM lms_results r
                    WHERE r.attempt_id=a.id AND r.conflict_id IS NOT NULL
                      AND NOT EXISTS (SELECT FROM grade_decisions d
                         WHERE d.conflict_id=r.conflict_id AND d.action='rescale_auto')
               ) OR ((a.grade->>'revision')::bigint >1 AND NOT EXISTS (
                   SELECT FROM confirmed_recalculations c WHERE c.attempt_id=a.id
                     AND c.revision=(a.grade->>'revision')::bigint
                   UNION ALL SELECT FROM grade_decisions d WHERE d.attempt_id=a.id
                     AND d.revision=(a.grade->>'revision')::bigint AND d.action='rescale_auto'
               )) AS manual,
               EXISTS(SELECT FROM lms_results r WHERE r.attempt_id=a.id
                      AND r.resolution_id IS NOT NULL AND r.acknowledged_at IS NULL
                      AND r.revision=(a.grade->>'revision')::bigint) AS awaiting_resolution
        FROM attempts a WHERE a.id=ANY(:ids)
    """),
        params,
    ).mappings()
    return {row["id"]: row for row in rows}


def validate_selection(db: Connection, rows: list[RowMapping]) -> None:
    states = lock_grades(db, tuple(r["attempt_id"] for r in rows), write=True)
    for row in rows:
        state = states[row["attempt_id"]]
        proposal = staff.PreviewRow.model_validate(row["proposal"])
        if (
            state["manual"]
            or state["awaiting_resolution"]
            or state["status"] != "COMPLETED"
            or not state["grade"]
        ):
            raise ApiProblem(409, "revision_conflict")
        grade = GradeRevision.model_validate(state["grade"])
        if (
            grade.revision != proposal.expected_revision
            or not proposal.previous
            or grade.value != proposal.previous.value
            or grade.scale != proposal.previous.scale
        ):
            raise ApiProblem(409, "revision_conflict")


def enqueue(
    db: Connection,
    actor: Principal,
    lab: UUID,
    rubric: UUID,
    attempts: tuple[UUID, ...],
    *,
    preview_id: UUID | None = None,
    selected: tuple[UUID, ...] | None = None,
) -> api.Operation:
    operation = uuid4()
    kind: Literal["confirm", "preview"] = "confirm" if preview_id else "preview"
    if preview_id is None:
        db.execute(
            text("SELECT id FROM attempts WHERE id=ANY(:ids) ORDER BY id FOR SHARE"),
            {"ids": list(attempts)},
        ).all()
    job = Jobs(db).enqueue(
        JobRequest(schema_version="1.0", payload=StaffOperation(kind=kind, operation_id=operation))
    )
    db.execute(
        text("""
        INSERT INTO staff_recalculations
            (id,actor_id,job_id,rubric_id,engine_version,attempt_ids,preview_id,selected)
        VALUES (:id,:actor,:job,:rubric,:engine,:attempts,:preview,:selected)
    """),
        {
            "id": operation,
            "actor": actor.id,
            "job": job.id,
            "rubric": rubric,
            "engine": ENGINE_VERSION,
            "attempts": list(attempts),
            "preview": preview_id,
            "selected": list(selected) if selected else None,
        },
    )
    access.audit(db, actor, lab, kind + "Recalculation", operation, str(rubric))
    return progress(operation, job, len(attempts))
