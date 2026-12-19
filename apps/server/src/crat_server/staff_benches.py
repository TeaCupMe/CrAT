"""K5 virtual benches. Every configuration change locks the same row as K2."""

from collections.abc import Generator
from contextlib import contextmanager
from typing import Annotated
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy import Connection, RowMapping, text

from crat_contracts import api, staff
from crat_contracts.attempts import VersionRef
from crat_contracts.hardware import HardwareProfile
from crat_contracts.rest import API_PREFIX, ErrorResponse, PageQuery

from . import pa1, recalculations, run_budget, staff_journal, staff_trials
from . import runner_store as runners
from . import staff_access as access
from .authorization import Principal
from .content import Content
from .home_exchange import DEMO_LAB
from .idempotency import command_key, execute_once
from .instrument_health import Health
from .jobs import Jobs
from .pagination import Pagination, Position
from .rest import ApiProblem
from .sessions import authenticate

router = APIRouter(
    prefix=API_PREFIX + "/staff",
    dependencies=[Depends(access.private_response)],
    responses={422: {"model": ErrorResponse}},
)

# Never include the credential digests or lease IDs in the staff projection.
BENCHES = f"""
    SELECT b.bench_id,b.lab_id,b.name,b.revision,b.created_at,b.profile_id,b.maintenance,b.faults,
        b.mode,b.monitor_heartbeat,
        b.heartbeat,b.heartbeat_at,b.registered_at,b.token_digest IS NOT NULL AS registered,
        b.invite_expires>statement_timestamp() AS invited,p.version_number,p.sha256,
        EXISTS(SELECT 1 FROM runner_runs WHERE bench_id=b.bench_id AND {runners.ACTIVE}) AS busy,
        (SELECT action FROM bench_operations WHERE bench_id=b.bench_id
           AND status IN ('PENDING','RUNNING')) AS pending,
        (SELECT drain_run_id FROM bench_operations WHERE bench_id=b.bench_id
           AND status='PENDING' AND action='maintenance') AS drain_run_id,
        statement_timestamp() AS observed
    FROM runner_benches b JOIN published_versions p ON p.id=b.profile_id
"""


@contextmanager
def session(request: Request) -> Generator[tuple[Connection, Principal], None, None]:
    if request.url.scheme != "https":
        raise ApiProblem(403, "forbidden")
    with access.staff_engine().begin() as db:
        yield db, authenticate(db, request)


def _bench(row: RowMapping) -> staff.Bench:
    profile = VersionRef(id=row["profile_id"], version=row["version_number"], sha256=row["sha256"])
    heartbeat = api.Heartbeat.model_validate(row["heartbeat"]) if row["heartbeat"] else None
    health = Health.model_validate(row["faults"])
    if heartbeat:
        heartbeat = health.effective(heartbeat)
    recent = row["heartbeat_at"] or row["registered_at"]
    problem = "Обслуживание после текущего запуска" if row["drain_run_id"] else None
    if not row["registered"]:
        state = "UNREGISTERED"
        if row["invited"]:
            problem = "Выдано приглашение, ожидается регистрация"
    elif row["maintenance"]:
        state = "MAINTENANCE"
    elif not recent or (row["observed"] - recent).total_seconds() >= runners.TIMING.offline_seconds:
        state = "OFFLINE"
    elif row["busy"]:
        state = "BUSY"
    elif row["pending"]:
        state = "RECOVERING" if row["pending"] == "recover" else "SELF_TEST"
    elif health.bench.quarantined:
        state = "FAULTED"
        problem = "Стенд заблокирован до диагностики инженером"
    elif heartbeat is None or heartbeat.profile != profile:
        state = "INITIALIZING"
    elif heartbeat.state == "BUSY":
        # The last busy heartbeat is not evidence that the bench is idle.
        state = "RECOVERING"
    else:
        state = heartbeat.state
    if state == "READY" and any(i.quarantined for i in health.instruments.values()):
        problem = "Часть приборов заблокирована до диагностики инженером"
    return staff.Bench.model_validate(
        {
            "schema_version": "1.0",
            "id": row["bench_id"],
            "name": row["name"],
            "profile": profile,
            "revision": row["revision"],
            "state": state,
            "last_seen": row["heartbeat_at"],
            "problem": problem,
            "instruments": heartbeat.instruments
            if heartbeat and heartbeat.profile == profile
            else (),
        }
    )


