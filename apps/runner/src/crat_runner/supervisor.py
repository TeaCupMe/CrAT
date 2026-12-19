"""Supervise one virtual run. Server I/O and lease credentials stay on this side."""

import asyncio
import os
import sys
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic_ns
from typing import Literal
from uuid import UUID

from crat_contracts import ipc
from crat_contracts.api import Assignment, Lease, RunSnapshot
from crat_contracts.bundle import Bundle, read_journal, requires_phase_journal
from crat_contracts.measurements import ResultManifest
from crat_contracts.runs import RunStatus

from .bench import Bench
from .resources import RunFiles

type FlashApproval = Callable[[], Awaitable[tuple[Lease, int] | None]]
type Outcome = ipc.StopReason | Literal["completed", "failed", "worker_exited"]
type RestartAction = Literal[
    "wait_for_server",
    "accepted",
    "resume_upload",
    "report_interruption",
    "diagnostics_only",
    "conflict",
]


def restart_action(
    assignment: Assignment,
    snapshot: RunSnapshot | None,
    manifest_sha256: str | None,
    *,
    sent_ns: int,
) -> RestartAction:
    """Reconcile a persisted run with a fresh K2 answer. Never restart an instrument step."""
    if snapshot is None:
        return "wait_for_server"
    run = snapshot.run
    if (run.id, run.bench_id, run.origin) != (
        assignment.run.id,
        assignment.run.bench_id,
        assignment.run.origin,
    ):
        return "conflict"
    if snapshot.receipt:
        if manifest_sha256 and snapshot.receipt.manifest_sha256 != manifest_sha256:
            return "conflict"
        return "accepted"
    if snapshot.lease is None:
        return "diagnostics_only"
    now = monotonic_ns()
    if snapshot.lease.lease_id != assignment.lease.lease_id or sent_ns > now:
        return "conflict"
    if now >= snapshot.lease.local_deadline_ns(sent_ns):
        return "wait_for_server"
    if manifest_sha256 is None:
        return "report_interruption"
    if run.status not in (RunStatus.EXECUTING, RunStatus.UPLOADING):
        return "conflict"
    return "resume_upload"


@dataclass(frozen=True)
class RunOutcome:
    status: Outcome
    events: tuple[ipc.WorkerEvent, ...]
    bundle: Bundle | None
    forced: bool
    recovered: bool


def recover_bench(bench: Bench) -> bool:
    """Use the controller's drivers after reaping the child. Failure blocks new work."""
    try:
        with bench:
            bench.cancel()
            for driver in bench.drivers.values():
                driver.safe_state()
            for driver in bench.drivers.values():
                driver.diagnose()
    except Exception:
        return False
    return True


async def _spawn(directory: Path) -> asyncio.subprocess.Process:
    # Use a fresh interpreter, never fork a copy of the authenticated controller.
    env: dict[str, str] = {}
    if sys.platform == "win32":
        env["SystemRoot"] = os.environ["SystemRoot"]
    return await asyncio.create_subprocess_exec(
        sys.executable,
        "-I",
        "-m",
        "crat_runner.worker",
        cwd=directory,
        env=env,
        close_fds=True,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        limit=ipc.FRAME_LIMIT,
    )


