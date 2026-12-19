"""K7 over actual OS pipes and a fresh interpreter per run."""

import asyncio
import json
import os
import subprocess
import sys
from dataclasses import replace
from datetime import timedelta
from hashlib import sha256
from pathlib import Path
from time import monotonic_ns
from typing import Any
from uuid import uuid4

import pytest

from crat_contracts import ipc
from crat_contracts.api import Assignment, Lease, Receipt, RunSnapshot
from crat_contracts.hardware import HardwareProfile
from crat_contracts.runs import RunStatus
from crat_runner import supervisor
from crat_runner.bench import VirtualBench
from crat_runner.demo import samples
from crat_runner.resources import RunFiles, load_resources
from crat_runner.simulation import Failure, Firmware, Simulation
from crat_runner.supervisor import LocalRun, recover_bench, restart_action
from crat_scenario import parse_scenario
from crat_scenario.check_hardware import parse_document
from crat_scenario.hardware import get_platform
from crat_server.analysis.bundle import analyze_bundle

ROOT = Path(__file__).resolve().parents[2] / "examples"
RUNNER = json.loads((ROOT / "contracts/runner.json").read_bytes())
# The seven-byte K2 example is a wire fixture, not an executable lab image.
IMAGE = samples(get_platform("stm32f103c8t6"))[Firmware.REFERENCE]
WIRE = Assignment.model_validate(RUNNER["assignment"])
ASSIGNMENT = WIRE.model_copy(
    update={
        "firmware": WIRE.firmware.model_copy(
            update={"size_bytes": len(IMAGE), "sha256": sha256(IMAGE).hexdigest()}
        )
    }
)
FILES = RunFiles(
    (ROOT / "scenarios/uart_gpio_control.yaml").read_bytes(),
    (ROOT / "profiles/bluepill_basic.yaml").read_bytes(),
    IMAGE,
)
LAB = parse_scenario(FILES.scenario.decode())
PROFILE = parse_document(FILES.profile.decode(), HardwareProfile)
LIMIT = 1024 * 1024


def controller(limit: int = LIMIT) -> LocalRun:
    return LocalRun(ASSIGNMENT, monotonic_ns(), FILES, max_result_bytes=limit, timeout_seconds=30)


async def approved() -> tuple[Lease, int]:
    return ASSIGNMENT.lease, monotonic_ns()


async def denied() -> None:
    return None


def test_reconcile_after_manager_restart_never_reissues_flash() -> None:
    accepted = RunSnapshot.model_validate(RUNNER["snapshot"])
    assert accepted.receipt
    digest = accepted.receipt.manifest_sha256
    sent = monotonic_ns()

    def decide(state: RunSnapshot | None, manifest: str | None = digest) -> str:
        return restart_action(ASSIGNMENT, state, manifest, sent_ns=sent)

    assert decide(None) == "wait_for_server"
    assert decide(accepted) == "accepted"
    assert decide(accepted, "0" * 64) == "conflict"

    def at(status: RunStatus, lease: Lease | None) -> RunSnapshot:
        return RunSnapshot(
            schema_version="1.0",
            run=accepted.run.model_copy(update={"status": status}),
            lease=lease,
            last_sequence=3,
        )

    assert decide(at(RunStatus.EXPIRED, None)) == "diagnostics_only"
    assert decide(at(RunStatus.CANCELLED, None)) == "diagnostics_only"
    assert decide(at(RunStatus.FLASHING, ASSIGNMENT.lease), None) == "report_interruption"
    assert decide(at(RunStatus.PREPARING, ASSIGNMENT.lease)) == "conflict"
    uploading = at(RunStatus.UPLOADING, ASSIGNMENT.lease)
    assert decide(uploading) == "resume_upload"
    assert (
        restart_action(ASSIGNMENT, uploading, digest, sent_ns=sent - 60_000_000_000)
        == "wait_for_server"
    )
    other = ASSIGNMENT.lease.model_copy(update={"lease_id": uuid4()})
    assert decide(at(RunStatus.EXECUTING, other)) == "conflict"


