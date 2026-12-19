"""K5 assignment policy, selected against the Moodle submission time on admission."""

from datetime import UTC, timedelta
from uuid import UUID

from sqlalchemy import Connection, RowMapping, text

from crat_contracts import staff
from crat_contracts.attempts import VersionRef
from crat_contracts.rest import PageQuery
from crat_scenario import parse_scenario
from crat_scenario.values import REF

from . import pa1
from .authorization import Principal
from .content import Content, Version
from .documents import Proportional, Rubric, WeightedCheck
from .pagination import Pagination, Position
from .rest import ApiProblem

_CURRENT = """
    SELECT b.instance_id,b.binding_id,b.lab_id,b.course_id,b.assignment_id,
           cur.created_at,history.changed_at,c.name,p.id,p.sha256,p.version_number,
           coalesce(history.mode,c.report_mode) AS mode,
           coalesce(history.criteria,c.public_criteria) AS criteria,
           coalesce(history.details,'{}') AS details,coalesce(history.revision,1) AS revision
    FROM lms_current_bindings cur
    JOIN assignment_bindings b USING(instance_id,binding_id,assignment_id)
    JOIN lms_checks c ON c.lab_id=b.lab_id AND c.check_version_id=b.check_version_id
    JOIN published_versions p ON p.id=b.check_version_id
    JOIN moodle_firmware_access f ON f.instance_id=b.instance_id AND f.course_id=b.course_id
        AND f.assignment_id=b.assignment_id AND f.staff_id=:actor
        AND f.checked_at>clock_timestamp()-interval '5 minutes'
    JOIN lms_teacher_links t ON t.id=f.link_id AND t.instance_id=f.instance_id
        AND t.staff_id=f.staff_id
    LEFT JOIN LATERAL (
        SELECT mode,criteria,details,revision,changed_at FROM assignment_policies
        WHERE instance_id=b.instance_id AND binding_id=b.binding_id
        ORDER BY revision DESC LIMIT 1
    ) history ON TRUE
"""


def _card(row: RowMapping) -> staff.AssignmentCard:
    return staff.AssignmentCard(
        schema_version="1.0",
        id=row["binding_id"],
        name=f"{row['name']} · задание {row['assignment_id']}",
        course=f"Moodle · {row['course_id']}",
        check=VersionRef(id=row["id"], version=row["version_number"], sha256=row["sha256"]),
        revision=row["revision"],
        report_mode=row["mode"],
    )


def assignments(
    db: Connection, actor: Principal, lab: UUID, query: PageQuery, secret: bytes
) -> staff.AssignmentPage:
    page = Pagination(secret, actor, "listAssignments", {"lab": str(lab)})
    point = page.after(query)
    rows = (
        db.execute(
            text(
                _CURRENT
                + """
        WHERE b.lab_id=:lab AND (CAST(:time AS timestamptz) IS NULL
                    OR (cur.created_at,b.binding_id)<(:time,:id))
        ORDER BY cur.created_at DESC,b.binding_id DESC LIMIT :limit FOR SHARE OF f,t,cur
    """
            ),
            {
                "actor": actor.id,
                "lab": lab,
                "limit": query.limit + 1,
                "time": point.created_at if point else None,
                "id": point.id if point else None,
            },
        )
        .mappings()
        .all()
    )
    chunk = page.page(
        query, rows, lambda r: Position(created_at=r["created_at"], id=r["binding_id"])
    )
    return staff.AssignmentPage(
        schema_version="1.0", items=tuple(map(_card, chunk.items)), next_cursor=chunk.next_cursor
    )


def lookup(db: Connection, actor: Principal, binding: UUID, *, lock: bool = False) -> RowMapping:
    params = {"id": binding, "actor": actor.id}
    select = _CURRENT + " WHERE b.binding_id=:id FOR SHARE OF f,t,cur"
    if lock:
        # Row locking serializes first edits and admissions, without modifying the binding.
        # Read again after waiting so another writer's policy revision is visible.
        db.execute(text(select + " FOR UPDATE OF b"), params).all()
    rows = db.execute(text(select), params).mappings().all()
    if len(rows) != 1:
        raise ApiProblem(404, "not_found")
    return rows[0]


