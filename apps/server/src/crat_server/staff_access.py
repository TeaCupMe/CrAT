"""K5 routes backed by PostgreSQL, independent from the UI demonstration fixtures."""

import os
import secrets
from functools import cache
from typing import Annotated
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, Query, Request, Response
from sqlalchemy import Connection, text

from crat_contracts import api, staff
from crat_contracts.api import DIGEST_HEADER
from crat_contracts.attempts import GradeRevision
from crat_contracts.rest import API_PREFIX, ErrorResponse, PageQuery

from . import report_policy, staff_grades, staff_journal
from .artifacts import Artifacts, IntegrityError, configured_files
from .attempts import load_attempt
from .authorization import Principal
from .idempotency import command_key, execute_once
from .lms_catalog import issue_code
from .pagination import Pagination, Position
from .rest import ApiProblem
from .sessions import authenticate, current, staff_engine, transition


def private_response(response: Response) -> None:
    response.headers["Cache-Control"] = "no-store"


router = APIRouter(
    prefix=API_PREFIX + "/staff",
    dependencies=[Depends(private_response)],
    responses={422: {"model": ErrorResponse}},
)


@router.get("/session", operation_id="getSession")
def session(request: Request, response: Response) -> staff.StaffSession:
    with staff_engine().begin() as db:
        return current(db, request, response)


@router.post("/session", operation_id="loginStaff")
def login(request: Request, response: Response, body: staff.Login) -> staff.StaffSession:
    return transition(request, response, body)


@router.post("/logout", operation_id="logoutStaff")
def logout(request: Request, response: Response) -> staff.StaffSession:
    return transition(request, response, None)


PERMISSIONS: dict[staff.Role, set[staff.Permission]] = {
    "teacher": {
        "read_attempts",
        "grade",
        "download_firmware",
        "edit_scenarios",
        "edit_rubrics",
        "publish_checks",
        "test_run",
    },
    "engineer": {"manage_benches", "edit_scenarios", "test_run", "read_logs"},
    "admin": {
        "manage_benches",
        "edit_scenarios",
        "edit_rubrics",
        "publish_checks",
        "test_run",
        "manage_members",
        "read_logs",
    },
}


def permissions(roles: tuple[staff.Role, ...]) -> tuple[staff.Permission, ...]:
    return tuple(sorted({p for role in roles for p in PERMISSIONS[role]}))


def require(db: Connection, actor: Principal, lab: UUID, permission: staff.Permission) -> None:
    if actor.audience != "staff":
        raise ApiProblem(403, "forbidden")
    roles = db.scalar(
        text("""
        SELECT roles FROM lab_members WHERE lab_id=:lab AND staff_id=:actor
        FOR SHARE
    """),
        {"lab": lab, "actor": actor.id},
    )
    if not roles:
        raise ApiProblem(404, "not_found")
    if permission not in permissions(roles):
        raise ApiProblem(403, "forbidden")


@cache
def cursor_secret() -> bytes:
    # Local single-process development. Deployments can share a stable private key.
    key = os.getenv("CRAT_CURSOR_KEY")
    if not key:
        return secrets.token_bytes(32)
    if len(key.encode()) < 32:
        raise RuntimeError("CRAT_CURSOR_KEY must contain at least 32 bytes")
    return key.encode()


def _page(
    actor: Principal, query: PageQuery, lab: UUID | None
) -> tuple[Pagination, dict[str, object]]:
    key = cursor_secret()
    page = Pagination(key, actor, "listMembers" if lab else "listLaboratories", {"lab": str(lab)})
    after = page.after(query)
    return page, {
        "lab": lab,
        "actor": actor.id,
        "limit": query.limit + 1,
        "time": after.created_at if after else None,
        "id": after.id if after else None,
    }


