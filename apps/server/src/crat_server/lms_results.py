"""Approved public grades. Serialize approval and delivery on the same attempt row."""

from decimal import Decimal
from uuid import UUID, uuid4

from sqlalchemy import Connection, text

from crat_contracts.attempts import GradeRevision, GradeScale
from crat_contracts.moodle import (
    AttemptAddress,
    ConflictObservation,
    DeliveryState,
    GradeAcknowledgement,
    GradeConflict,
    MoodleSubmission,
    StudentReport,
)

from .rest import ApiProblem


def pending_conflict(db: Connection, attempt_id: UUID) -> tuple[UUID, GradeConflict] | None:
    row = (
        db.execute(
            text("""
        SELECT r.conflict_id,r.conflict FROM lms_results r
        WHERE r.attempt_id=:id AND r.conflict_id IS NOT NULL
        AND NOT EXISTS (SELECT 1 FROM lms_results s WHERE s.resolution_id=r.conflict_id)
    """),
            {"id": attempt_id},
        )
        .mappings()
        .one_or_none()
    )
    if row is None:
        return None
    return row["conflict_id"], GradeConflict.model_validate(row["conflict"])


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
    blocked = pending_conflict(db, attempt_id)
    if blocked:
        scale = blocked[1].current_scale
    if resolution_id != (blocked[0] if blocked else None):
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


def read_report(
    db: Connection,
    instance: UUID,
    attempt_id: UUID,
    course_id: str,
    assignment_id: str,
    student_id: str,
) -> StudentReport:
    report = db.scalar(
        text("""
        SELECT r.report FROM submission_inputs i JOIN attempts a ON a.id=i.attempt_id
        JOIN lms_results r ON r.attempt_id=a.id AND r.revision=(a.grade->>'revision')::bigint
        WHERE a.id=:id AND a.status='COMPLETED' AND i.instance_id=:instance
        AND i.assignment_id=:assignment AND i.student_id=:student
        AND i.metadata->>'course_id'=:course
    """),
        {
            "id": attempt_id,
            "instance": instance,
            "assignment": assignment_id,
            "student": student_id,
            "course": course_id,
        },
    )
    if report is None:
        raise ApiProblem(404, "not_found")
    return StudentReport.model_validate(report)


def observe(
    db: Connection, instance: UUID, attempt_id: UUID, body: ConflictObservation
) -> DeliveryState:
    """Compare-and-swap one pending Moodle observation, even on the same grade revision."""
    params: dict[str, object] = {
        "instance": instance,
        "id": attempt_id,
        "previous": body.previous_conflict_id,
    }
    state = db.execute(
        text("""
        SELECT a.grade,i.metadata FROM attempts a JOIN submission_inputs i ON i.attempt_id=a.id
        WHERE a.id=:id AND i.instance_id=:instance FOR UPDATE OF a
    """),
        params,
    ).one_or_none()
    if not state or body.address != AttemptAddress.from_submission(
        MoodleSubmission.model_validate(state.metadata)
    ):
        raise ApiProblem(404, "not_found")
    pending = pending_conflict(db, attempt_id)
    if not pending:
        raise ApiProblem(409, "revision_conflict")
    fresh = GradeConflict.model_validate(body.model_dump(exclude={"previous_conflict_id"}))
    if pending[0] != body.previous_conflict_id:
        if pending[1] == fresh and db.scalar(
            text("""
            SELECT 1 FROM replaced_grade_conflicts
            WHERE id=:previous AND attempt_id=:id AND replacement=:replacement
        """),
            params | {"replacement": pending[0]},
        ):
            return delivery(db, instance, attempt_id, fresh)
        raise ApiProblem(409, "revision_conflict")
    if GradeRevision.model_validate(state.grade) != body.grade:
        raise ApiProblem(409, "revision_conflict")
    if pending[1] != fresh:
        params.update(
            {
                "replacement": uuid4(),
                "revision": body.grade.revision,
                "old": pending[1].model_dump_json(),
                "new": fresh.model_dump_json(),
            }
        )
        db.execute(
            text("""
            INSERT INTO replaced_grade_conflicts(id,attempt_id,conflict,replacement)
            VALUES(:previous,:id,CAST(:old AS jsonb),:replacement)
        """),
            params,
        )
        db.execute(text("DELETE FROM moodle_grade_approvals WHERE attempt_id=:id"), params)
        db.execute(
            text("""
            UPDATE lms_results SET conflict_id=NULL,conflict=NULL
            WHERE attempt_id=:id AND conflict_id=:previous
        """),
            params,
        )
        db.execute(
            text("""
            UPDATE lms_results SET conflict_id=:replacement,conflict=CAST(:new AS jsonb)
            WHERE attempt_id=:id AND revision=:revision
        """),
            params,
        )
    return delivery(db, instance, attempt_id, fresh)


def delivery(
    db: Connection, instance: UUID, attempt_id: UUID, request: GradeAcknowledgement
) -> DeliveryState:
    params = {"id": attempt_id, "instance": instance, "revision": request.grade.revision}
    state = (
        db.execute(
            text("""
        SELECT i.metadata, a.grade FROM attempts a JOIN submission_inputs i ON a.id=i.attempt_id
        WHERE a.id=:id AND i.instance_id=:instance FOR UPDATE OF a
    """),
            params,
        )
        .mappings()
        .one_or_none()
    )
    if state is None or request.address != AttemptAddress.from_submission(
        MoodleSubmission.model_validate(state["metadata"])
    ):
        raise ApiProblem(404, "not_found")
    stored = (
        db.execute(
            text("""
        SELECT grade, conflict_id FROM lms_results WHERE attempt_id=:id AND revision=:revision
    """),
            params,
        )
        .mappings()
        .one_or_none()
    )
    if not stored or GradeRevision.model_validate(stored["grade"]) != request.grade:
        raise ApiProblem(409, "revision_conflict")
    acknowledged = int(
        db.scalar(
            text("""
        SELECT coalesce(max(revision),0) FROM lms_results
        WHERE attempt_id=:id AND acknowledged_at IS NOT NULL
    """),
            params,
        )
        or 0
    )
    pending = pending_conflict(db, attempt_id)
    conflict_id = pending[0] if pending else None
    if isinstance(request, GradeConflict):
        # Moodle can be edited *after* our most recent grade was acknowledged.
        # Accept that conflict, but never reopen a superseded revision.
        if request.grade.revision < acknowledged or (
            (pending and pending[1] != request) or (not pending and stored["conflict_id"])
        ):
            raise ApiProblem(409, "revision_conflict")
        if not pending:
            conflict_id = uuid4()
            db.execute(
                text("""
                UPDATE lms_results SET conflict_id=:conflict_id,conflict=CAST(:body AS jsonb)
                WHERE attempt_id=:id AND revision=:revision
            """),
                params | {"conflict_id": conflict_id, "body": request.model_dump_json()},
            )
    elif request.grade.revision > acknowledged:
        if pending:
            raise ApiProblem(409, "delivery_blocked")
        db.execute(
            text("""
            UPDATE lms_results SET acknowledged_at=clock_timestamp()
            WHERE attempt_id=:id AND revision=:revision
        """),
            params,
        )
        acknowledged = request.grade.revision
    return DeliveryState(
        schema_version="1.0",
        attempt_id=attempt_id,
        current_revision=GradeRevision.model_validate(state["grade"]).revision,
        acknowledged_revision=acknowledged,
        conflict_id=conflict_id,
    )
