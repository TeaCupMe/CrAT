"""Single-use PA1 K2 controller. Only the network process imports the HTTPS client."""

import asyncio
import sqlite3
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from hashlib import sha256
from importlib.metadata import version
from time import monotonic_ns
from uuid import UUID

from crat_contracts import api
from crat_contracts.attempts import VersionRef
from crat_contracts.bundle import Bundle, read_journal
from crat_contracts.common import Artifact
from crat_contracts.measurements import ResultManifest
from crat_contracts.rest import SUPPORTED
from crat_contracts.runs import RunStatus, StudentOrigin

from .claims import ClaimError, Expired, HTTPSClaims, Reservation
from .controller import NS, ActiveTransfer, LocalTransfer
from .pa1_exchange import IMAGE as IMAGE
from .pa1_exchange import PROFILE as PROFILE
from .pa1_exchange import SIZE as SIZE
from .pa1_exchange import LeaseCheck
from .pa1_exchange import PhysicalJob as PhysicalJob
from .supervisor import restart_action

SCENARIO = "7ee06bd04a24ecb953ebf564ed343305fe5f5bc60bbe10a1db02f62449e2c8e2"
DRIVERS = {"probe": "linux.openocd_jlink", "serial": "linux.cp210x", "host_gpio": "linux.gpio_v2"}


type Execute = Callable[[PhysicalJob, LeaseCheck, Callable[[], Awaitable[None]]], Awaitable[Bundle]]


def _auth(auth: api.RunnerCredentials) -> None:
    if (
        auth.protocol_version != "1.1"
        or auth.profile.sha256 != PROFILE
        or auth.profile.version != 1
    ):
        raise ClaimError("Expected a PA1 registration using protocol 1.1")


class PhysicalHTTPS(HTTPSClaims):
    """Never retry with the virtual or monitor endpoints."""

    def _request(
        self,
        credentials: api.RunnerCredentials | None,
        path: str,
        payload: bytes | None = None,
        *,
        put: bool = False,
        lease: UUID | None = None,
        download: VersionRef | Artifact | None = None,
        binary: bool = False,
    ) -> bytes | None:
        if credentials is not None:
            _auth(credentials)
        return super()._request(
            credentials,
            "/physical" + path,
            payload,
            put=put,
            lease=lease,
            download=download,
            binary=binary,
        )

    def register(self, request: api.Registration) -> api.RunnerCredentials:
        if request.supported_protocols != ("1.1",):
            raise ClaimError("Only physical protocol 1.1 is supported")
        auth = super().register(request)
        _auth(auth)
        return auth

    def heartbeat(
        self, credentials: api.RunnerCredentials, health: api.Heartbeat
    ) -> api.HeartbeatAck:
        ack = super().heartbeat(credentials, health)
        if ack.profile != credentials.profile or (
            health.state == "BUSY" and ack.action != "CONTINUE"
        ):
            raise ClaimError("Physical bench no longer approved")
        return ack


def _health(auth: api.RunnerCredentials, ready: bool | None) -> api.Heartbeat:
    channels = (
        ("host_gpio", "rpi_gpio", ("BCM27",)),
        ("serial", "usb_uart", ("USART1",)),
        ("probe", "jlink", ("SWD", "NRST")),
    )
    return api.Heartbeat(
        schema_version="1.0",
        runner_version=version("crat-runner"),
        supported_schemas=SUPPORTED.document_versions,
        supported_protocols=("1.1",),
        profile=auth.profile,
        state="INITIALIZING" if ready is None else "READY" if ready else "FAULTED",
        self_test="PENDING" if ready is None else "PASSED" if ready else "FAILED",
        instruments=tuple(
            api.InstrumentHealth(
                instrument=key,
                driver=driver,
                driver_version=version("crat-runner"),
                channels=labels,
                status="AVAILABLE",
            )
            for key, driver, labels in channels
        )
        if ready
        else (),
    )


def _validate(job: api.Assignment, bundle: Bundle, *, current: bool) -> None:
    manifest = ResultManifest.model_validate_json(bundle.manifest, strict=True)
    index = read_journal(bundle.objects, job.run.id, phase_journal=False)
    if (
        manifest.run_id != job.run.id
        or index.run_id != job.run.id
        or index.image_sha256 != IMAGE
        or index.scenario_sha256 != SCENARIO
        or index.clock_id != "linux.monotonic"
        or index.status != "completed"
        or current
        and index.runner_version != version("crat-runner")
        or any(d.virtual for d in index.devices)
        or {d.instrument: d.driver for d in index.devices} != DRIVERS
        or index.hardware(job.profile) != manifest.hardware
        or set(bundle.objects) != {a.object_id for a in manifest.objects}
        or any(
            len(bundle.objects[a.object_id]) != a.size_bytes
            or sha256(bundle.objects[a.object_id]).hexdigest() != a.sha256
            for a in manifest.objects
        )
    ):
        raise ValueError("Invalid physical evidence")
    rx = gpio = False
    for record in manifest.measurements:
        item = record.root
        if item.clock_id != index.clock_id:
            raise ValueError("Invalid measurement clock")
        if item.source.instrument == "host_gpio":
            if "uncalibrated_gpio" not in item.quality.warnings:
                raise ValueError("Missing GPIO uncertainty")
            gpio = True
        if item.kind == "uart_stream" and item.direction == "from_dut":
            if item.timestamp_granularity != "block":
                raise ValueError("Invalid UART timing")
            rx = True
    if not (rx and gpio):
        raise ValueError("Incomplete physical evidence")