@router.get("/laboratories", operation_id="listLaboratories")
def laboratories(request: Request, query: Annotated[PageQuery, Query()]) -> staff.LaboratoryPage:
    with staff_engine().begin() as db:
        actor = authenticate(db, request)
        page, params = _page(actor, query, None)
        rows = (
            db.execute(
                text("""
            SELECT l.*,m.roles FROM laboratories l JOIN lab_members m ON m.lab_id=l.id
            WHERE m.staff_id=:actor AND cardinality(m.roles)>0
            AND (CAST(:time AS timestamptz) IS NULL OR (l.created_at,l.id)<(:time,:id))
            ORDER BY l.created_at DESC,l.id DESC LIMIT :limit
        """),
                params,
            )
            .mappings()
            .all()
        )
        chunk = page.page(query, rows, lambda r: Position(created_at=r["created_at"], id=r["id"]))
        items = tuple(
            staff.Laboratory(
                schema_version="1.0",
                id=r["id"],
                name=r["name"],
                revision=r["revision"],
                roles=r["roles"],
                permissions=permissions(r["roles"]),
            )
            for r in chunk.items
        )
        return staff.LaboratoryPage(
            schema_version="1.0", items=items, next_cursor=chunk.next_cursor
        )


def audit(
    db: Connection, actor: Principal, lab: UUID, action: str, target: UUID, reason: str
) -> None:
    db.execute(
        text("""
        INSERT INTO staff_audit(actor_id,lab_id,action,object_id,reason)
        VALUES (:actor,:lab,:action,:target,:reason)
    """),
        {"actor": actor.id, "lab": lab, "action": action, "target": target, "reason": reason},
    )


@router.get("/laboratories/{lab}/integrations", operation_id="listIntegrations")
def integrations(
    request: Request, lab: UUID, query: Annotated[PageQuery, Query()]
) -> staff.IntegrationPage:
    """The home deployment offers only its configured Moodle instance."""
    if request.url.scheme != "https":
        raise ApiProblem(403, "forbidden")
    if query.cursor:
        raise ApiProblem(400, "bad_request")
    with staff_engine().begin() as db:
        actor = authenticate(db, request)
        require(db, actor, lab, "grade")
        instance = os.getenv("CRAT_MOODLE_INSTANCE")
        items: tuple[staff.MoodleIntegration, ...] = ()
        if instance:
            linked = db.scalar(
                text("""
                SELECT EXISTS (SELECT FROM lms_teacher_links t
                    WHERE t.instance_id=k.instance_id AND t.staff_id=:staff)
                FROM lms_keys k WHERE instance_id=:instance
                """),
                {"instance": UUID(instance), "staff": actor.id},
            )
            if linked is not None:
                items = (
                    staff.MoodleIntegration(
                        schema_version="1.0", id=UUID(instance), name="Moodle", linked=linked
                    ),
                )
        return staff.IntegrationPage(schema_version="1.0", items=items, next_cursor=None)


@router.post("/integrations/{id}/teacher-codes", operation_id="issueTeacherCode")
def teacher_code(request: Request, id: UUID) -> staff.LinkCode:
    if request.url.scheme != "https":
        raise ApiProblem(403, "forbidden")
    with staff_engine().begin() as db:
        actor = authenticate(db, request)
        key = command_key(request)
        params = {"staff": actor.id, "id": id, "key": key}
        if str(id) != os.getenv("CRAT_MOODLE_INSTANCE") or not db.scalar(
            text("SELECT 1 FROM lms_keys WHERE instance_id=:id FOR SHARE"), params
        ):
            raise ApiProblem(404, "not_found")
        lab = db.scalar(
            text("""
            SELECT lab_id FROM lab_members WHERE staff_id=:staff AND 'teacher'=ANY(roles)
            ORDER BY lab_id LIMIT 1 FOR SHARE
            """),
            params,
        )
        if not lab:
            raise ApiProblem(403, "forbidden")
        # Reserve the command without retaining a replayable copy of the code.
        if not db.scalar(
            text("""
            INSERT INTO staff_command_results(actor_id,operation,request_key,fingerprint,response)
            VALUES(:staff,'issueTeacherCode',:key,CAST(:id AS text),'{}')
            ON CONFLICT DO NOTHING RETURNING 1
            """),
            params,
        ):
            raise ApiProblem(409, "idempotency_conflict")
        code = issue_code(db, id, actor.id)
        expires = db.execute(
            text("SELECT expires_at FROM lms_link_codes WHERE instance_id=:id AND staff_id=:staff"),
            params,
        ).scalar_one()
        audit(db, actor, lab, "issueTeacherCode", id, "Moodle")
        return staff.LinkCode(schema_version="1.0", code=code, expires_at=expires)


