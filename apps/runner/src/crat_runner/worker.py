"""Single-run virtual K7 peer. stdin is the only command channel, stdout is framed."""

import sys
from hashlib import sha256
from time import monotonic_ns
from uuid import UUID

from crat_contracts import ipc
from crat_contracts.bundle import requires_phase_journal
from crat_contracts.measurements import ResultManifest
from crat_scenario.hardware import get_platform

from .bench import VirtualBench
from .bundle import pack_journal
from .demo import identify
from .execution import execute
from .resources import load_resources
from .simulation import Simulation


class Stop(Exception):
    def __init__(self, reason: ipc.StopReason):
        self.reason: ipc.StopReason = reason


def receive() -> ipc.WorkerCommand:
    try:
        return ipc.decode(ipc.WorkerCommand, sys.stdin.buffer.readline(ipc.FRAME_LIMIT + 1))
    except ValueError as exc:
        raise Stop("protocol_error") from exc


class Channel:
    def __init__(self, run_id: UUID):
        self.run_id = run_id
        self.sequence = 0
        self.deadline_ns = 0

    def emit(
        self, event: ipc.Stage | ipc.Iteration | ipc.Finished | ipc.Failed | ipc.Cancelled
    ) -> None:
        self.sequence += 1
        message = ipc.WorkerEvent(
            schema_version="1.0", run_id=self.run_id, sequence=self.sequence, event=event
        )
        sys.stdout.buffer.write(ipc.encode(message))
        sys.stdout.buffer.flush()

    def checkpoint(self, event: ipc.Stage | ipc.Iteration) -> None:
        self.emit(event)
        message = receive()
        if message.run_id != self.run_id:
            raise Stop("protocol_error")
        cmd = message.command
        if isinstance(cmd, ipc.Cancel):
            raise Stop(cmd.reason)
        expected = "flash" if event.kind == "prepared" else "continue"
        if not isinstance(cmd, ipc.Permit) or cmd.kind != expected or cmd.reply_to != self.sequence:
            raise Stop("protocol_error")
        self.deadline_ns = cmd.deadline_ns
        self.check()

    def check(self) -> None:
        if monotonic_ns() >= self.deadline_ns:
            raise Stop("lease_expired")

    def prepared(self) -> None:
        self.checkpoint(ipc.Stage(kind="prepared"))

    def executing(self) -> None:
        self.checkpoint(ipc.Stage(kind="executing"))

    def iteration(self, test: str, number: int) -> None:
        self.checkpoint(ipc.Iteration(kind="iteration", test=test, iteration=number))


def run(channel: Channel, request: ipc.Prepare) -> None:
    try:
        scenario, profile, firmware = load_resources(request)
        model = identify(get_platform(profile.target.platform), firmware)
        bench = VirtualBench(profile, scenario.requirements, Simulation(firmware=model))
    except Exception:
        channel.emit(ipc.Failed(kind="failed", code="invalid_resource"))
        return
    report = execute(scenario, bench, firmware, sha256=request.firmware_sha256, observer=channel)
    if report.status == "technical_error":
        channel.emit(ipc.Failed(kind="failed", code="execution_failed"))
        return
    bundle = pack_journal(
        report,
        channel.run_id,
        request.profile,
        phase_journal=requires_phase_journal(scenario.model),
    )
    if len(bundle.manifest) + sum(map(len, bundle.objects.values())) > request.max_result_bytes:
        channel.emit(ipc.Failed(kind="failed", code="result_limit"))
        return
    manifest = ResultManifest.model_validate_json(bundle.manifest)
    channel.check()
    channel.emit(
        ipc.Finished(
            kind="finished",
            manifest_bytes=len(bundle.manifest),
            manifest_sha256=sha256(bundle.manifest).hexdigest(),
        )
    )
    sys.stdout.buffer.write(bundle.manifest)
    for obj in manifest.objects:
        sys.stdout.buffer.write(bundle.objects[obj.object_id])
    sys.stdout.buffer.flush()


def main() -> int:
    try:
        first = receive()
        if not isinstance(first.command, ipc.Prepare):
            return 2
        channel = Channel(first.run_id)
        try:
            run(channel, first.command)
        except Stop as stop:
            if stop.reason == "protocol_error":
                channel.emit(ipc.Failed(kind="failed", code="protocol_error"))
            else:
                channel.emit(ipc.Cancelled(kind="cancelled", reason=stop.reason))
        except Exception:
            channel.emit(ipc.Failed(kind="failed", code="execution_failed"))
        return 0
    except (Stop, OSError):
        return 2


if __name__ == "__main__":
    sys.exit(main())