@dataclass
class _Guard:
    """Callbacks have no reference to network credentials or the active controller."""

    lease_end: int
    timeout: int
    started: asyncio.Event = field(default_factory=asyncio.Event)
    approved: asyncio.Event = field(default_factory=asyncio.Event)
    stopped: bool = False

    @property
    def until_ns(self) -> int:
        return min(self.lease_end, self.timeout)

    def __call__(self) -> None:
        self.check()

    def check(self) -> None:
        if self.stopped or monotonic_ns() >= min(self.lease_end, self.timeout):
            self.stopped = True
            raise Expired("Physical execution stopped")

    async def executing(self) -> None:
        self.check()
        if self.started.is_set():
            self.stopped = True
            raise ClaimError("Duplicate execution transition")
        self.started.set()
        await self.approved.wait()
        self.check()


async def _invoke(execute: Execute, job: PhysicalJob, guard: _Guard) -> Bundle:
    guard.check()
    return await execute(job, guard, guard.executing)


class PhysicalController(LocalTransfer):
    """One dedicated SQLite file per registration. Never repeat a hardware callback."""

    def __init__(
        self,
        db: sqlite3.Connection,
        auth: api.RunnerCredentials,
        remote: HTTPSClaims,
        *,
        attempt_id: UUID,
        ready: Callable[[], bool],
        execute: Execute,
    ):
        _auth(auth)
        if (
            not isinstance(remote, PhysicalHTTPS)
            or type(attempt_id) is not UUID
            or not attempt_id.int
        ):
            raise ClaimError("Expected a pinned physical attempt")
        with db:
            tables = {
                row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")
            }
            if tables and "pa1_owner" not in tables:
                raise ClaimError("Physical state must be separate")
            db.execute("""CREATE TABLE IF NOT EXISTS pa1_owner (
                id INTEGER PRIMARY KEY CHECK(id=1),runner TEXT,bench TEXT,attempt TEXT,
                assigned TEXT,terminal TEXT)""")
            owner = (str(auth.runner_id), str(auth.bench_id), str(attempt_id))
            db.execute("INSERT OR IGNORE INTO pa1_owner VALUES (1,?,?,?,NULL,NULL)", owner)
            if tuple(db.execute("SELECT runner,bench,attempt FROM pa1_owner").fetchone()) != owner:
                raise ClaimError("Different physical registration")
        super().__init__(db, auth, remote)
        self.attempt_id = attempt_id
        self.ready = ready
        self.execute = execute

    def finish(self, state: api.RunSnapshot) -> str:
        with self.db:
            self.db.execute("UPDATE pa1_owner SET terminal=?", (state.run.status.value,))
            return super().finish(state)

    def _matches(self, job: api.Assignment) -> bool:
        return (
            isinstance(job.run.origin, StudentOrigin)
            and job.run.origin.attempt_id == self.attempt_id
            and job.run.bench_id == self.auth.bench_id
            and job.profile == self.auth.profile
            and job.profile.sha256 == PROFILE
            and job.scenario.sha256 == SCENARIO
            and (job.firmware.sha256, job.firmware.size_bytes) == (IMAGE, SIZE)
        )

    def once(self, *, poll: bool = True) -> str:
        active = self.client.active_run()
        assigned, terminal = self.db.execute("SELECT assigned,terminal FROM pa1_owner").fetchone()
        if active:
            if assigned and assigned != str(active):
                raise ClaimError("Physical run mismatch")
            return self._resume(active)
        if terminal:
            return str(terminal)
        if assigned:
            raise ClaimError("Physical run already consumed")
        self.spool.purge()
        self.pressure = self.spool.pressure()
        if sha256(self.remote.profile(self.auth)).hexdigest() != PROFILE:
            raise ClaimError("Invalid physical profile")
        healthy = self.pressure != "critical" and self.ready() is True
        health = _health(self.auth, healthy)
        ack = self.remote.heartbeat(self.auth, health)
        self.timing = ack.timing
        if ack.action != "CONTINUE":
            return ack.action
        if not healthy:
            return "STORAGE_FULL" if self.pressure == "critical" else "FAULTED"
        if not poll:
            return "READY"
        reservation = self.client.poll(health, ack)
        if not reservation:
            return "IDLE"
        job = reservation.assignment
        with self.db:
            if (
                self.db.execute(
                    "UPDATE pa1_owner SET assigned=? WHERE assigned IS NULL", (str(job.run.id),)
                ).rowcount
                != 1
            ):
                raise ClaimError("Physical run already consumed")
        transfer = ActiveTransfer(self, reservation, health, 0)
        transfer.maintain()
        transfer.progress("PREPARING")
        if not self._matches(job):
            return self.fail(job.lease, "PREPARING", "INVALID_FILE")
        for kind, digest in (("profile", PROFILE), ("scenario", SCENARIO), ("firmware", IMAGE)):
            transfer.maintain()
            data = self.remote.file(self.auth, job, kind)
            if sha256(data).hexdigest() != digest:
                return self.fail(job.lease, "PREPARING", "INVALID_FILE")
        if len(data) != SIZE or self.ready() is not True:
            return self.fail(job.lease, "PREPARING", "DEVICE_UNAVAILABLE")
        transfer.maintain()
        sent = monotonic_ns()
        old = transfer.reservation
        old.require_active(sent)
        lease = self.remote.flashing(self.auth, old.assignment.lease)
        old.require_active(monotonic_ns())
        if (
            lease.run_id != job.run.id
            or lease.lease_id != job.lease.lease_id
            or lease.server_time < old.assignment.lease.server_time
        ):
            raise ClaimError("Invalid physical permission")
        transfer.reservation = Reservation(
            job.model_copy(update={"lease": lease}), lease.local_deadline_ns(sent)
        )
        transfer.reservation.require_active(monotonic_ns())
        try:
            bundle = asyncio.run(
                self._run(transfer, PhysicalJob(job.run.id, self.attempt_id, job.profile, data))
            )
            _validate(job, bundle, current=True)
            self.store(job, bundle)
        except Exception:
            state = self.remote.snapshot(self.auth, job.run.id)
            if not state.lease:
                return self.finish(state)
            code = "FLASH_FAILED" if state.run.status == RunStatus.FLASHING else "EXECUTION_FAILED"
            return self.fail(state.lease, state.run.status.value, code)
        return transfer.upload(bundle, True)

    async def _run(self, transfer: ActiveTransfer, job: PhysicalJob) -> Bundle:
        guard = _Guard(transfer.reservation.deadline_ns, monotonic_ns() + 120 * NS)
        work = asyncio.create_task(_invoke(self.execute, job, guard))
        start = asyncio.create_task(guard.started.wait())
        try:
            while not work.done():
                guard.check()
                due = min(
                    transfer.next_renewal, transfer.next_heartbeat, guard.lease_end, guard.timeout
                )
                pending = {work} if guard.approved.is_set() else {work, start}
                done, _ = await asyncio.wait(
                    pending,
                    timeout=max(0, (due - monotonic_ns()) / NS),
                    return_when=asyncio.FIRST_COMPLETED,
                )
                guard.check()
                if start in done:
                    await asyncio.to_thread(transfer.progress, "EXECUTING")
                    guard.check()
                    guard.approved.set()
                if not done:
                    await asyncio.to_thread(transfer.maintain)
                    guard.check()
                    guard.lease_end = transfer.reservation.deadline_ns
            guard.check()
            bundle = work.result()
            if not guard.approved.is_set():
                raise ClaimError("No execution transition")
            return bundle
        finally:
            guard.stopped = True
            work.cancel()
            start.cancel()
            await asyncio.gather(work, start, return_exceptions=True)

    def _resume(self, run_id: UUID) -> str:
        sent = monotonic_ns()
        state = self.remote.snapshot(self.auth, run_id)
        if not state.lease:
            return self.finish(state)
        lease = state.lease
        if monotonic_ns() >= lease.local_deadline_ns(sent):
            raise Expired("Stale physical snapshot")
        try:
            saved = self.spool.load(lease)
            if saved is None:
                return self.fail(lease, state.run.status.value, "RUNNER_RESTARTED")
            job, bundle = saved
            digest = sha256(bundle.manifest).hexdigest()
            if (
                not self._matches(job)
                or restart_action(job, state, digest, sent_ns=sent) != "resume_upload"
            ):
                raise ValueError("Wrong physical assignment")
            _validate(job, bundle, current=False)
        except ValueError:
            return self.fail(lease, state.run.status.value, "UPLOAD_FAILED")
        active = ActiveTransfer(
            self,
            Reservation(job, lease.local_deadline_ns(sent)),
            _health(self.auth, None),
            state.last_sequence,
        )
        return active.upload(bundle, state.run.status == RunStatus.EXECUTING)