def test_virtual_run_delivers_k3_bundle_and_progress() -> None:
    events: list[ipc.WorkerEvent] = []
    run = controller()
    bench = VirtualBench(PROFILE, LAB.requirements)
    bench.dut.reset(hold=False)
    result = asyncio.run(run.run(approved, lambda: recover_bench(bench), observe=events.append))
    assert result.status == "completed" and result.recovered and not result.forced
    assert result.bundle and bench.dut.in_reset
    assert tuple(events) == result.events
    assert [e.sequence for e in events] == list(range(1, 9))
    assert [e.event.kind for e in events] == [
        "prepared",
        "executing",
        *(["iteration"] * 5),
        "finished",
    ]
    assert [e.event.test for e in events if isinstance(e.event, ipc.Iteration)] == [
        t.id for t in LAB.model.tests
    ]
    receipt = Receipt(
        schema_version="1.0",
        run_id=run.run_id,
        accepted_at=ASSIGNMENT.lease.server_time,
        manifest_sha256=sha256(result.bundle.manifest).hexdigest(),
    )
    analysis = analyze_bundle(result.bundle, ASSIGNMENT, receipt, LAB, FILES.profile)
    assert len(analysis.metrics) == 28
    with pytest.raises(RuntimeError, match="resumed"):
        asyncio.run(run.run(approved, lambda: True))


def test_no_flash_before_approval_and_no_work_after_cancel() -> None:
    refused = asyncio.run(controller().run(denied, lambda: True))
    assert refused.status == "flash_denied" and not refused.forced
    assert [e.event.kind for e in refused.events] == ["prepared"]
    run = controller()

    def stop(message: ipc.WorkerEvent) -> None:
        if message.event.kind == "iteration":
            run.cancel()

    stopped = asyncio.run(run.run(approved, lambda: True, observe=stop))
    assert stopped.status == "cancelled" and stopped.recovered and not stopped.forced
    assert stopped.bundle is None
    assert [e.event.kind for e in stopped.events] == ["prepared", "executing", "iteration"]


def test_expiry_at_permission_boundary_and_wrong_renewal(monkeypatch: pytest.MonkeyPatch) -> None:
    now = monotonic_ns()
    run = LocalRun(ASSIGNMENT, now, FILES, max_result_bytes=LIMIT, timeout_seconds=100)
    with pytest.raises(ValueError):
        run.renew(ASSIGNMENT.lease.model_copy(update={"lease_id": uuid4()}), now)
    with pytest.raises(ValueError):
        run.renew(ASSIGNMENT.lease.model_copy(update={"run_id": uuid4()}), now)

    def expire(event: ipc.WorkerEvent) -> None:
        if event.event.kind == "executing":
            monkeypatch.setattr(
                supervisor, "monotonic_ns", lambda: ASSIGNMENT.lease.local_deadline_ns(now)
            )

    async def approve() -> tuple[Lease, int]:
        return ASSIGNMENT.lease, now

    stopped = asyncio.run(run.run(approve, lambda: True, observe=expire))
    assert stopped.status == "lease_expired" and stopped.bundle is None and stopped.recovered
    assert [e.event.kind for e in stopped.events] == ["prepared", "executing"]
    with pytest.raises(ValueError):
        run.renew(ASSIGNMENT.lease, now)