async def _read_bundle(
    reader: asyncio.StreamReader,
    run_id: UUID,
    request: ipc.Prepare,
    result: ipc.Finished,
    *,
    phase_journal: bool,
) -> Bundle:
    if result.manifest_bytes > request.max_result_bytes:
        raise ValueError("Manifest exceeds result limit")
    data = await reader.readexactly(result.manifest_bytes)
    if sha256(data).hexdigest() != result.manifest_sha256:
        raise ValueError("Corrupt manifest")
    manifest = ResultManifest.model_validate_json(data)
    if (
        manifest.run_id != run_id
        or manifest.hardware.profile != request.profile
        or sum(item.size_bytes for item in manifest.objects) + len(data) > request.max_result_bytes
    ):
        raise ValueError("Invalid result metadata")
    objects: dict[UUID, bytes] = {}
    for item in manifest.objects:
        blob = await reader.readexactly(item.size_bytes)
        if sha256(blob).hexdigest() != item.sha256:
            raise ValueError("Corrupt result object")
        objects[item.object_id] = blob
    journal = read_journal(objects, run_id, phase_journal=phase_journal)
    if (
        journal.run_id != run_id
        or journal.image_sha256 != request.firmware_sha256
        or journal.scenario_sha256 != request.scenario.sha256
        or journal.bindings != request.bindings
        or journal.hardware(request.profile) != manifest.hardware
        or journal.status == "technical_error"
    ):
        raise ValueError("Unexpected journal")
    return Bundle(data, objects)


class _Stop(Exception):
    def __init__(self, reason: ipc.StopReason):
        self.reason: ipc.StopReason = reason


