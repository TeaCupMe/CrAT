"""K2 controller for a deliberately virtual bench. No credential crosses the K7 boundary."""

import asyncio
import json
import sqlite3
from collections.abc import Callable
from hashlib import sha256
from importlib.metadata import version
from time import monotonic_ns
from typing import Literal
from uuid import UUID

from crat_contracts import api, ipc
from crat_contracts.bundle import Bundle
from crat_contracts.hardware import HardwareProfile
from crat_contracts.measurements import ResultManifest
from crat_contracts.rest import SUPPORTED
from crat_contracts.runs import RunStatus
from crat_scenario.check_hardware import parse_document
from crat_scenario.hardware import get_platform

from .bench import VirtualBench
from .claims import ClaimClient, ClaimError, HTTPSClaims, Rejected, Reservation
from .demo import identify
from .diagnostic import diagnose, lab_requirements
from .resources import RunFiles
from .supervisor import LocalRun, recover_bench, restart_action

MAX_RESULT = 16 * 1024 * 1024
NS = 1_000_000_000


def _heartbeat(
    auth: api.RunnerCredentials, instruments: tuple[api.InstrumentHealth, ...] | None = None
) -> api.Heartbeat:
    return api.Heartbeat(
        schema_version="1.0",
        runner_version=version("crat-runner"),
        supported_schemas=SUPPORTED.document_versions,
        supported_protocols=SUPPORTED.runner_protocols,
        profile=auth.profile,
        state="INITIALIZING" if instruments is None else "READY",
        self_test="PENDING" if instruments is None else "PASSED",
        instruments=instruments or (),
    )


def health(auth: api.RunnerCredentials, profile: HardwareProfile) -> api.Heartbeat:
    if auth.profile.version != profile.version or diagnose(profile, "normal")["status"] != "ok":
        raise ClaimError("Virtual self-test failed")
    bench = VirtualBench(profile, lab_requirements(profile))
    return _heartbeat(
        auth,
        tuple(
            api.InstrumentHealth(
                instrument=item.instrument,
                driver=profile.instruments[item.instrument].driver,
                driver_version=item.driver_version,
                channels=item.channels,
                status="AVAILABLE",
            )
            for item in bench.hardware(auth.profile).instruments
        ),
    )


