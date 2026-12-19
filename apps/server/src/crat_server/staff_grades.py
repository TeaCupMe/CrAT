"""One teacher, one Moodle decision, one approved conflict revision."""

from datetime import UTC
from decimal import Decimal
from uuid import UUID

from sqlalchemy import Connection, text

from crat_contracts import api, moodle, staff
from crat_contracts.attempts import Grade, GradeRevision

from . import lms_catalog, lms_results
from .attempts import load_attempt
from .authorization import Principal
from .content import Content
from .grading import Evaluation, evaluate
from .rest import ApiProblem
from .saved_source import saved_source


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
        FOR SHARE OF m FOR UPDATE OF a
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
    action: moodle.GradeAction = "manual"
    if isinstance(body, moodle.ResolutionApproval):
        action = body.action
    elif conflict.reason != "manual_change":
        raise ApiProblem(409, "revision_conflict")
    if current.revision != body.expected_revision or lms_results.pending_conflict(
        db, body.attempt_id
    ) != (body.conflict_id, conflict):
        raise ApiProblem(409, "revision_conflict")
    _validate(db, body.attempt_id, conflict, current, action, body.grade)
    db.execute(
        text("""
        INSERT INTO moodle_grade_approvals
           (instance_id,staff_id,course_id,assignment_id,attempt_id,conflict_id,revision,grade,action)
        VALUES (:instance,:staff,:course_id,:assignment_id,:id,:conflict,:revision,
                CAST(:grade AS jsonb),:action)
        ON CONFLICT (staff_id,attempt_id) DO UPDATE SET
         conflict_id=EXCLUDED.conflict_id,revision=EXCLUDED.revision,grade=EXCLUDED.grade,action=EXCLUDED.action,
         expires_at=clock_timestamp()+interval '60 seconds'
    """),
        params | {"staff": row["staff_id"], "action": action},
    )


def _same(left: Grade | None, right: Grade) -> bool:
    return bool(
        left
        and Decimal(left.value) == Decimal(right.value)
        and Decimal(left.scale.maximum) == Decimal(right.scale.maximum)
    )


def _automatic(
    db: Connection, attempt: UUID, current: GradeRevision, conflict: moodle.GradeConflict
) -> tuple[Grade | None, int | None]:
    if current != conflict.grade:
        return None, None
    # A scale conversion can itself be rescaled. Follow it back to the original
    # official calculation, never multiply an already rounded LMS value.
    source = db.execute(
        text("""
        SELECT d.action,d.source_revision FROM grade_decisions d
        WHERE d.attempt_id=:id AND d.revision=:revision
    """),
        {"id": attempt, "revision": current.revision},
    ).one_or_none()
    if source and source.action != "rescale_auto":
        return None, None
    revision = source.source_revision if source else current.revision
    submission = load_attempt(db, attempt)
    try:
        run, analysis, original = saved_source(db, submission)
        content = Content(db)
        check = content.check_version(submission.submission.check_version_id)
        if revision == 1:
            result = original
            rubric = content.version(check.rubric.id)
        else:
            proposal = db.execute(
                text("""
                SELECT p.evaluation,p.run_id,o.rubric_id FROM confirmed_recalculations c
                JOIN recalculation_rows p USING(attempt_id,evaluation_id)
                JOIN staff_recalculations o ON o.id=c.operation_id
                WHERE c.attempt_id=:id AND c.revision=:revision
            """),
                {"id": attempt, "revision": revision},
            ).one_or_none()
            if not proposal or proposal.run_id != run:
                return None, None
            result = Evaluation.model_validate(proposal.evaluation)
            rubric = content.version(proposal.rubric_id)
        if (
            not result.grade
            or result.inputs.rubric_sha256 != rubric.sha256
            or result.inputs.analysis_sha256 != original.inputs.analysis_sha256
        ):
            return None, None
        target = evaluate(
            analysis,
            rubric.source_yaml,
            scale=conflict.current_scale,
            engine_version=result.inputs.engine_version,
        )
        if not target.grade or (
            target.earned,
            target.maximum,
            target.criteria,
            target.inputs.algorithms,
        ) != (result.earned, result.maximum, result.criteria, result.inputs.algorithms):
            return None, None
        return target.grade, revision
    except (KeyError, ValueError, OverflowError):
        return None, None