class LocalRun:
    """Single-use manager for a K2 assignment. Drive renew/cancel on its event loop."""

    def __init__(
        self,
        assignment: Assignment,
        sent_ns: int,
        files: RunFiles,
        *,
        max_result_bytes: int,
        timeout_seconds: int,
        protocol_version: str = "1.0",
    ):
        self.run_id = assignment.run.id
        self._lease_id = assignment.lease.lease_id
        if sent_ns > monotonic_ns() or timeout_seconds <= 0:
            raise ValueError("Invalid local timing")
        self._lease_end = assignment.lease.local_deadline_ns(sent_ns)
        self._timeout_ns = timeout_seconds * 1_000_000_000
        self._files = files
        self._request = files.prepare(
            assignment, max_result_bytes, protocol_version=protocol_version
        )
        self._started = False
        self._cancel = asyncio.Event()
        self._events: list[ipc.WorkerEvent] = []

    def renew(self, lease: Lease, sent_ns: int) -> None:
        now = monotonic_ns()
        bound = lease.local_deadline_ns(sent_ns)
        if (
            lease.run_id != self.run_id
            or lease.lease_id != self._lease_id
            or sent_ns > now
            or now >= min(self._lease_end, bound)
            or self._cancel.is_set()
        ):
            raise ValueError("Wrong or expired lease")
        self._lease_end = max(self._lease_end, bound)

    def cancel(self) -> None:
        self._cancel.set()

    def _remaining(self) -> float:
        now = monotonic_ns()
        if self._cancel.is_set():
            raise _Stop("cancelled")
        if now >= self._lease_end:
            raise _Stop("lease_expired")
        if now >= self._end:
            raise _Stop("timeout")
        return (min(self._lease_end, self._end) - now) / 1_000_000_000

    def _command(self, cmd: ipc.Prepare | ipc.Permit | ipc.Cancel) -> bytes:
        return ipc.encode(ipc.WorkerCommand(schema_version="1.0", run_id=self.run_id, command=cmd))

    async def _exchange(
        self,
        process: asyncio.subprocess.Process,
        approve: FlashApproval,
        observe: Callable[[ipc.WorkerEvent], Awaitable[None] | None],
    ) -> Bundle | None:
        writer, reader = process.stdin, process.stdout
        assert writer and reader
        self._remaining()
        writer.write(self._command(self._request))
        await writer.drain()
        stage = "prepared"
        while True:
            line = await reader.readline()
            if not line:
                raise EOFError
            self._remaining()
            message = ipc.decode(ipc.WorkerEvent, line)
            event = message.event
            if message.run_id != self.run_id or message.sequence != len(self._events) + 1:
                raise ValueError("Wrong run or out-of-order event")
            if not isinstance(event, (ipc.Failed, ipc.Cancelled)):
                if event.kind != stage and not (stage == "iteration" and event.kind == "finished"):
                    raise ValueError("Unexpected execution stage")
            self._events.append(message)
            observed = observe(message)
            if observed is not None:
                await observed
            self._remaining()
            if isinstance(event, ipc.Cancelled):
                raise _Stop(event.reason)
            if isinstance(event, (ipc.Failed, ipc.Finished)):
                result = (
                    await _read_bundle(
                        reader,
                        self.run_id,
                        self._request,
                        event,
                        phase_journal=requires_phase_journal(self._files.lab.model),
                    )
                    if isinstance(event, ipc.Finished)
                    else None
                )
                if await reader.read(1):
                    raise ValueError("Data after terminal event")
                if await process.wait() != 0:
                    raise EOFError
                return result
            if event.kind == "prepared":
                try:
                    answer = await approve()
                except OSError as exc:
                    raise _Stop("flash_denied") from exc
                self._remaining()
                if answer is None:
                    raise _Stop("flash_denied")
                self.renew(*answer)
                stage = "executing"
            else:
                stage = "iteration"
            self._remaining()
            writer.write(
                self._command(
                    ipc.Permit(
                        kind="flash" if event.kind == "prepared" else "continue",
                        reply_to=message.sequence,
                        deadline_ns=min(self._end, self._lease_end),
                    )
                )
            )
            await writer.drain()

    async def _monitor(
        self,
        process: asyncio.subprocess.Process,
        approve: FlashApproval,
        observe: Callable[[ipc.WorkerEvent], Awaitable[None] | None],
    ) -> Bundle | None:
        exchange = asyncio.create_task(self._exchange(process, approve, observe))
        cancel = asyncio.create_task(self._cancel.wait())
        try:
            while True:
                done, _ = await asyncio.wait(
                    (exchange, cancel),
                    timeout=self._remaining(),
                    return_when=asyncio.FIRST_COMPLETED,
                )
                self._remaining()
                if exchange in done:
                    return exchange.result()
        finally:
            exchange.cancel()
            cancel.cancel()
            await asyncio.gather(exchange, cancel, return_exceptions=True)

    async def _stop(self, process: asyncio.subprocess.Process, reason: ipc.StopReason) -> bool:
        writer, reader = process.stdin, process.stdout
        assert writer and reader
        if process.returncode is None and not writer.is_closing():
            try:
                writer.write(self._command(ipc.Cancel(kind="cancel", reason=reason)))
            except (BrokenPipeError, ConnectionResetError):
                pass
        writer.close()

        async def reap() -> None:
            while await reader.read(ipc.FRAME_LIMIT):
                pass
            await process.wait()

        try:
            await asyncio.wait_for(reap(), timeout=1.0)
            return False
        except TimeoutError:
            if process.returncode is None:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
            await reap()
            return True

    async def run(
        self,
        approve: FlashApproval,
        recover: Callable[[], bool],
        *,
        observe: Callable[[ipc.WorkerEvent], Awaitable[None] | None] = lambda _: None,
    ) -> RunOutcome:
        if self._started:
            raise RuntimeError("An interrupted run cannot be resumed")
        self._started = True
        self._end = monotonic_ns() + self._timeout_ns
        result = None
        forced = False
        status: Outcome = "worker_exited"
        reason: ipc.StopReason = "protocol_error"
        try:
            self._remaining()
        except _Stop as stop:
            return RunOutcome(stop.reason, (), None, False, False)
        with TemporaryDirectory(prefix="crat-run-") as temp:
            directory = Path(temp)
            self._files.write(directory)
            process = await _spawn(directory)
            try:
                result = await self._monitor(process, approve, observe)
                status = "completed" if result else "failed"
            except _Stop as stop:
                reason = stop.reason
                status = reason
            except asyncio.CancelledError:
                reason = "cancelled"
                raise
            except (EOFError, ConnectionError):
                status = "worker_exited"
            except ValueError:
                status = "protocol_error"
            finally:
                forced = await self._stop(process, reason)
                try:
                    recovered = recover()
                except Exception:
                    recovered = False
        return RunOutcome(status, tuple(self._events), result, forced, recovered)