def options(db: Connection, row: RowMapping) -> staff.AssignmentReportPolicy:
    content = Content(db)
    check = content.check_version(row["id"])
    rubric = Rubric.model_validate(content.version(check.rubric.id).document_jsonb)
    scenario = parse_scenario(content.version(check.scenario.id).source_yaml)
    criteria = tuple(staff.ReportCriterion(id=r.id, name=r.name) for r in rubric.criteria)
    # Only a timing referenced by an explicit proportional check may be made public.
    # Gates, hidden eligibility conditions, UART payloads and arbitrary IDs stay private.
    refs: dict[str, list[str]] = {}
    for rule in rubric.criteria:
        if not isinstance(rule, Proportional):
            continue
        for condition in rule.checks:
            expr = condition.condition if isinstance(condition, WeightedCheck) else condition
            encoded = expr if isinstance(expr, str) else expr.model_dump_json()
            for reference in REF.findall(encoded):
                ids = refs.setdefault(reference, [])
                if rule.id not in ids:
                    ids.append(rule.id)
    details = tuple(
        staff.ReportTiming(
            id=m.id,
            name="Время ответа UART · " + (m.name or m.id),
            criterion_ids=tuple(refs["metrics." + m.id]),
        )
        for m in scenario.model.metrics
        if m.function == "uart_line"
        and "metrics." + m.id in refs
        and check.rubric.sha256 != pa1.RUBRIC
    )
    changed = row["changed_at"]
    effective = (
        changed.astimezone(UTC).replace(microsecond=0) + timedelta(seconds=1) if changed else None
    )
    return staff.AssignmentReportPolicy(
        schema_version="1.0",
        criteria=criteria,
        details=details,
        effective_from=effective,
        policy=staff.ReportPolicy(
            schema_version="1.0",
            expected_revision=row["revision"],
            mode=row["mode"],
            visible_criteria=row["criteria"],
            visible_details=row["details"],
        ),
    )


def save(
    db: Connection, actor: Principal, row: RowMapping, body: staff.ReportPolicy
) -> staff.AssignmentCard:
    if body.expected_revision != row["revision"]:
        raise ApiProblem(409, "revision_conflict")
    choices = options(db, row)
    criteria = set(body.visible_criteria)
    allowed = {d.id for d in choices.details if criteria.intersection(d.criterion_ids)}
    if (
        len(criteria) != len(body.visible_criteria)
        or not criteria.issubset(c.id for c in choices.criteria)
        or len(set(body.visible_details)) != len(body.visible_details)
        or not allowed.issuperset(body.visible_details)
    ):
        raise ApiProblem(422, "validation_error")
    revision = row["revision"] + 1
    db.execute(
        text("""
        INSERT INTO assignment_policies
            (instance_id,binding_id,revision,actor_id,mode,criteria,details)
        VALUES(:instance,:binding,:revision,:actor,:mode,:criteria,:details)
    """),
        {
            "instance": row["instance_id"],
            "binding": row["binding_id"],
            "revision": revision,
            "actor": actor.id,
            "mode": body.mode,
            "criteria": list(body.visible_criteria),
            "details": list(body.visible_details),
        },
    )
    return _card(row).model_copy(update={"revision": revision, "report_mode": body.mode})


def unchanged(before: Version, after: Version) -> set[str]:
    """An old public ID must not authorize a new criterion under the same name."""
    old = Rubric.model_validate(before.document_jsonb)
    new = Rubric.model_validate(after.document_jsonb)
    if old.gate != new.gate:
        return set()
    criteria = {c.id: c for c in old.criteria}
    return {c.id for c in new.criteria if c == criteria.get(c.id)}


def freeze(db: Connection, attempt: UUID) -> None:
    """Use only changes from strictly earlier seconds, also for delayed Moodle deliveries."""
    db.execute(
        text("""
        INSERT INTO submission_policies(attempt_id,revision,mode,criteria,details)
        SELECT i.attempt_id,coalesce(history.revision,1),
               coalesce(history.mode,c.report_mode,'minimal'),
               coalesce(history.criteria,c.public_criteria,'{}'),coalesce(history.details,'{}')
        FROM submission_inputs i JOIN assignment_bindings b USING(instance_id,binding_id)
        LEFT JOIN lms_checks c ON c.lab_id=b.lab_id AND c.check_version_id=b.check_version_id
        LEFT JOIN LATERAL (
            SELECT mode,criteria,details,revision,changed_at FROM assignment_policies
            WHERE instance_id=b.instance_id AND binding_id=b.binding_id
              AND changed_at<date_trunc('second',i.submitted_at)
            ORDER BY revision DESC LIMIT 1
        ) history ON TRUE
        WHERE i.attempt_id=:id
    """),
        {"id": attempt},
    )