class Controller:
    """Single owner of a check_same_thread=False journal. All access is serialized."""

    def __init__(
        self,
        db: sqlite3.Connection,
        auth: api.RunnerCredentials,
        remote: HTTPSClaims,
        *,
        save_identity: Callable[[api.RunnerCredentials], None] | None = None,
    ):
        self.save_identity = save_identity
        self.db = db
        self.auth = auth
        self.remote = remote
        self.client = ClaimClient(db, auth, remote)
        self.timing = auth.timing
        with db:
            db.execute("""CREATE TABLE IF NOT EXISTS uploads(
                run TEXT PRIMARY KEY, job TEXT NOT NULL, manifest BLOB NOT NULL
            )""")
            db.execute("""CREATE TABLE IF NOT EXISTS upload_objects(
                run TEXT NOT NULL, object TEXT NOT NULL, data BLOB NOT NULL,
                PRIMARY KEY (run, object)
            )""")

    def store(self, job: api.Assignment, bundle: Bundle) -> None:
        # Never persist credentials, lease IDs or a deadline from the previous boot.
        with self.db:
            key = str(job.run.id)
            self.db.execute(
                "INSERT INTO uploads VALUES (?,?,?)",
                (key, job.model_dump_json(exclude={"lease"}), bundle.manifest),
            )
            self.db.executemany(
                "INSERT INTO upload_objects VALUES (?,?,?)",
                ((key, str(obj), data) for obj, data in bundle.objects.items()),
            )

    def finish(self, state: api.RunSnapshot) -> str:
        key = (str(state.run.id),)
        if state.receipt:
            row = self.db.execute("SELECT manifest FROM uploads WHERE run=?", key).fetchone()
            if not row or sha256(row[0]).hexdigest() != state.receipt.manifest_sha256:
                raise ClaimError("Receipt does not match local result")
            with self.db:
                self.db.execute("DELETE FROM upload_objects WHERE run=?", key)
                self.db.execute("DELETE FROM uploads WHERE run=?", key)
                self.client.confirm_terminal(state)
        else:
            self.client.confirm_terminal(state)
        return state.run.status.value

    def fail(self, lease: api.Lease, stage: str, code: str) -> str:
        failure = api.RunFailure.model_validate(
            {
                "schema_version": "1.0",
                "lease_id": lease.lease_id,
                "stage": stage,
                "code": code,
            }
        )
        return self.finish(self.remote.fail(self.auth, lease.run_id, failure))

    def _diagnose(self, auth: api.RunnerCredentials) -> tuple[HardwareProfile, api.Heartbeat]:
        try:
            profile = parse_document(self.remote.profile(auth).decode(), HardwareProfile)
            return profile, health(auth, profile)
        except ValueError:
            raise ClaimError("Invalid virtual profile") from None

    def once(self, *, poll: bool = True) -> str:
        active = self.client.active_run()
        if active:
            return self._resume(active)
        try:
            profile, ready = self._diagnose(self.auth)
        except Rejected as error:
            if error.status != 404:
                raise
            # The operator may have reassigned the bench while the service was offline.
            profile, ready = None, _heartbeat(self.auth)
        ack = self.remote.heartbeat(self.auth, ready)
        self.timing = ack.timing
        if ack.action != "CONTINUE":
            if ack.action == "RELOAD_PROFILE":
                updated = self.auth.model_copy(
                    update={"profile": ack.profile, "timing": ack.timing}
                )
                # Verify the assigned source and run a self-test before changing durable state.
                self._diagnose(updated)
                if self.save_identity:
                    self.save_identity(updated)
                self.auth = self.client.credentials = updated
            return ack.action
        if profile is None or ack.profile != self.auth.profile:
            raise ClaimError("No verified profile for this heartbeat")
        if not poll:
            return "READY"
        reservation = self.client.poll(ready, ack)
        if reservation is None:
            return "IDLE"
        return _Active(self, reservation, ready, 0).execute(profile)

    def _resume(self, run_id: UUID) -> str:
        sent = monotonic_ns()
        state = self.remote.snapshot(self.auth, run_id)
        if state.lease is None:
            return self.finish(state)
        key = (str(run_id),)
        row = self.db.execute("SELECT job,manifest FROM uploads WHERE run=?", key).fetchone()
        if not row:
            return self.fail(state.lease, state.run.status.value, "RUNNER_RESTARTED")
        job = api.Assignment.model_validate(json.loads(row[0]) | {"lease": state.lease})
        digest = sha256(row[1]).hexdigest()
        if restart_action(job, state, digest, sent_ns=sent) != "resume_upload":
            raise ClaimError("Cannot resume this upload")
        rows = self.db.execute("SELECT object,data FROM upload_objects WHERE run=?", key)
        bundle = Bundle(row[1], {UUID(obj): data for obj, data in rows})
        manifest = ResultManifest.model_validate_json(bundle.manifest)
        if manifest.run_id != run_id or any(
            item.object_id not in bundle.objects
            or sha256(bundle.objects[item.object_id]).hexdigest() != item.sha256
            for item in manifest.objects
        ):
            return self.fail(state.lease, state.run.status.value, "UPLOAD_FAILED")
        profile = parse_document(
            self.remote.file(self.auth, job, "profile").decode(), HardwareProfile
        )
        reservation = Reservation(job, state.lease.local_deadline_ns(sent))
        active = _Active(self, reservation, health(self.auth, profile), state.last_sequence)
        return active.upload(bundle, state.run.status == RunStatus.EXECUTING)


