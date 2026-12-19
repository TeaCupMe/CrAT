"""K2 over HTTPS. Each credential identifies one mode and bench."""

from collections.abc import Generator
from contextlib import contextmanager
from functools import partial
from hashlib import sha256
from uuid import UUID

from fastapi import APIRouter, Request, Response
from fastapi.routing import APIRoute
from sqlalchemy import Connection, text
from starlette.concurrency import run_in_threadpool

from crat_contracts import api
from crat_contracts.attempts import VersionRef
from crat_contracts.common import Artifact
from crat_contracts.rest import API_PREFIX, SUPPORTED, ErrorResponse
from crat_contracts.runs import RunStatus

from . import pa1, runner_results, runner_store
from .artifacts import Artifacts, IntegrityError, artifact_transaction, configured_files
from .authorization import authorize
from .catalog import physical_operation
from .content import Content
from .rest import ApiProblem
from .runner_store import Runner, now
from .sessions import staff_engine
from .trial_queue import scenario_source

router = APIRouter(prefix=API_PREFIX + "/runner", responses={422: {"model": ErrorResponse}})
PRIVATE = {"Cache-Control": "no-store"}


def _https(request: Request, response: Response) -> None:
    if request.url.scheme != "https":
        raise ApiProblem(403, "forbidden")
    response.headers.update(PRIVATE)


def _physical(request: Request) -> bool:
    # Use only the matched server route, never an untrusted header or query field.
    return request.scope["route"].path.startswith(API_PREFIX + "/runner/physical/")


def _authorize(
    db: Connection, request: Request, *, mode: runner_store.Mode | None = "virtual"
) -> UUID:
    if _physical(request):
        mode = "physical"
    principal = authorize(request, "runner", partial(runner_store.verify, db, mode=mode))
    versions = request.headers.getlist(api.PROTOCOL_HEADER)
    if (
        len(versions) != 1
        or versions[0] not in SUPPORTED.runner_protocols
        or versions[0]
        != db.scalar(
            text("SELECT protocol_version FROM runner_benches WHERE runner_id=:id"),
            {"id": principal.id},
        )
    ):
        raise ApiProblem(409, "incompatible_version")
    return principal.id


@contextmanager
def _command(
    request: Request, response: Response, ticket: int | None = None
) -> Generator[Runner, None, None]:
    _https(request, response)
    error = None
    with staff_engine().begin() as db:
        runner_id = _authorize(db, request)
        # Expiry is durable even if the triggering command has a stale lease.
        runner_store.expire_runs(db)
        try:
            with db.begin_nested():
                yield Runner(db, runner_id)
        except ApiProblem as exc:
            error = exc
        if ticket is not None:
            db.execute(
                text("""
                DELETE FROM runner_waiters WHERE ticket=:ticket AND runner_id=:id
            """),
                {"ticket": ticket, "id": runner_id},
            )
    if error:
        raise error


def _lease_header(request: Request) -> UUID:
    values = request.headers.getlist(api.LEASE_HEADER)
    try:
        if len(values) == 1:
            return UUID(values[0])
    except ValueError:
        pass
    raise ApiProblem(409, "lease_mismatch")


def _file(db: Connection, file: VersionRef | Artifact, *, scenario: str | None = None) -> Response:
    if isinstance(file, Artifact):
        try:
            with Artifacts(db, configured_files()).verified(
                file.object_id, expected_sha256=file.sha256
            ) as source:
                data = source.read()
            if len(data) != file.size_bytes:
                raise ApiProblem(503, "unavailable")
        except (IntegrityError, KeyError, OSError):
            raise ApiProblem(503, "unavailable") from None
    else:
        data = (
            scenario if scenario is not None else Content(db).version(file.id).source_yaml
        ).encode()
    if sha256(data).hexdigest() != file.sha256:
        raise ApiProblem(503, "unavailable")
    return Response(
        data,
        media_type="application/octet-stream",
        headers=PRIVATE | {api.DIGEST_HEADER: file.sha256},
    )


@router.post("/registrations", operation_id="registerRunner")
def register(request: Request, response: Response, body: api.Registration) -> api.RunnerCredentials:
    _https(request, response)
    with staff_engine().begin() as db:
        return runner_store.register(db, body, mode="physical" if _physical(request) else "virtual")


@router.post("/monitors/registrations", operation_id="registerMonitor")
def register_monitor(
    request: Request, response: Response, body: api.Registration
) -> api.RunnerCredentials:
    _https(request, response)
    with staff_engine().begin() as db:
        return runner_store.register(db, body, mode="monitor")


@router.post("/monitors/heartbeats", operation_id="reportMonitorHeartbeat")
def report_monitor(
    request: Request, response: Response, body: api.MonitorHeartbeat
) -> api.HeartbeatAck:
    _https(request, response)
    with staff_engine().begin() as db:
        runner = _authorize(db, request, mode="monitor")
        return runner_store.monitor_heartbeat(db, runner, body)


@router.post("/heartbeats", operation_id="reportHeartbeat")
def heartbeat(request: Request, response: Response, body: api.Heartbeat) -> api.HeartbeatAck:
    with _command(request, response) as runner:
        return runner.heartbeat(body)


@router.get("/profiles/{id}", operation_id="downloadProfile")
def profile(request: Request, response: Response, id: UUID) -> Response:
    _https(request, response)
    with staff_engine().begin() as db:
        runner = _authorize(db, request, mode=None)
        if id != db.scalar(
            text("SELECT profile_id FROM runner_benches WHERE runner_id=:id"), {"id": runner}
        ):
            raise ApiProblem(404, "not_found")
        return _file(db, Content(db).version(id).reference())