def test_bad_input_rejected_on_both_sides(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("profile", "scenario", "firmware"):
        with pytest.raises(ValueError):
            replace(FILES, **{name: b"changed"}).prepare(ASSIGNMENT, LIMIT)
    original = RunFiles.write

    def corrupt(files: RunFiles, directory: Path) -> None:
        original(files, directory)
        (directory / "firmware.bin").write_bytes(b"changed")

    monkeypatch.setattr(RunFiles, "write", corrupt)
    outcome = asyncio.run(controller().run(approved, lambda: True))
    assert outcome.status == "failed" and outcome.bundle is None
    assert outcome.events[0].event == ipc.Failed(kind="failed", code="invalid_resource")


def test_size_limit_and_failed_recovery() -> None:
    bench = VirtualBench(
        PROFILE, LAB.requirements, Simulation(failure=Failure("probe", "diagnose"))
    )
    outcome = asyncio.run(controller(1024).run(approved, lambda: recover_bench(bench)))
    assert outcome.status == "failed" and not outcome.recovered and not outcome.bundle
    assert outcome.events[-1].event == ipc.Failed(kind="failed", code="result_limit")


def peer(monkeypatch: pytest.MonkeyPatch, program: str) -> list[asyncio.subprocess.Process]:
    # Replace only the test peer, preserving the supervisor's cwd, env, pipes and handle policy.
    original = asyncio.create_subprocess_exec
    children: list[asyncio.subprocess.Process] = []

    async def launch(*args: str, **kwargs: Any) -> asyncio.subprocess.Process:
        assert args == (sys.executable, "-I", "-m", "crat_runner.worker")
        assert kwargs["close_fds"] is True
        child = await original(*args[:2], "-c", program, **kwargs)
        children.append(child)
        return child

    monkeypatch.setattr(asyncio, "create_subprocess_exec", launch)
    return children


@pytest.mark.parametrize("mode", ["cancel", "expired", "stale", "continue", "eof"])
def test_worker_requires_a_matching_live_flash_permit(mode: str, tmp_path: Path) -> None:
    FILES.write(tmp_path)
    run_id = ASSIGNMENT.run.id
    prepare = ipc.WorkerCommand(
        schema_version="1.0", run_id=run_id, command=FILES.prepare(ASSIGNMENT, LIMIT)
    )
    data = ipc.encode(prepare)
    if mode != "eof":
        cmd = (
            ipc.Cancel(kind="cancel", reason="cancelled")
            if mode == "cancel"
            else ipc.Permit(
                kind="continue" if mode == "continue" else "flash",
                reply_to=2 if mode == "stale" else 1,
                deadline_ns=1 if mode == "expired" else monotonic_ns() + 60_000_000_000,
            )
        )
        data += ipc.encode(ipc.WorkerCommand(schema_version="1.0", run_id=run_id, command=cmd))
    response = subprocess.run(
        [sys.executable, "-I", "-m", "crat_runner.worker"],
        cwd=tmp_path,
        close_fds=True,
        env={"SystemRoot": os.environ["SystemRoot"]} if os.name == "nt" else {},
        input=data,
        capture_output=True,
        timeout=20,
        check=True,
    )
    prepared, end = [
        ipc.decode(ipc.WorkerEvent, line) for line in response.stdout.splitlines(keepends=True)
    ]
    assert prepared.event.kind == "prepared" and prepared.sequence == 1
    assert end.run_id == run_id and end.sequence == 2
    if mode in ("cancel", "expired"):
        assert end.event == ipc.Cancelled(
            kind="cancelled", reason="cancelled" if mode == "cancel" else "lease_expired"
        )
    else:
        assert end.event == ipc.Failed(kind="failed", code="protocol_error")


def test_server_renewal_and_independent_local_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    start = monotonic_ns()
    now = start
    monkeypatch.setattr(supervisor, "monotonic_ns", lambda: now)
    run = LocalRun(ASSIGNMENT, start, FILES, max_result_bytes=LIMIT, timeout_seconds=80)

    def advance(message: ipc.WorkerEvent) -> None:
        nonlocal now
        if message.event.kind == "prepared":
            now = start + 40_000_000_000
            run.renew(
                ASSIGNMENT.lease.model_copy(
                    update={
                        "server_time": ASSIGNMENT.lease.server_time + timedelta(seconds=40),
                        "expires_at": ASSIGNMENT.lease.expires_at + timedelta(seconds=40),
                    }
                ),
                now,
            )
        elif message.event.kind == "executing":
            now = start + 60_000_000_000
        elif message.event.kind == "iteration":
            now = start + 80_000_000_000

    result = asyncio.run(run.run(approved, lambda: True, observe=advance))
    assert result.status == "timeout" and result.events[-1].event.kind == "iteration"
    assert not result.bundle and result.recovered


def test_tampered_result_is_discarded(monkeypatch: pytest.MonkeyPatch) -> None:
    children = peer(
        monkeypatch,
        """
from crat_runner import worker
original=worker.pack_journal
def changed(*args, **kwargs):
    bundle=original(*args, **kwargs)
    key=next(iter(bundle.objects))
    bundle.objects[key]=b'X'*len(bundle.objects[key])
    return bundle
worker.pack_journal=changed
raise SystemExit(worker.main())
""",
    )
    outcome = asyncio.run(controller().run(approved, lambda: True))
    assert outcome.status == "protocol_error" and outcome.bundle is None and outcome.recovered
    assert children[0].returncode is not None


def test_no_credential_inheritance(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    marker = "canary-" + uuid4().hex
    monkeypatch.setenv("CRAT_RUNNER_TOKEN", marker)
    secret = tmp_path / "secret"
    secret.write_text(marker, encoding="utf8")
    with secret.open("rb") as stream:
        os.set_inheritable(stream.fileno(), True)
        fd = stream.fileno()
        check = f"""
import os,sys
from pathlib import Path
assert 'CRAT_RUNNER_TOKEN' not in os.environ
assert set(os.listdir())=={{'scenario.yaml','profile.yaml','firmware.bin'}}
assert all(b'canary-' not in p.read_bytes() for p in Path('.').iterdir())
if os.name=='posix':
    try:
        os.fstat({fd})
    except OSError:
        pass
    else:
        raise AssertionError('inherited descriptor')
from crat_runner.worker import main
raise SystemExit(main())
"""
        children = peer(monkeypatch, check)
        result = asyncio.run(controller().run(approved, lambda: True))
    assert children[0].returncode == 0 and result.status == "completed"
    assert marker not in repr(result)
    assert str(ASSIGNMENT.lease.lease_id) not in repr(result)


@pytest.mark.parametrize(
    "mode", ["hung", "crashed", "wrong_run", "sequence", "oversized", "truncated"]
)
def test_abnormal_peer_is_reaped_before_recovery(
    monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    program = """
import json,sys,time,os
line=sys.stdin.buffer.readline()
request=json.loads(line)
message=dict(schema_version='1.0',run_id=request['run_id'],sequence=1,event={'kind':'prepared'})
"""
    program += {
        "hung": "print(json.dumps(message),flush=True);time.sleep(40)",
        "crashed": "os._exit(7)",
        "wrong_run": "message['run_id']='0'*32;print(json.dumps(message))",
        "sequence": "message['sequence']=2;print(json.dumps(message))",
        "oversized": "print('x'*70000)",
        "truncated": "sys.stdout.write('{')",
    }[mode]
    children = peer(monkeypatch, program)
    run = controller()

    def observe(_: ipc.WorkerEvent) -> None:
        run.cancel()

    def recover() -> bool:
        return children[0].returncode is not None

    outcome = asyncio.run(run.run(approved, recover, observe=observe))
    assert outcome.recovered and outcome.bundle is None
    assert outcome.forced == (mode == "hung")
    assert outcome.status == {"hung": "cancelled", "crashed": "worker_exited"}.get(
        mode, "protocol_error"
    )


def test_f411_ipc_and_cross_target_image_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    image = samples(get_platform("stm32f411ceu6"))[Firmware.REFERENCE]
    artifact = ASSIGNMENT.firmware.model_copy(update={"sha256": sha256(image).hexdigest()})
    wrong = replace(FILES, firmware=image)
    with pytest.raises(ValueError, match="стека"):
        wrong.prepare(ASSIGNMENT.model_copy(update={"firmware": artifact}), LIMIT)

    # A valid hash from the manager is insufficient if the vectors don't fit the target.
    monkeypatch.chdir(tmp_path)
    wrong.write(tmp_path)
    request = FILES.prepare(ASSIGNMENT, LIMIT)
    with pytest.raises(ValueError, match="стека"):
        load_resources(request.model_copy(update={"firmware_sha256": artifact.sha256}))

    files = RunFiles(
        (ROOT / "scenarios/uart_gpio_control_f411.yaml").read_bytes(),
        (ROOT / "profiles/blackpill_basic.yaml").read_bytes(),
        image,
    )
    job = ASSIGNMENT.model_copy(
        update={
            "firmware": artifact,
            "profile": ASSIGNMENT.profile.model_copy(
                update={"id": uuid4(), "sha256": sha256(files.profile).hexdigest()}
            ),
            "scenario": ASSIGNMENT.scenario.model_copy(
                update={"id": uuid4(), "sha256": sha256(files.scenario).hexdigest()}
            ),
        }
    )
    run = LocalRun(job, monotonic_ns(), files, max_result_bytes=LIMIT, timeout_seconds=30)
    result = asyncio.run(run.run(approved, lambda: True))
    assert result.status == "completed" and result.bundle
    receipt = Receipt(
        schema_version="1.0",
        run_id=run.run_id,
        accepted_at=job.lease.server_time,
        manifest_sha256=sha256(result.bundle.manifest).hexdigest(),
    )
    lab = parse_scenario(files.scenario.decode())
    assert len(analyze_bundle(result.bundle, job, receipt, lab, files.profile).metrics) == 28


def test_unknown_image_never_gets_virtual_flash_approval() -> None:
    image = IMAGE[:-1] + b"x"
    artifact = ASSIGNMENT.firmware.model_copy(update={"sha256": sha256(image).hexdigest()})
    run = LocalRun(
        ASSIGNMENT.model_copy(update={"firmware": artifact}),
        monotonic_ns(),
        replace(FILES, firmware=image),
        max_result_bytes=LIMIT,
        timeout_seconds=30,
    )
    result = asyncio.run(run.run(approved, lambda: True))
    assert result.status == "failed" and result.bundle is None
    assert [m.event.kind for m in result.events] == ["failed"]


def test_phase_runner_requires_negotiation_before_start() -> None:
    source = FILES.scenario + b"\nsetup: [{uart.flush: {interface: USART1}}]\n"
    files = replace(FILES, scenario=source)
    scenario = ASSIGNMENT.scenario.model_copy(update={"sha256": sha256(source).hexdigest()})
    job = ASSIGNMENT.model_copy(update={"scenario": scenario})
    with pytest.raises(ValueError, match="Incompatible runner protocol"):
        files.prepare(job, LIMIT, protocol_version="1.0")
    assert files.prepare(job, LIMIT, protocol_version="1.1").scenario == scenario
    assert FILES.prepare(ASSIGNMENT, LIMIT) == FILES.prepare(
        ASSIGNMENT, LIMIT, protocol_version="1.1"
    )
