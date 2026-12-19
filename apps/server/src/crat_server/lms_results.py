"""Approved public grades. Serialize approval and delivery on the same attempt row."""

from decimal import Decimal
from uuid import UUID

from sqlalchemy import Connection, text

from crat_contracts.attempts import GradeRevision, GradeScale
from crat_contracts.moodle import GradeConflict, StudentReport

from .rest import ApiProblem


def save_result(
    db: Connection,
    attempt_id: UUID,
    grade: GradeRevision,
    report: StudentReport,
    feedback: str | None = None,
    *,
    resolution_id: UUID | None = None,
) -> None:
    """Trusted grading only. Store a filtered public report and advance the grade atomically."""
    if report.attempt_id != attempt_id or report.revision != grade.revision:
        raise ApiProblem(409, "revision_conflict")
    if feedback is not None and not feedback.strip():
        raise ValueError("Empty public feedback")
    state = (
        db.execute(
            text("""
        SELECT a.status, a.grade, i.metadata->'scale' AS scale
        FROM attempts a JOIN submission_inputs i ON a.id=i.attempt_id
        WHERE a.id=:id FOR UPDATE OF a
    """),
            {"id": attempt_id},
        )
        .mappings()
        .one()
    )
    query = text("""
        SELECT * FROM lms_results WHERE attempt_id=:id AND revision=:revision
    """)
    params = {"id": attempt_id, "revision": grade.revision}
    existing = db.execute(query, params).mappings().one_or_none()
    if existing:
        if (
            GradeRevision.model_validate(existing["grade"]) == grade
            and StudentReport.model_validate(existing["report"]) == report
            and existing["feedback"] == feedback
            and existing["resolution_id"] == resolution_id
        ):
            return
        raise ApiProblem(409, "revision_conflict")
    current = GradeRevision.model_validate(state["grade"]) if state["grade"] else None
    if state["status"] not in ("QUEUED", "RUNNING", "EVALUATING", "COMPLETED"):
        raise ApiProblem(409, "invalid_transition")
    if grade.revision != (current.revision if current else 0) + 1:
        raise ApiProblem(409, "revision_conflict")
    scale = current.scale if current else GradeScale.model_validate(state["scale"])
    blocked = None
    if current:
        prior = db.execute(query, {"id": attempt_id, "revision": current.revision}).mappings().one()
        blocked = prior["conflict_id"]
        if blocked:
            scale = GradeConflict.model_validate(prior["conflict"]).current_scale
    if resolution_id != blocked:
        raise ApiProblem(409, "delivery_blocked")
    if Decimal(grade.scale.maximum) != Decimal(scale.maximum):
        raise ApiProblem(409, "scale_mismatch")
    values = params | {
        "grade": grade.model_dump_json(),
        "report": report.model_dump_json(),
        "feedback": feedback,
        "resolution": resolution_id,
    }
    db.execute(
        text("""
        INSERT INTO lms_results (attempt_id, revision, grade, report, feedback, resolution_id)
        VALUES (:id,:revision,CAST(:grade AS jsonb),CAST(:report AS jsonb),:feedback,:resolution)
    """),
        values,
    )
    db.execute(
        text("""
        UPDATE attempts SET status='COMPLETED', grade=CAST(:grade AS jsonb), feedback=:feedback
        WHERE id=:id
    """),
        values,
    )