def teacher(request: Request, db: Connection) -> Principal:
    if request.url.scheme != "https":
        raise ApiProblem(403, "forbidden")
    return authenticate(db, request)


@router.get("/laboratories/{lab}/assignments", operation_id="listAssignments")
def list_assignments(
    request: Request, lab: UUID, query: Annotated[PageQuery, Query()]
) -> staff.AssignmentPage:
    with staff_engine().begin() as db:
        actor = teacher(request, db)
        require(db, actor, lab, "grade")
        return report_policy.assignments(db, actor, lab, query, cursor_secret())


@router.get("/assignments/{id}/report-policy", operation_id="getReportPolicy")
def get_report_policy(request: Request, id: UUID) -> staff.AssignmentReportPolicy:
    with staff_engine().begin() as db:
        actor = teacher(request, db)
        row = report_policy.lookup(db, actor, id)
        require(db, actor, row["lab_id"], "grade")
        return report_policy.options(db, row)


@router.put("/assignments/{id}/report-policy", operation_id="setReportPolicy")
def set_report_policy(request: Request, id: UUID, body: staff.ReportPolicy) -> staff.AssignmentCard:
    with staff_engine().begin() as db:
        actor = teacher(request, db)
        row = report_policy.lookup(db, actor, id, lock=True)
        require(db, actor, row["lab_id"], "grade")

        def action() -> staff.AssignmentCard:
            result = report_policy.save(db, actor, row, body)
            audit(
                db, actor, row["lab_id"], "setReportPolicy", id, f"{body.mode} v{result.revision}"
            )
            return result

        return execute_once(
            db,
            actor,
            "setReportPolicy",
            command_key(request),
            id,
            body,
            staff.AssignmentCard,
            action,
        )


@router.get("/laboratories/{lab}/attempts", operation_id="listAttempts")
def list_attempts(
    request: Request, lab: UUID, query: Annotated[staff_journal.AttemptQuery, Query()]
) -> staff.AttemptPage:
    with staff_engine().begin() as db:
        actor = teacher(request, db)
        require(db, actor, lab, "read_attempts")
        return staff_journal.attempts(db, actor, lab, query, cursor_secret())


@router.get("/attempts/{id}", operation_id="getStaffAttempt")
def staff_attempt(request: Request, id: UUID) -> api.StaffAttempt:
    with staff_engine().begin() as db:
        actor = teacher(request, db)
        require(db, actor, staff_journal.scope(db, actor, id), "read_attempts")
        return staff_journal.detail(db, id)


@router.get("/attempts/{id}/report", operation_id="getStaffReport")
def staff_report(request: Request, id: UUID) -> staff.StaffReport:
    with staff_engine().begin() as db:
        actor = teacher(request, db)
        require(db, actor, staff_journal.scope(db, actor, id), "read_attempts")
        return staff_journal.report(db, id)


@router.get("/attempts/{id}/grade-conflict", operation_id="getGradeConflict")
def grade_conflict(request: Request, id: UUID) -> staff.GradeConflictView:
    with staff_engine().begin() as db:
        actor = teacher(request, db)
        require(db, actor, staff_journal.scope(db, actor, id), "grade")
        return staff_grades.view(db, actor, id)


@router.post("/attempts/{id}/grade-resolutions", operation_id="resolveGradeConflict")
def resolve_grade_conflict(
    request: Request, id: UUID, body: staff.GradeResolution
) -> GradeRevision:
    with staff_engine().begin() as db:
        actor = teacher(request, db)
        lab = staff_journal.scope(db, actor, id)
        require(db, actor, lab, "grade")

        def apply() -> GradeRevision:
            revision = staff_grades.resolve(db, actor, id, body)
            audit(db, actor, lab, "resolveGradeConflict", id, body.reason)
            return revision

        return execute_once(
            db, actor, "resolveGradeConflict", command_key(request), id, body, GradeRevision, apply
        )


@router.post("/attempts/{id}/manual-grades", operation_id="setManualGrade")
def manual_grade(request: Request, id: UUID, body: api.ManualGrade) -> GradeRevision:
    with staff_engine().begin() as db:
        actor = teacher(request, db)
        lab = staff_journal.scope(db, actor, id)
        require(db, actor, lab, "grade")

        def action() -> GradeRevision:
            result = staff_grades.resolve(db, actor, id, body)
            audit(db, actor, lab, "setManualGrade", id, body.reason)
            return result

        return execute_once(
            db, actor, "setManualGrade", command_key(request), id, body, GradeRevision, action
        )


