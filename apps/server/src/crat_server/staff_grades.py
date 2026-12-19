"""One teacher, one Moodle decision, one approved conflict revision."""

from decimal import Decimal
from uuid import UUID

from sqlalchemy import Connection, text

from crat_contracts import api, moodle
from crat_contracts.attempts import Grade, GradeRevision

from . import lms_catalog, lms_results
from .authorization import Principal
from .rest import ApiProblem


def revoke(db: Connection, instance: UUID, body: moodle.AccessRevocation) -> None:
    # Role definition changes can affect many users. The scope never spans instances.
    db.execute(
        text("""
        DELETE FROM moodle_firmware_access f WHERE instance_id=:instance
          AND (CAST(:teacher AS text) IS NULL OR EXISTS (
            SELECT FROM lms_teacher_links t WHERE t.instance_id=f.instance_id
            AND t.id=f.link_id AND t.teacher_id=:teacher))
    """),
        {"instance": instance, "teacher": body.teacher_id},
    )


def approve(db: Connection, instance: UUID, body: moodle.GradeApproval) -> None:
    access = body.access
    lms_catalog.catalog(db, instance, access)
    params = access.model_dump() | {
        "instance": instance,
        "id": body.attempt_id,
        "conflict": body.conflict_id,
        "revision": body.expected_revision,
        "grade": body.grade.model_dump_json(),
    }
    row = (
        db.execute(
            text("""
        SELECT f.staff_id,r.conflict,a.grade FROM attempts a
        JOIN submission_inputs i ON i.attempt_id=a.id
        JOIN assignment_bindings b USING(instance_id,binding_id)
        JOIN moodle_firmware_access f ON f.instance_id=b.instance_id
            AND f.course_id=b.course_id AND f.assignment_id=b.assignment_id
        JOIN lab_members m ON m.staff_id=f.staff_id AND m.lab_id=b.lab_id
        JOIN lms_results r ON r.attempt_id=a.id
        WHERE a.id=:id AND b.instance_id=:instance AND b.course_id=:course_id
          AND b.assignment_id=:assignment_id AND f.link_id=:link_id AND 'teacher'=ANY(m.roles)
          AND r.conflict_id=:conflict AND NOT EXISTS(
            SELECT FROM lms_results s WHERE s.resolution_id=r.conflict_id)
        FOR UPDATE OF a
    """),
            params,
        )
        .mappings()
        .one_or_none()
    )
    if not row:
        raise ApiProblem(403, "forbidden")
    current = GradeRevision.model_validate(row["grade"])
    conflict = moodle.GradeConflict.model_validate(row["conflict"])
    if (
        body.expected_revision != current.revision
        or Decimal(body.grade.scale.maximum) != Decimal(conflict.current_scale.maximum)
        or conflict.reason != "manual_change"
        or len(body.grade.value.partition(".")[2]) > 5
    ):
        raise ApiProblem(409, "revision_conflict")
    db.execute(
        text("""
        INSERT INTO moodle_grade_approvals
           (instance_id,staff_id,course_id,assignment_id,attempt_id,conflict_id,revision,grade)
        VALUES (:instance,:staff,:course_id,:assignment_id,:id,:conflict,:revision,
                CAST(:grade AS jsonb))
        ON CONFLICT (staff_id,attempt_id) DO UPDATE SET
         conflict_id=EXCLUDED.conflict_id,revision=EXCLUDED.revision,grade=EXCLUDED.grade,
         expires_at=clock_timestamp()+interval '60 seconds'
    """),
        params | {"staff": row["staff_id"]},
    )


def resolve(
    db: Connection, actor: Principal, attempt_id: UUID, body: api.ManualGrade
) -> GradeRevision:
    params = {"staff": actor.id, "id": attempt_id}
    current = db.scalar(text("SELECT grade FROM attempts WHERE id=:id FOR UPDATE"), params)
    if not current or current["revision"] != body.expected_revision:
        raise ApiProblem(409, "revision_conflict")
    # Consume under the same lock and transaction as publication and audit. Rollback
    # restores the grant after a failed command, but never extends its expiry.
    approval = (
        db.execute(
            text("""
        DELETE FROM moodle_grade_approvals
        WHERE staff_id=:staff AND attempt_id=:id AND revision=:revision
            AND expires_at>clock_timestamp()
        RETURNING conflict_id,grade
    """),
            params | {"revision": body.expected_revision},
        )
        .mappings()
        .one_or_none()
    )
    if not approval:
        raise ApiProblem(403, "forbidden")
    grade = Grade.model_validate(approval["grade"])
    if Decimal(grade.value) != Decimal(body.value) or Decimal(grade.scale.maximum) != Decimal(
        body.scale.maximum
    ):
        raise ApiProblem(403, "forbidden")
    revision = GradeRevision(
        revision=body.expected_revision + 1, value=grade.value, scale=grade.scale
    )
    report = moodle.StudentReport(
        schema_version="1.0", attempt_id=attempt_id, revision=revision.revision, mode="minimal"
    )
    lms_results.save_result(
        db,
        attempt_id,
        revision,
        report,
        "Оценка подтверждена преподавателем.",
        resolution_id=approval["conflict_id"],
    )
    return revision