def _row(db: Connection, id: UUID, *, lock: bool = False) -> RowMapping:
    # Take a fresh snapshot after any concurrent registration, claim or edit.
    if lock:
        db.execute(text("SELECT 1 FROM runner_benches WHERE bench_id=:id FOR UPDATE"), {"id": id})
    row = db.execute(text(BENCHES + " WHERE b.bench_id=:id"), {"id": id}).mappings().one_or_none()
    if not row:
        raise ApiProblem(404, "not_found")
    return row


def _authorized(
    db: Connection, actor: Principal, id: UUID, *, mode: runners.Mode = "virtual"
) -> RowMapping:
    row = _row(db, id, lock=True)
    if row["mode"] != mode:
        raise ApiProblem(404, "not_found")
    access.require(db, actor, row["lab_id"], "manage_benches")
    return row


def _check(row: RowMapping, body: staff.Revision) -> None:
    if row["revision"] != body.expected_revision:
        raise ApiProblem(409, "revision_conflict")
    if row["busy"]:
        raise ApiProblem(409, "bench_busy")


def _profile(db: Connection, lab: UUID, name: str, id: UUID) -> None:
    if lab in (DEMO_LAB, pa1.LAB):
        raise ApiProblem(403, "forbidden")
    if "\x00" in name or not name.strip():
        raise ApiProblem(422, "validation_error")
    if not runners.profile_allowed(db, lab, id):
        raise ApiProblem(404, "not_found")


def _monitor(row: RowMapping) -> staff.BenchMonitor:
    registered = row["registered"]
    stamp = row["heartbeat_at"]
    online = bool(
        registered
        and stamp
        and (row["observed"] - stamp).total_seconds() < runners.TIMING.offline_seconds
    )
    snap = row["monitor_heartbeat"]
    return staff.BenchMonitor(
        schema_version="1.0",
        bench_id=row["bench_id"],
        name=row["name"],
        profile=VersionRef(
            id=row["profile_id"], version=row["version_number"], sha256=row["sha256"]
        ),
        revision=row["revision"],
        registered=registered,
        invitation_pending=bool(row["invited"]),
        state="UNREGISTERED" if not registered else "MAINTENANCE" if online else "OFFLINE",
        online=online,
        last_seen=stamp,
        instruments=tuple(
            api.MonitorInstrument.model_validate(i) for i in (snap["instruments"] if snap else ())
        ),
    )


def _page(
    db: Connection, actor: Principal, lab: UUID, query: PageQuery, mode: runners.Mode
) -> tuple[tuple[RowMapping, ...], str | None]:
    access.require(db, actor, lab, "manage_benches" if mode == "monitor" else "test_run")
    operation = "listMonitors" if mode == "monitor" else "listBenches"
    page = Pagination(access.cursor_secret(), actor, operation, {"lab": str(lab)})
    point = page.after(query)
    rows = (
        db.execute(
            text(
                BENCHES
                + """
        WHERE b.lab_id=:lab AND b.mode=:mode AND
          (CAST(:time AS timestamptz) IS NULL OR (b.created_at,b.bench_id)<(:time,:id))
        ORDER BY b.created_at DESC,b.bench_id DESC LIMIT :limit
    """
            ),
            {
                "lab": lab,
                "mode": mode,
                "limit": query.limit + 1,
                "time": point.created_at if point else None,
                "id": point.id if point else None,
            },
        )
        .mappings()
        .all()
    )
    chunk = page.page(
        query, rows, lambda row: Position(created_at=row["created_at"], id=row["bench_id"])
    )

    return chunk.items, chunk.next_cursor


@router.get("/laboratories/{lab}/monitors", operation_id="listMonitors")
def list_monitors(
    request: Request, lab: UUID, query: Annotated[PageQuery, Query()]
) -> staff.BenchMonitorPage:
    with session(request) as (db, actor):
        rows, cursor = _page(db, actor, lab, query, "monitor")
        return staff.BenchMonitorPage(
            schema_version="1.0", items=tuple(map(_monitor, rows)), next_cursor=cursor
        )


@router.get("/laboratories/{lab}/benches", operation_id="listBenches")
def list_benches(
    request: Request, lab: UUID, query: Annotated[PageQuery, Query()]
) -> staff.BenchPage:
    with session(request) as (db, actor):
        rows, cursor = _page(db, actor, lab, query, "virtual")
        return staff.BenchPage(
            schema_version="1.0", items=tuple(map(_bench, rows)), next_cursor=cursor
        )