class _Active:
    def __init__(
        self, owner: Controller, reservation: Reservation, ready: api.Heartbeat, sequence: int
    ):
        self.owner = owner
        self.remote = owner.remote
        self.auth = owner.auth
        self.reservation = reservation
        self.job = reservation.assignment
        self.sequence = sequence
        self.busy = ready.model_copy(update={"state": "BUSY", "run_id": self.job.run.id})
        self.next_heartbeat = monotonic_ns()
        self.next_renewal = min(
            monotonic_ns() + owner.timing.renewal_seconds * NS,
            reservation.deadline_ns - owner.timing.renewal_seconds * NS,
        )
        self.next_progress = 0

    def maintain(self) -> tuple[api.Lease, int] | None:
        renewed = None
        self.reservation.require_active(monotonic_ns())
        if monotonic_ns() >= self.next_renewal:
            sent = monotonic_ns()
            self.reservation = self.owner.client.renew(self.reservation, self.remote.renew)
            self.next_renewal = sent + self.owner.timing.renewal_seconds * NS
            renewed = self.reservation.assignment.lease, sent
        if monotonic_ns() >= self.next_heartbeat:
            self.next_heartbeat = monotonic_ns() + self.owner.timing.heartbeat_seconds * NS
            ack = self.remote.heartbeat(self.auth, self.busy)
            if ack.action == "STOP":
                raise ClaimError("Stopped by operator")
        self.reservation.require_active(monotonic_ns())
        return renewed

    def progress(
        self,
        stage: Literal["PREPARING", "EXECUTING", "UPLOADING"],
        iteration: ipc.Iteration | None = None,
    ) -> None:
        self.sequence += 1
        update = api.Progress(
            schema_version="1.0",
            lease_id=self.job.lease.lease_id,
            sequence=self.sequence,
            status=stage,
            test=iteration.test if iteration else None,
            iteration=iteration.iteration if iteration else None,
        )
        self.remote.progress(self.auth, self.job.run.id, update)

    def execute(self, profile: HardwareProfile) -> str:
        self.maintain()
        self.progress("PREPARING")
        try:
            image = self.remote.file(self.auth, self.job, "firmware")
            identify(get_platform(profile.target.platform), image)
            self.maintain()
            files = RunFiles(
                self.remote.file(self.auth, self.job, "scenario"),
                self.remote.file(self.auth, self.job, "profile"),
                image,
            )
            self.maintain()
            lease = self.reservation.assignment.lease
            start = self.reservation.deadline_ns - lease.local_deadline_ns(0)
            local = LocalRun(
                self.reservation.assignment,
                start,
                files,
                max_result_bytes=MAX_RESULT,
                timeout_seconds=120,
            )
        except ValueError:
            return self.owner.fail(self.job.lease, "PREPARING", "INVALID_FILE")
        bench = VirtualBench(profile, lab_requirements(profile))
        bundle = asyncio.run(self._run(local, bench))
        if bundle is None:
            state = self.remote.snapshot(self.auth, self.job.run.id)
            if not state.lease:
                return self.owner.finish(state)
            return self.owner.fail(state.lease, state.run.status.value, "EXECUTION_FAILED")
        self.owner.store(self.job, bundle)
        return self.upload(bundle, True)

    async def _run(self, local: LocalRun, bench: VirtualBench) -> Bundle | None:
        async def approve() -> tuple[api.Lease, int]:
            sent = monotonic_ns()
            self.reservation.require_active(sent)
            lease = await asyncio.to_thread(self.remote.flashing, self.auth, self.job.lease)
            return lease, sent

        async def observe(message: ipc.WorkerEvent) -> None:
            event = message.event
            if event.kind == "executing":
                await asyncio.to_thread(self.progress, "EXECUTING")
            if isinstance(event, ipc.Iteration) and monotonic_ns() >= self.next_progress:
                await asyncio.to_thread(self.progress, "EXECUTING", event)
                self.next_progress = monotonic_ns() + self.owner.timing.progress_seconds * NS

        task = asyncio.create_task(
            local.run(approve, lambda: recover_bench(bench), observe=observe)
        )
        try:
            while not task.done():
                delay = (min(self.next_renewal, self.next_heartbeat) - monotonic_ns()) / NS
                if not (await asyncio.wait([task], timeout=max(0, delay)))[0]:
                    # Keep the IPC watchdog responsive even during a stalled TLS request.
                    # No other task touches SQLite while we wait for the renewal.
                    updated = await asyncio.to_thread(self.maintain)
                    if updated and not task.done():
                        local.renew(*updated)
            outcome = task.result()
            return outcome.bundle if outcome.recovered else None
        finally:
            if not task.done():
                local.cancel()
                await asyncio.gather(task, return_exceptions=True)

    def upload(self, bundle: Bundle, advance: bool) -> str:
        self.maintain()
        if advance:
            self.progress("UPLOADING")
        self.maintain()
        lease = self.job.lease
        missing = self.remote.manifest(self.auth, lease, bundle.manifest)
        for (key, index), (start, end) in missing.items():
            self.maintain()
            self.remote.part(self.auth, lease, key, index, bundle.objects[key][start:end])
        self.maintain()
        self.remote.complete(self.auth, lease, sha256(bundle.manifest).hexdigest())
        state = self.remote.snapshot(self.auth, lease.run_id)
        if not state.receipt:
            raise ClaimError("Missing terminal receipt")
        return self.owner.finish(state)
