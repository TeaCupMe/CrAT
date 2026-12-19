"""K5 projections for a teacher with a recent Moodle decision on this assignment."""

from typing import Annotated
from uuid import UUID, uuid5

from pydantic import Field
from sqlalchemy import Connection, RowMapping, text

from crat_contracts import api, staff
from crat_contracts.attempts import AttemptStatus, GradeRevision
from crat_contracts.rest import PageQuery
from crat_contracts.runs import Run

from .attempts import load_attempt
from .authorization import Principal
from .content import Content
from .grading import Evaluation
from .pagination import Pagination, Position
from .report_policy import unchanged
from .rest import ApiProblem


class AttemptQuery(PageQuery):
    assignment_id: UUID | None = None
    status: AttemptStatus | None = None
    search: Annotated[str, Field(min_length=1, max_length=512)] | None = None


# Apply the same scope before pagination and on every direct lookup, including reports.
_ACCESS = """
    FROM submission_inputs i JOIN assignment_bindings b USING(instance_id,binding_id)
    JOIN moodle_firmware_access f ON f.instance_id=b.instance_id AND f.course_id=b.course_id
          AND f.assignment_id=b.assignment_id AND f.staff_id=:staff
          AND f.checked_at>clock_timestamp()-interval '5 minutes'
    JOIN lms_teacher_links t ON t.id=f.link_id AND t.instance_id=f.instance_id
          AND t.staff_id=f.staff_id
"""


def scope(db: Connection, actor: Principal, attempt_id: UUID) -> UUID:
    lab = db.scalar(
        text("SELECT b.lab_id " + _ACCESS + " WHERE i.attempt_id=:id FOR SHARE OF f,t"),
        {"id": attempt_id, "staff": actor.id},
    )
    if not lab:
        raise ApiProblem(404, "not_found")
    return lab


def assignment_scope(db: Connection, actor: Principal, ids: tuple[UUID, ...]) -> UUID:
    """All attempts must be authorized and belong to the same Moodle assignment."""
    if not 1 <= len(ids) <= 100 or len(set(ids)) != len(ids):
        raise ApiProblem(422, "validation_error")
    rows = db.execute(
        text(
            "SELECT b.lab_id,b.instance_id,b.course_id,b.assignment_id "
            + _ACCESS
            + " WHERE i.attempt_id=ANY(:ids) FOR SHARE OF f,t"
        ),
        {"ids": list(ids), "staff": actor.id},
    ).all()
    if len(rows) != len(ids) or any(not r.lab_id for r in rows):
        raise ApiProblem(404, "not_found")
    if len(set(rows)) != 1:
        raise ApiProblem(422, "validation_error")
    return rows[0].lab_id


def attempts(
    db: Connection, actor: Principal, lab: UUID, query: AttemptQuery, secret: bytes
) -> staff.AttemptPage:
    search = (query.search or "").strip()
    if "\x00" in search:
        raise ApiProblem(422, "validation_error")
    filters = {
        "lab": str(lab),
        "assignment": str(query.assignment_id),
        "status": str(query.status),
        "search": search,
    }
    page = Pagination(secret, actor, "listAttempts", filters)
    after = page.after(query)
    rows = (
        db.execute(
            text(
                """
        SELECT i.attempt_id,i.student_id,i.submitted_at,i.binding_id,b.check_version_id,
               i.metadata->>'attempt_number' AS number,a.status,a.grade,a.feedback,
               v.attempt_id IS NOT NULL AS demo,
               EXISTS(SELECT FROM lms_results r WHERE r.attempt_id=a.id
                 AND r.conflict_id IS NOT NULL AND NOT EXISTS(
                   SELECT FROM lms_results s WHERE s.resolution_id=r.conflict_id
                 )) AS blocked
        """
                + _ACCESS
                + """
        JOIN attempts a ON a.id=i.attempt_id LEFT JOIN virtual_runs v ON v.attempt_id=a.id
        WHERE b.lab_id=:lab
          AND (CAST(:assignment AS uuid) IS NULL OR i.binding_id=:assignment)
          AND (CAST(:status AS text) IS NULL OR a.status=:status)
          AND strpos(lower(concat_ws(' ',i.student_id,i.assignment_id,i.external_attempt_id,
                     i.attempt_id,b.course_id)),lower(:search))>0
          AND (CAST(:time AS timestamptz) IS NULL OR (i.submitted_at,i.attempt_id)<(:time,:id))
        ORDER BY i.submitted_at DESC,i.attempt_id DESC LIMIT :limit FOR SHARE OF f,t
    """
            ),
            {
                "staff": actor.id,
                "lab": lab,
                "assignment": query.assignment_id,
                "status": query.status,
                "search": search,
                "id": after.id if after else None,
                "time": after.created_at if after else None,
                "limit": query.limit + 1,
            },
        )
        .mappings()
        .all()
    )
    chunk = page.page(
        query, rows, lambda r: Position(created_at=r["submitted_at"], id=r["attempt_id"])
    )
    return staff.AttemptPage(
        schema_version="1.0",
        next_cursor=chunk.next_cursor,
        items=tuple(
            staff.AttemptRow(
                schema_version="1.0",
                id=r["attempt_id"],
                assignment_id=r["binding_id"],
                student="Moodle · " + r["student_id"],
                group="—",
                status=r["status"],
                grade=r["grade"],
                submitted_at=r["submitted_at"],
                attempt_number=int(r["number"]),
                check_version_id=r["check_version_id"],
                bench_name="Виртуальный стенд" if r["demo"] else None,
                problem="Конфликт оценки Moodle"
                if r["blocked"]
                else r["feedback"]
                if not r["grade"]
                else None,
            )
            for r in chunk.items
        ),
    )