def _create(
    db: Connection, actor: Principal, lab: UUID, body: staff.BenchConfig, mode: runners.Mode
) -> RowMapping:
    id = uuid4()
    db.execute(
        text("""
        INSERT INTO runner_benches(bench_id,lab_id,name,profile_id,mode,maintenance)
        VALUES(:id,:lab,:name,:profile,:mode,:maintenance)
    """),
        {
            "id": id,
            "lab": lab,
            "name": body.name,
            "profile": body.profile_version_id,
            "mode": mode,
            "maintenance": mode == "monitor",
        },
    )
    operation = "createMonitor" if mode == "monitor" else "createBench"
    access.audit(db, actor, lab, operation, id, str(body.profile_version_id))
    return _row(db, id)


@router.post("/laboratories/{lab}/benches", operation_id="createBench")
def create(request: Request, lab: UUID, body: staff.BenchConfig) -> staff.Bench:
    with session(request) as (db, actor):
        access.require(db, actor, lab, "manage_benches")
        _profile(db, lab, body.name, body.profile_version_id)
        return execute_once(
            db,
            actor,
            "createBench",
            command_key(request),
            lab,
            body,
            staff.Bench,
            lambda: _bench(_create(db, actor, lab, body, "virtual")),
        )


@router.post("/laboratories/{lab}/monitors", operation_id="createMonitor")
def create_monitor(request: Request, lab: UUID, body: staff.BenchConfig) -> staff.BenchMonitor:
    with session(request) as (db, actor):
        access.require(db, actor, lab, "manage_benches")
        _profile(db, lab, body.name, body.profile_version_id)
        return execute_once(
            db,
            actor,
            "createMonitor",
            command_key(request),
            lab,
            body,
            staff.BenchMonitor,
            lambda: _monitor(_create(db, actor, lab, body, "monitor")),
        )


@router.get("/benches/{id}/health", operation_id="getBenchHealth")
def bench_health(request: Request, id: UUID) -> staff.BenchHealth:
    with session(request) as (db, actor):
        row = _row(db, id)
        if row["mode"] != "virtual":
            raise ApiProblem(404, "not_found")
        access.require(db, actor, row["lab_id"], "manage_benches")
        hardware = HardwareProfile.model_validate(
            Content(db).version(row["profile_id"]).document_jsonb
        )
        return Health.model_validate(row["faults"]).view(id, hardware)


@router.put("/benches/{id}", operation_id="updateBench")
def update(request: Request, id: UUID, body: staff.UpdateBench) -> staff.Bench:
    with session(request) as (db, actor):
        row = _authorized(db, actor, id)
        lab = row["lab_id"]
        if body.profile_version_id != row["profile_id"]:
            _profile(db, lab, body.name, body.profile_version_id)
        elif "\x00" in body.name:
            raise ApiProblem(422, "validation_error")

        def apply() -> staff.Bench:
            _check(row, body)
            if (
                row["invited"]
                or row["pending"]
                or (
                    row["registered"]
                    and not row["maintenance"]
                    and row["profile_id"] != body.profile_version_id
                )
            ):
                raise ApiProblem(409, "bench_busy")
            db.execute(
                text("""
                UPDATE runner_benches SET revision=revision+1,name=:name,profile_id=:profile
                WHERE bench_id=:id
            """),
                {"id": id, "name": body.name, "profile": body.profile_version_id},
            )
            access.audit(db, actor, lab, "updateBench", id, str(body.profile_version_id))
            return _bench(_row(db, id))

        return execute_once(
            db, actor, "updateBench", command_key(request), id, body, staff.Bench, apply
        )


@router.post("/benches/{id}/registration-tokens", operation_id="issueRegistrationToken")
def invite(request: Request, id: UUID, body: staff.Revision) -> staff.RegistrationToken:
    return _invite(request, id, body, "virtual")


@router.post(
    "/benches/{id}/monitor-registration-tokens", operation_id="issueMonitorRegistrationToken"
)
def invite_monitor(request: Request, id: UUID, body: staff.Revision) -> staff.RegistrationToken:
    return _invite(request, id, body, "monitor")