def view(db: Connection, actor: Principal, attempt: UUID) -> staff.GradeConflictView:
    current = db.scalar(text("SELECT grade FROM attempts WHERE id=:id FOR SHARE"), {"id": attempt})
    pending = lms_results.pending_conflict(db, attempt)
    if not pending or not current:
        raise ApiProblem(404, "not_found")
    cid, conflict = pending
    grade = GradeRevision.model_validate(current)
    automatic, _ = _automatic(db, attempt, grade, conflict)
    approval = db.execute(
        text("""
        SELECT grade,action,expires_at FROM moodle_grade_approvals
        WHERE staff_id=:actor AND attempt_id=:id AND conflict_id=:conflict
              AND revision=:revision AND expires_at>clock_timestamp()
    """),
        {"actor": actor.id, "id": attempt, "conflict": cid, "revision": grade.revision},
    ).one_or_none()
    return staff.GradeConflictView(
        schema_version="1.0",
        conflict_id=cid,
        reason=conflict.reason,
        disputed_grade=conflict.grade,
        current_grade=grade,
        observed=conflict.observed,
        current_scale=conflict.current_scale,
        automatic_proposal=automatic,
        approved_grade=approval.grade if approval else None,
        approved_action=approval.action if approval else None,
        approval_expires_at=approval.expires_at.astimezone(UTC) if approval else None,
    )


def _validate(
    db: Connection,
    attempt: UUID,
    conflict: moodle.GradeConflict,
    current: GradeRevision,
    action: moodle.GradeAction,
    grade: Grade,
) -> int | None:
    if (
        Decimal(grade.scale.maximum) != Decimal(conflict.current_scale.maximum)
        or len(grade.value.partition(".")[2]) > 5
        or current != conflict.grade
    ):
        raise ApiProblem(409, "revision_conflict")
    if action == "accept_moodle" and not _same(conflict.observed, grade):
        raise ApiProblem(409, "revision_conflict")
    if action == "rescale_auto":
        automatic, source = _automatic(db, attempt, current, conflict)
        if not _same(automatic, grade):
            raise ApiProblem(409, "revision_conflict")
        return source
    return None


def resolve(
    db: Connection,
    actor: Principal,
    attempt_id: UUID,
    body: api.ManualGrade | staff.GradeResolution,
) -> GradeRevision:
    if "\x00" in body.reason:
        raise ApiProblem(422, "validation_error")
    params = {"staff": actor.id, "id": attempt_id}
    current = db.scalar(text("SELECT grade FROM attempts WHERE id=:id FOR UPDATE"), params)
    pending = lms_results.pending_conflict(db, attempt_id)
    if not current or current["revision"] != body.expected_revision:
        raise ApiProblem(409, "revision_conflict")
    if not pending:
        raise ApiProblem(403, "forbidden")
    cid, conflict = pending
    if isinstance(body, staff.GradeResolution):
        if cid != body.conflict_id:
            raise ApiProblem(409, "revision_conflict")
        action = body.action
        grade = body.grade
    else:
        if conflict.reason != "manual_change":
            raise ApiProblem(403, "forbidden")
        action = "manual"
        grade = Grade(value=body.value, scale=body.scale)
    source = _validate(
        db, attempt_id, conflict, GradeRevision.model_validate(current), action, grade
    )
    approved = db.scalar(
        text("""
        DELETE FROM moodle_grade_approvals
        WHERE staff_id=:staff AND attempt_id=:id AND revision=:revision
            AND conflict_id=:cid AND action=:action AND expires_at>clock_timestamp()
        RETURNING grade
    """),
        params | {"cid": cid, "revision": body.expected_revision, "action": action},
    )
    if not approved or not _same(Grade.model_validate(approved), grade):
        raise ApiProblem(403, "forbidden")
    revision = GradeRevision(
        revision=body.expected_revision + 1, value=grade.value, scale=conflict.current_scale
    )
    if source:
        # Retain the same public projection, including any U5 restrictions.
        snapshot = db.scalar(
            text("""
            SELECT report FROM lms_results WHERE attempt_id=:id AND revision=:source
        """),
            params | {"source": source},
        )
        report = moodle.StudentReport.model_validate(snapshot).model_copy(
            update={"revision": revision.revision}
        )
    else:
        report = moodle.StudentReport(
            schema_version="1.0", attempt_id=attempt_id, revision=revision.revision, mode="minimal"
        )
    lms_results.save_result(
        db, attempt_id, revision, report, "Оценка подтверждена преподавателем.", resolution_id=cid
    )
    db.execute(
        text("""
        INSERT INTO grade_decisions
            (attempt_id,revision,actor_id,conflict_id,action,reason,source_revision)
        VALUES(:id,:revision,:staff,:cid,:action,:reason,:source)
    """),
        params
        | {
            "revision": revision.revision,
            "cid": cid,
            "action": action,
            "reason": body.reason,
            "source": source,
        },
    )
    db.execute(text("DELETE FROM moodle_grade_approvals WHERE attempt_id=:id"), params)
    return revision