def detail(db: Connection, attempt_id: UUID) -> api.StaffAttempt:
    params = {"id": attempt_id}
    db.execute(text("SELECT id FROM attempts WHERE id=:id FOR SHARE"), params)
    attempt = load_attempt(db, attempt_id)
    runs = db.execute(
        text("""
        SELECT assignment->'run' AS run,status FROM runner_runs WHERE attempt_id=:id ORDER BY number
    """),
        params,
    )
    grades = db.scalars(
        text("SELECT grade FROM lms_results WHERE attempt_id=:id ORDER BY revision"), params
    )
    return api.StaffAttempt(
        schema_version="1.0",
        attempt=attempt,
        check=Content(db).check_version(attempt.submission.check_version_id),
        runs=tuple(Run.model_validate(row.run | {"status": row.status}) for row in runs),
        grades=tuple(GradeRevision.model_validate(g) for g in grades),
    )


def report_state(db: Connection, attempt_id: UUID) -> RowMapping:
    row = (
        db.execute(
            text("""
         SELECT a.grade, a.feedback, r.acknowledged_at, r.report,
             EXISTS(SELECT FROM lms_results c WHERE c.attempt_id=a.id
               AND c.conflict_id IS NOT NULL AND NOT EXISTS(
                 SELECT FROM lms_results s WHERE s.resolution_id=c.conflict_id
               )) AS blocked,
             s.criteria AS allowed, x.rubric_id, coalesce(x.evaluation_id,e.id) AS evaluation_id,
             coalesce(x.run_id,e.run_id) AS run_id,
             coalesce(x.evaluation,e.evaluation,v.evaluation) AS evaluation
         FROM attempts a JOIN lms_results r ON r.attempt_id=a.id
           AND r.revision=(a.grade->>'revision')::bigint
         LEFT JOIN submission_policies s ON s.attempt_id=a.id
         LEFT JOIN virtual_runs v ON v.attempt_id=a.id
         LEFT JOIN LATERAL (
             SELECT id,run_id,evaluation FROM evaluations WHERE attempt_id=a.id
             ORDER BY revision DESC LIMIT 1
         ) e ON true
         LEFT JOIN LATERAL (
             SELECT p.evaluation_id,p.evaluation,p.run_id,o.rubric_id
             FROM confirmed_recalculations g
             JOIN staff_recalculations o ON o.id=g.operation_id
             JOIN recalculation_rows p USING(evaluation_id,attempt_id)
             WHERE g.attempt_id=a.id ORDER BY g.revision DESC LIMIT 1
         ) x ON true
         WHERE a.id=:id AND a.status='COMPLETED'
    """),
            {"id": attempt_id},
        )
        .mappings()
        .one_or_none()
    )
    if not row or not row["evaluation"]:
        raise ApiProblem(404, "not_found")
    return row


def report(db: Connection, attempt_id: UUID) -> staff.StaffReport:
    row = report_state(db, attempt_id)
    evaluation = Evaluation.model_validate(row["evaluation"])
    public = {item["name"] for item in row["report"].get("criteria", [])}
    allowed: set[str] = set(row["allowed"] or ())
    if row["rubric_id"] and allowed:
        content = Content(db)
        check = content.check_version(load_attempt(db, attempt_id).submission.check_version_id)
        allowed.intersection_update(
            unchanged(content.version(check.rubric.id), content.version(row["rubric_id"]))
        )
    return staff.StaffReport(
        schema_version="1.0",
        attempt_id=attempt_id,
        grade=row["grade"],
        # virtual_runs uses attempt_id as the sole primary key. Namespace both virtual projections.
        run_id=row["run_id"] or uuid5(attempt_id, "virtual-run"),
        evaluation_id=row["evaluation_id"] or uuid5(attempt_id, "virtual-evaluation"),
        feedback=row["feedback"] or "Проверка завершена",
        delivery="blocked"
        if row["blocked"]
        else "confirmed"
        if row["acknowledged_at"]
        else "pending",
        criteria=tuple(
            staff.CriterionScore(
                id=c.id,
                name=c.name,
                earned=format(c.earned, "f"),
                maximum=format(c.maximum, "f"),
                explanation=c.reason or "Выполнено",
                visible=c.applicable and c.id in allowed and c.name in public,
            )
            for c in evaluation.criteria
        ),
    )