@router.get("/attempts/{id}/firmware", operation_id="downloadFirmware")
def download_firmware(request: Request, id: UUID) -> Response:
    if request.url.scheme != "https":
        raise ApiProblem(403, "forbidden")
    with staff_engine().begin() as db:
        actor = authenticate(db, request)
        # Resolve every scope from the original submission. A browser cannot pick a
        # different lab, integration, course, assignment or blob by supplying a UUID.
        lab = db.scalar(
            text("""
                SELECT b.lab_id FROM submission_inputs i
                JOIN assignment_bindings b USING (instance_id, binding_id)
                JOIN moodle_firmware_access a ON a.instance_id=b.instance_id
                    AND a.course_id=b.course_id AND a.assignment_id=b.assignment_id
                WHERE i.attempt_id=:attempt AND a.staff_id=:staff
                    AND a.checked_at>clock_timestamp()-interval '5 minutes'
                FOR SHARE OF a
            """),
            {"attempt": id, "staff": actor.id},
        )
        if lab is None:
            raise ApiProblem(404, "not_found")
        require(db, actor, lab, "download_firmware")
        db.execute(text("SELECT id FROM attempts WHERE id=:id FOR SHARE"), {"id": id}).one()
        if db.scalar(
            text("SELECT 1 FROM retention_events WHERE attempt_id=:id AND kind='firmware'"),
            {"id": id},
        ):
            raise ApiProblem(404, "not_found")
        file = load_attempt(db, id).submission.firmware
        try:
            with Artifacts(db, configured_files()).verified(
                file.object_id, expected_sha256=file.sha256
            ) as source:
                data = source.read()
        except (KeyError, IntegrityError, OSError):
            raise ApiProblem(503, "unavailable") from None
        audit(db, actor, lab, "downloadFirmware", id, str(file.object_id))

    # Commit the audit before returning any bytes. A raw Response bypasses private_response.
    return Response(
        data,
        media_type="application/octet-stream",
        headers={
            "Cache-Control": "no-store",
            DIGEST_HEADER: file.sha256,
            "Content-Disposition": 'attachment; filename="firmware.bin"',
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.post("/laboratories", operation_id="createLaboratory")
def create(request: Request, body: staff.CreateLaboratory) -> staff.Laboratory:
    with staff_engine().begin() as db:
        actor = authenticate(db, request)
        if not db.scalar(
            text("SELECT can_create_laboratory FROM staff_users WHERE id=:id"), {"id": actor.id}
        ):
            raise ApiProblem(403, "forbidden")

        def action() -> staff.Laboratory:
            lab = uuid4()
            db.execute(
                text("INSERT INTO laboratories(id,name) VALUES (:lab,:name)"),
                {"lab": lab, "name": body.name},
            )
            db.execute(
                text("""
                INSERT INTO lab_members(lab_id,staff_id,roles) VALUES(:lab,:actor,ARRAY['admin'])
            """),
                {"lab": lab, "actor": actor.id},
            )
            audit(db, actor, lab, "createLaboratory", lab, body.name)
            return staff.Laboratory(
                schema_version="1.0",
                id=lab,
                name=body.name,
                revision=1,
                roles=("admin",),
                permissions=permissions(("admin",)),
            )

        result = execute_once(
            db,
            actor,
            "createLaboratory",
            command_key(request),
            None,
            body,
            staff.Laboratory,
            action,
        )
        require(db, actor, result.id, "manage_members")
        return result


@router.put("/laboratories/{lab}", operation_id="renameLaboratory")
def rename(request: Request, lab: UUID, body: staff.RenameLaboratory) -> staff.Laboratory:
    with staff_engine().begin() as db:
        actor = authenticate(db, request)
        db.execute(text("SELECT id FROM laboratories WHERE id=:lab FOR UPDATE"), {"lab": lab})
        require(db, actor, lab, "manage_members")

        def action() -> staff.Laboratory:
            rev = db.scalar(
                text("""
                UPDATE laboratories SET name=:name,revision=revision+1
                WHERE id=:lab AND revision=:rev RETURNING revision
            """),
                {"name": body.name, "lab": lab, "rev": body.expected_revision},
            )
            if not rev:
                raise ApiProblem(409, "revision_conflict")
            roles = db.scalar(
                text("""
                SELECT roles FROM lab_members WHERE lab_id=:lab AND staff_id=:actor
            """),
                {"lab": lab, "actor": actor.id},
            )
            audit(db, actor, lab, "renameLaboratory", lab, body.name)
            return staff.Laboratory(
                schema_version="1.0",
                id=lab,
                name=body.name,
                revision=rev,
                roles=roles,
                permissions=permissions(roles),
            )

        return execute_once(
            db, actor, "renameLaboratory", command_key(request), lab, body, staff.Laboratory, action
        )


@router.get("/laboratories/{lab}/members", operation_id="listMembers")
def members(request: Request, lab: UUID, query: Annotated[PageQuery, Query()]) -> staff.MemberPage:
    with staff_engine().begin() as db:
        actor = authenticate(db, request)
        require(db, actor, lab, "manage_members")
        page, params = _page(actor, query, lab)
        rows = (
            db.execute(
                text("""
            SELECT m.*,u.name FROM lab_members m JOIN staff_users u ON m.staff_id=u.id
            WHERE m.lab_id=:lab
            AND (CAST(:time AS timestamptz) IS NULL OR (m.created_at,m.staff_id)<(:time,:id))
            ORDER BY m.created_at DESC,m.staff_id DESC LIMIT :limit
        """),
                params,
            )
            .mappings()
            .all()
        )
        chunk = page.page(
            query, rows, lambda r: Position(created_at=r["created_at"], id=r["staff_id"])
        )
        items = tuple(
            staff.Member(
                schema_version="1.0",
                staff_id=r["staff_id"],
                name=r["name"],
                roles=r["roles"],
                revision=r["revision"],
            )
            for r in chunk.items
        )
        return staff.MemberPage(schema_version="1.0", items=items, next_cursor=chunk.next_cursor)


@router.put("/laboratories/{lab}/members/{id}", operation_id="setMemberRoles")
def set_roles(request: Request, lab: UUID, id: UUID, body: staff.SetRoles) -> staff.Member:
    with staff_engine().begin() as db:
        actor = authenticate(db, request)
        # Serialize membership changes before locking the caller's own membership.
        db.execute(text("SELECT id FROM laboratories WHERE id=:lab FOR UPDATE"), {"lab": lab})
        require(db, actor, lab, "manage_members")

        def action() -> staff.Member:
            name = db.scalar(text("SELECT name FROM staff_users WHERE id=:id"), {"id": id})
            if not name:
                raise ApiProblem(404, "not_found")
            params = {
                "lab": lab,
                "id": id,
                "rev": body.expected_revision,
                "roles": list(body.roles),
            }
            if body.expected_revision == 0:
                sql = """INSERT INTO lab_members(lab_id,staff_id,roles) VALUES (:lab,:id,:roles)
                       ON CONFLICT DO NOTHING RETURNING revision"""
            else:
                sql = """UPDATE lab_members SET roles=:roles,revision=revision+1
                       WHERE lab_id=:lab AND staff_id=:id AND revision=:rev RETURNING revision"""
            revision = db.scalar(text(sql), params)
            if not revision:
                raise ApiProblem(409, "revision_conflict")
            # The per-lab lock above serializes even simultaneous demotions.
            if "admin" not in body.roles and not db.scalar(
                text("SELECT 1 FROM lab_members WHERE lab_id=:lab AND 'admin'=ANY(roles) LIMIT 1"),
                {"lab": lab},
            ):
                raise ApiProblem(409, "last_lab_admin")
            audit(db, actor, lab, "setMemberRoles", id, body.reason)
            return staff.Member(
                schema_version="1.0", staff_id=id, name=name, revision=revision, roles=body.roles
            )

        # Both resource identifiers participate in the idempotency fingerprint.
        return execute_once(
            db,
            actor,
            "setMemberRoles",
            command_key(request),
            lab,
            _RoleChange(**body.model_dump(), staff_id=id),
            staff.Member,
            action,
        )


class _RoleChange(staff.SetRoles):
    staff_id: UUID