@router.post("/claims", operation_id="claimRun", response_model=api.Assignment)
def claim(request: Request, response: Response, body: api.Claim) -> api.Assignment | Response:
    with _command(request, response) as runner:
        ticket = runner.announce(body)
    with _command(request, response, ticket) as runner:
        return runner.claim(body, ticket=ticket) or Response(status_code=204, headers=PRIVATE)


@router.get("/runs/{id}", operation_id="getRunnerRun")
def read(request: Request, response: Response, id: UUID) -> api.RunSnapshot:
    with _command(request, response) as runner:
        return runner.load(id).snapshot(now(runner.db))


@router.get("/runs/{id}/files/{kind}", operation_id="downloadRunFile")
def download(request: Request, response: Response, id: UUID, kind: str) -> Response:
    with _command(request, response) as runner:
        run = runner.load(id)
        file = run.download(now(runner.db), _lease_header(request), kind)
        if runner.physical and kind == "firmware":
            if run.status not in (RunStatus.ASSIGNED, RunStatus.PREPARING):
                raise ApiProblem(409, "invalid_transition")
            pa1.require_permit(runner.db, runner.bench["bench_id"], running=True)
        source = scenario_source(runner.db, run.assignment) if kind == "scenario" else None
        return _file(runner.db, file, scenario=source)


@router.put("/runs/{id}/progress", operation_id="reportProgress", status_code=204)
def progress(request: Request, response: Response, id: UUID, body: api.Progress) -> Response:
    with _command(request, response) as runner:
        runner.progress(id, body)
        return Response(status_code=204, headers=PRIVATE)


@router.post("/runs/{id}/renewals", operation_id="renewLease")
def renew(request: Request, response: Response, id: UUID, body: api.Renewal) -> api.Lease:
    with _command(request, response) as runner:
        return runner.renew(id, body)


@router.post("/runs/{id}/flashing", operation_id="startFlashing")
def flashing(request: Request, response: Response, id: UUID, body: api.LeaseRequest) -> api.Lease:
    with _command(request, response) as runner:
        return runner.flashing(id, body)


@router.post("/runs/{id}/failures", operation_id="failRun")
def fail(request: Request, response: Response, id: UUID, body: api.RunFailure) -> api.RunSnapshot:
    with _command(request, response) as runner:
        return runner.fail(id, body)


def _check_upload(request: Request, response: Response, id: UUID) -> UUID:
    with _command(request, response) as runner:
        lease = _lease_header(request)
        runner.load(id).require_upload(now(runner.db), lease)
        return lease


def _write(
    request: Request, id: UUID, lease: UUID, data: bytes, digest: str, part: tuple[UUID, int] | None
) -> api.UploadPlan | None:
    try:
        with artifact_transaction(staff_engine(), configured_files()) as writer:
            runner = Runner(writer.db, _authorize(writer.db, request))
            run = runner.load(id)
            if part is None:
                return runner_results.store_manifest(writer, run, lease, data, digest)
            runner_results.store_part(writer, run, lease, data, digest, *part)
            return None
    except (IntegrityError, OSError, KeyError):
        raise ApiProblem(503, "unavailable") from None


async def _upload(
    request: Request, response: Response, id: UUID, part: tuple[UUID, int] | None = None
) -> api.UploadPlan | None:
    # Do not hold a connection or a bench lock while reading a slow client.
    # Verify ownership again in the transaction which durably stores the data.
    lease = await run_in_threadpool(_check_upload, request, response, id)
    media_type = "application/json" if part is None else "application/octet-stream"
    if request.headers.get("content-type", "").partition(";")[0].lower() != media_type:
        raise ApiProblem(415, "unsupported_media_type")
    digests = request.headers.getlist(api.DIGEST_HEADER)
    if len(digests) != 1:
        raise ApiProblem(422, "checksum_mismatch")
    data = bytearray()
    async for chunk in request.stream():
        if len(data) + len(chunk) > runner_results.MAX_BODY:
            raise ApiProblem(413, "payload_too_large")
        data.extend(chunk)
    return await run_in_threadpool(_write, request, id, lease, bytes(data), digests[0], part)


@router.put("/runs/{id}/manifest", operation_id="putManifest")
async def manifest(request: Request, response: Response, id: UUID) -> api.UploadPlan:
    plan = await _upload(request, response, id)
    assert plan
    return plan


@router.put("/runs/{id}/objects/{object}/parts/{index}", operation_id="putBlock", status_code=204)
async def block(
    request: Request, response: Response, id: UUID, object: UUID, index: int
) -> Response:
    await _upload(request, response, id, (object, index))
    return Response(status_code=204, headers=PRIVATE)


@router.post("/runs/{id}/complete", operation_id="completeRun")
def complete(request: Request, response: Response, id: UUID, body: api.Completion) -> api.Receipt:
    with _command(request, response) as runner:
        try:
            return runner_results.complete(runner.db, configured_files(), runner.load(id), body)
        except (IntegrityError, OSError, KeyError):
            raise ApiProblem(503, "unavailable") from None


def _physical_routes() -> None:
    for route in tuple(router.routes):
        if not isinstance(route, APIRoute) or "/monitors/" in route.path:
            continue
        assert route.operation_id and route.methods
        router.add_api_route(
            "/physical" + route.path.removeprefix(router.prefix),
            route.endpoint,
            methods=list(route.methods),
            response_model=route.response_model,
            status_code=route.status_code,
            operation_id=physical_operation(route.operation_id),
        )


_physical_routes()