def _invite(
    request: Request, id: UUID, body: staff.Revision, mode: runners.Mode
) -> staff.RegistrationToken:
    operation = "issueMonitorRegistrationToken" if mode == "monitor" else "issueRegistrationToken"
    with session(request) as (db, actor):
        row = _authorized(db, actor, id, mode=mode)
        # Reserve a one-shot command key. A replay must never return or mint a secret.
        if not db.scalar(
            text("""
            INSERT INTO staff_command_results(actor_id,operation,request_key,fingerprint,response)
            VALUES(:actor,:operation,:key,:target,'{}')
            ON CONFLICT DO NOTHING RETURNING 1
        """),
            {
                "operation": operation,
                "actor": actor.id,
                "key": command_key(request),
                "target": str(id),
            },
        ):
            raise ApiProblem(409, "idempotency_conflict")
        _check(row, body)
        if row["invited"] or row["registered"]:
            raise ApiProblem(409, "bench_busy")
        try:
            token = runners.issue_invitation(db, id, row["lab_id"], row["profile_id"], mode=mode)
        except ValueError:
            raise ApiProblem(409, "bench_busy") from None
        expires = db.execute(
            text("SELECT invite_expires FROM runner_benches WHERE bench_id=:id"), {"id": id}
        ).scalar_one()
        access.audit(db, actor, row["lab_id"], operation, id, mode)
        return staff.RegistrationToken(schema_version="1.0", token=token, expires_at=expires)


def _require_admin(db: Connection, actor: Principal, lab: UUID) -> None:
    # manage_benches includes engineers. Only a lab administrator may drain an active run.
    if not db.scalar(
        text("""
        SELECT 1 FROM lab_members WHERE lab_id=:lab AND staff_id=:actor
          AND 'admin'=ANY(roles) FOR SHARE
    """),
        {"lab": lab, "actor": actor.id},
    ):
        raise ApiProblem(403, "forbidden")


@router.get("/benches/{id}/profile", operation_id="getBenchProfile")
def get_profile(request: Request, id: UUID) -> staff.BenchProfile:
    with session(request) as (db, actor):
        row = _row(db, id)
        access.require(db, actor, row["lab_id"], "manage_benches")
        # The caller cannot nominate another version or use a private editor draft.
        if not runners.profile_allowed(db, row["lab_id"], row["profile_id"], trusted=True):
            raise ApiProblem(404, "not_found")
        version = Content(db).version(row["profile_id"])
        return staff.BenchProfile(
            schema_version="1.0",
            bench_id=id,
            reference=version.reference(),
            profile=HardwareProfile.model_validate(version.document_jsonb),
            drain_run_id=row["drain_run_id"],
        )


@router.post("/benches/{id}/drain", operation_id="scheduleMaintenance", status_code=202)
def drain(request: Request, id: UUID, body: staff.BenchDrain) -> api.Operation:
    with session(request) as (db, actor):
        row = _authorized(db, actor, id)
        lab = row["lab_id"]
        _require_admin(db, actor, lab)
        if "\x00" in body.reason or not body.reason.strip():
            raise ApiProblem(422, "validation_error")

        def apply() -> api.Operation:
            if row["revision"] != body.expected_revision:
                raise ApiProblem(409, "revision_conflict")
            if row["pending"]:
                raise ApiProblem(409, "bench_busy")
            # The runner holds this same bench lock for each K2 transition. A stale
            # confirmation must never drain a subsequent lease on the same bench.
            if (
                not row["registered"]
                or row["maintenance"]
                or not db.scalar(
                    text(f"""
                SELECT 1 FROM runner_runs
                WHERE bench_id=:bench AND id=:run AND {runners.ACTIVE}
                  AND expires_at>clock_timestamp()
            """),
                    {"bench": id, "run": body.run_id},
                )
            ):
                raise ApiProblem(409, "invalid_transition")
            operation_id = uuid4()
            db.execute(
                text("""
                INSERT INTO bench_operations(id,bench_id,actor_id,action,status,drain_run_id)
                VALUES(:id,:bench,:actor,'maintenance','PENDING',:run)
            """),
                {"id": operation_id, "bench": id, "actor": actor.id, "run": body.run_id},
            )
            db.execute(
                text("UPDATE runner_benches SET revision=revision+1 WHERE bench_id=:id"), {"id": id}
            )
            access.audit(db, actor, lab, "scheduleMaintenance", id, f"{body.run_id} {body.reason}")
            return _operation(db, actor, operation_id)

        return execute_once(
            db, actor, "scheduleMaintenance", command_key(request), id, body, api.Operation, apply
        )


def _operation(db: Connection, actor: Principal, id: UUID) -> api.Operation:
    row = db.execute(
        text("""
        SELECT b.lab_id,o.status,o.drain_run_id FROM bench_operations o
        JOIN runner_benches b USING(bench_id)
        WHERE o.id=:id AND o.actor_id=:actor
    """),
        {"id": id, "actor": actor.id},
    ).one_or_none()
    if not row:
        raise ApiProblem(404, "not_found")
    access.require(db, actor, row.lab_id, "manage_benches")
    if row.drain_run_id:
        _require_admin(db, actor, row.lab_id)
    errors = ()
    if row.status == "FAILED":
        errors = (
            api.ApiError(code="diagnostic_failed", message="Диагностика не пройдена или прервана"),
        )
    return api.Operation(
        schema_version="1.0",
        id=id,
        status=row.status,
        total=1,
        processed=int(row.status in ("SUCCEEDED", "FAILED")),
        errors=errors,
    )


def _authorize_extra(db: Connection, actor: Principal, attempt: UUID) -> UUID:
    lab = staff_journal.scope(db, actor, attempt)
    access.require(db, actor, lab, "grade")
    return lab


@router.get("/attempts/{id}/run-budget", operation_id="getRunBudget")
def budget(request: Request, id: UUID) -> staff.RunBudget:
    with session(request) as (db, actor):
        lab = _authorize_extra(db, actor, id)
        return run_budget.load(db, id).view(db, lab)


@router.post("/attempts/{id}/extra-runs", operation_id="requestExtraRun", status_code=202)
def extra(request: Request, id: UUID, body: api.Reason) -> api.Operation:
    with session(request) as (db, actor):
        lab = _authorize_extra(db, actor, id)
        if "\x00" in body.reason or len(body.reason) > 1024 or not body.reason.strip():
            raise ApiProblem(422, "validation_error")

        def apply() -> api.Operation:
            operation_id = run_budget.load(db, id, lock=True).grant(db, actor.id, lab)
            access.audit(db, actor, lab, "requestExtraRun", id, body.reason)
            return run_budget.approved(operation_id)

        return execute_once(
            db, actor, "requestExtraRun", command_key(request), id, body, api.Operation, apply
        )


@router.get("/operations/{id}", operation_id="getOperation")
def operation(request: Request, id: UUID) -> api.Operation:
    with session(request) as (db, actor):
        row = recalculations.lookup(db, actor, id)
        if row:
            return recalculations.progress(id, Jobs(db).get(row["job_id"]), len(row["attempt_ids"]))
        attempt = db.scalar(
            text("""
            SELECT attempt_id FROM extra_runs WHERE operation_id=:id AND actor_id=:actor
        """),
            {"id": id, "actor": actor.id},
        )
        if attempt:
            _authorize_extra(db, actor, attempt)
            return run_budget.approved(id)
        return staff_trials.operation(db, actor, id) or _operation(db, actor, id)


@router.post("/benches/{id}/commands", operation_id="commandBench", status_code=202)
def command(request: Request, id: UUID, body: staff.BenchCommand) -> api.Operation:
    with session(request) as (db, actor):
        row = _authorized(db, actor, id)

        def apply() -> api.Operation:
            _check(row, body)
            if "\x00" in body.reason:
                raise ApiProblem(422, "validation_error")
            maintenance = body.action == "maintenance"
            if not row["registered"] or (body.action == "resume") != row["maintenance"]:
                raise ApiProblem(409, "invalid_transition")
            if row["pending"]:
                if not maintenance:
                    raise ApiProblem(409, "bench_busy")
                runners.cancel_operation(db, id)
            operation_id = uuid4()
            db.execute(
                text("""
                UPDATE runner_benches SET maintenance=:maintenance,revision=revision+1
                WHERE bench_id=:id
            """),
                {"id": id, "maintenance": maintenance},
            )
            db.execute(
                text("""
                INSERT INTO bench_operations(id,bench_id,actor_id,action,status)
                VALUES(:id,:bench,:actor,:action,:status)
            """),
                {
                    "id": operation_id,
                    "bench": id,
                    "actor": actor.id,
                    "action": body.action,
                    "status": "SUCCEEDED" if maintenance else "PENDING",
                },
            )
            access.audit(
                db, actor, row["lab_id"], "commandBench", id, body.action + " " + body.reason
            )
            return _operation(db, actor, operation_id)

        return execute_once(
            db, actor, "commandBench", command_key(request), id, body, api.Operation, apply
        )
