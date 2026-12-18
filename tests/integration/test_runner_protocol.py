"""The two sides of the pull protocol use the same wire examples and a fake clock."""

import json
from collections.abc import Generator
from contextlib import contextmanager
from datetime import datetime, timedelta
from hashlib import sha256
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from pydantic import ValidationError

from crat_contracts import api
from crat_contracts.runs import RunStatus
from crat_contracts.transfer import missing_blocks, run_file, verify_download
from crat_server.rest import ApiProblem, negotiate
from crat_server.runner_protocol import RegistrationGrant, RunProtocol, check_ready

EXAMPLES = Path(__file__).resolve().parents[2] / "examples"
DATA = json.loads((EXAMPLES / "contracts/runner.json").read_bytes())
MANIFEST = (EXAMPLES / "contracts/runner-manifest.json").read_bytes()
OBJECT = bytes.fromhex(DATA["object_hex"])
CLAIM = api.Claim.model_validate(DATA["claim"])
JOB = api.Assignment.model_validate(DATA["assignment"])
LEASE = JOB.lease.lease_id
OWNER = UUID(DATA["runner_id"])
PLAN = api.UploadPlan.model_validate(DATA["plan"])
KEY = PLAN.missing[0].object_id
CLOSE = api.Completion.model_validate(DATA["completion"])
FLASH = api.LeaseRequest(schema_version="1.0", lease_id=LEASE)


def at(seconds: int) -> datetime:
    return JOB.run.assigned_at + timedelta(seconds=seconds)


def digest(data: bytes) -> str:
    return sha256(data).hexdigest()


@contextmanager
def rejected(code: str, status: int = 409) -> Generator[None]:
    with pytest.raises(ApiProblem) as err:
        yield
    assert (err.value.status_code, err.value.code) == (status, code)


@pytest.fixture
def run() -> RunProtocol:
    return RunProtocol(OWNER, CLAIM, JOB, block_size=PLAN.block_size_bytes)


def progress(seq: int, stage: str) -> api.Progress:
    return api.Progress.model_validate(
        dict(schema_version="1.0", lease_id=LEASE, sequence=seq, status=stage)
    )


@pytest.fixture
def uploading(run: RunProtocol) -> RunProtocol:
    run.report(at(1), progress(1, "PREPARING"))
    run.start_flashing(at(2), FLASH)
    run.report(at(3), progress(2, "EXECUTING"))
    run.report(at(4), progress(3, "UPLOADING"))
    return run


def test_single_use_registration() -> None:
    request = api.Registration(
        schema_version="1.0",
        token="temporary",
        runner_version="0.1.0",
        supported_protocols=("1.0",),
        supported_schemas=("1.0",),
    )

    def grant() -> RegistrationGrant:
        return RegistrationGrant(
            JOB.run.bench_id, JOB.profile, sha256(b"temporary").digest(), at(30)
        )

    invitation = grant()
    with rejected("unauthenticated", 401):
        grant().exchange(at(30), request)
    with rejected("unauthenticated", 401):
        invitation.exchange(at(0), request.model_copy(update={"token": "wrong"}))
    with rejected("incompatible_version"):
        invitation.exchange(at(1), request.model_copy(update={"supported_schemas": ("2.0",)}))
    issued = invitation.exchange(at(2), request)
    assert issued.token != request.token and issued.token not in repr(issued)
    assert issued.bench_id == JOB.run.bench_id and issued.profile == JOB.profile
    with rejected("unauthenticated", 401):
        invitation.exchange(at(3), request)


def test_register_and_check_ready() -> None:
    beat = api.Heartbeat.model_validate(DATA["heartbeat"])
    registration = api.Registration(
        schema_version="1.0",
        token="example-single-use",
        runner_version=beat.runner_version,
        supported_schemas=beat.supported_schemas,
        supported_protocols=beat.supported_protocols,
    )
    assert negotiate(registration) == negotiate(beat) == "1.0"
    creds = api.RunnerCredentials(
        schema_version="1.0",
        runner_id=OWNER,
        bench_id=JOB.run.bench_id,
        profile=JOB.profile,
        token="example-secret",
        protocol_version="1.0",
        timing=api.RunnerTiming(),
    )
    assert "example-" not in repr(creds) + repr(registration)
    check_ready(beat, creds.profile, CLAIM)
    with rejected("profile_mismatch"):
        check_ready(beat, JOB.scenario, CLAIM)
    with rejected("incompatible_version"):
        check_ready(beat.model_copy(update={"supported_protocols": ("2.0",)}), JOB.profile, CLAIM)
    with rejected("bench_not_ready"):
        check_ready(
            beat, JOB.profile, CLAIM.model_copy(update={"available_instruments": ("absent",)})
        )
    with pytest.raises(ValidationError):
        api.RunnerTiming(renewal_seconds=60)
    with pytest.raises(ValidationError):
        api.Claim.model_validate({**DATA["claim"], "available_instruments": ["serial", "serial"]})


@pytest.mark.parametrize(
    "change",
    [{"state": "BUSY"}, {"self_test": "FAILED"}, {"instruments": []}, {"run_id": str(JOB.run.id)}],
)
def test_bad_heartbeat(change: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        api.Heartbeat.model_validate({**DATA["heartbeat"], **change})


def test_lost_claim_response_and_ownership(run: RunProtocol) -> None:
    run.authorize(OWNER, JOB.run.id)
    for runner, job in ((uuid4(), JOB.run.id), (OWNER, uuid4())):
        with rejected("not_found", 404):
            run.authorize(runner, job)
    replay = run.replay_claim(at(10), CLAIM)
    assert replay.run == JOB.run and replay.lease.lease_id == LEASE
    assert replay.lease.expires_at == at(60)
    assert replay.lease.local_deadline_ns(500) == 50_000_000_500
    with rejected("request_conflict"):
        run.replay_claim(at(11), CLAIM.model_copy(update={"available_instruments": ("serial",)}))
    with rejected("bench_busy"):
        run.replay_claim(at(11), CLAIM.model_copy(update={"request_id": uuid4()}))
    with rejected("lease_expired"):
        run.replay_claim(at(60), CLAIM)


def test_flashing_requires_confirmation_and_active_lease(run: RunProtocol) -> None:
    prep = progress(1, "PREPARING")
    run.report(at(1), prep)
    run.report(at(2), prep)
    with rejected("sequence_conflict"):
        run.report(at(2), progress(1, "FLASHING"))
    with rejected("invalid_transition"):
        run.report(at(2), progress(2, "FLASHING"))
    with rejected("lease_mismatch"):
        run.start_flashing(at(2), FLASH.model_copy(update={"lease_id": uuid4()}))
    run.start_flashing(at(3), FLASH)
    assert run.snapshot(at(4)).run.status == RunStatus.FLASHING
    assert run.start_flashing(at(5), FLASH).expires_at == at(60)
    with rejected("lease_expired"):
        run.start_flashing(at(60), FLASH)
    assert run.snapshot(at(60)).lease is None


def test_renew_retry_and_lost_ack(run: RunProtocol) -> None:
    renewal = api.Renewal(schema_version="1.0", lease_id=LEASE, request_id=uuid4())
    assert run.renew(at(15), renewal).expires_at == at(75)
    retry = run.renew(at(20), renewal)
    assert retry.server_time == at(20) and retry.expires_at == at(75)
    assert JOB.lease.local_deadline_ns(0) == 60_000_000_000
    assert run.snapshot(at(60)).lease is not None
    with rejected("lease_expired"):
        run.renew(at(75), renewal)
    assert run.snapshot(at(75)).run.status == RunStatus.EXPIRED


def test_restart_closes_interrupted_run(run: RunProtocol) -> None:
    run.report(at(1), progress(1, "PREPARING"))
    run.start_flashing(at(2), FLASH)
    run.report(at(3), progress(2, "EXECUTING"))
    failure = api.RunFailure.model_validate(DATA["failure"])
    failed = run.fail(at(5), failure)
    assert failed.run.status == RunStatus.FAILED and failed.lease is None
    assert run.fail(at(70), failure) == failed
    with rejected("invalid_transition"):
        run.report(at(71), progress(3, "UPLOADING"))


@pytest.mark.parametrize("kind", api.FILE_KINDS)
def test_downloads(kind: str, run: RunProtocol) -> None:
    data = {
        "firmware": bytes.fromhex(DATA["firmware_hex"]),
        "scenario": (EXAMPLES / "scenarios/uart_gpio_control.yaml").read_bytes(),
        "profile": (EXAMPLES / "profiles/bluepill_basic.yaml").read_bytes(),
    }[kind]
    ref = run.download(at(1), LEASE, kind)
    assert ref == run_file(JOB, kind)
    with rejected("lease_expired"):
        run.download(at(60), LEASE, kind)
    verify_download(ref, data, length=len(data), digest=digest(data))
    with pytest.raises(ValueError):
        verify_download(ref, data, length=len(data) + 1, digest=digest(data))
    with pytest.raises(ValueError):
        verify_download(ref, data + b"x", length=len(data) + 1, digest=digest(data + b"x"))


def send(run: RunProtocol, index: int, data: bytes) -> None:
    run.put_block(at(10), LEASE, KEY, index, data, digest(data))


def test_resume_and_replay_receipt(uploading: RunProtocol) -> None:
    run = uploading
    assert run.put_manifest(at(5), LEASE, MANIFEST, digest(MANIFEST)) == PLAN
    send(run, 1, OBJECT[6:12])
    send(run, 1, OBJECT[6:12])
    with rejected("block_conflict"):
        send(run, 1, b"abcdef")
    with rejected("result_incomplete"):
        run.complete(at(10), CLOSE)
    resume = run.put_manifest(at(10), LEASE, MANIFEST, digest(MANIFEST))
    ranges = missing_blocks(resume, MANIFEST)
    assert ranges == {(KEY, 0): (0, 6), (KEY, 2): (12, 16)}
    for (_, index), (start, end) in ranges.items():
        send(run, index, OBJECT[start:end])
    assert not run.put_manifest(at(11), LEASE, MANIFEST, digest(MANIFEST)).missing
    receipt = run.complete(at(59), CLOSE)
    assert run.complete(at(70), CLOSE) == receipt
    assert run.snapshot(at(70)) == api.RunSnapshot.model_validate(DATA["snapshot"])
    with rejected("manifest_conflict"):
        run.complete(at(70), CLOSE.model_copy(update={"manifest_sha256": "0" * 64}))
    with rejected("lease_mismatch"):
        run.complete(at(70), CLOSE.model_copy(update={"lease_id": uuid4()}))


def test_strict_upload_checks(uploading: RunProtocol) -> None:
    run = uploading
    with rejected("checksum_mismatch", 422):
        run.put_manifest(at(5), LEASE, MANIFEST, "0" * 64)
    foreign = MANIFEST.replace(str(JOB.profile.id).encode(), str(uuid4()).encode())
    with rejected("manifest_conflict"):
        run.put_manifest(at(5), LEASE, foreign, digest(foreign))
    run.put_manifest(at(5), LEASE, MANIFEST, digest(MANIFEST))
    with rejected("manifest_conflict"):
        run.put_manifest(at(6), LEASE, MANIFEST + b" ", digest(MANIFEST + b" "))
    with rejected("checksum_mismatch", 422):
        run.put_block(at(7), LEASE, KEY, 0, OBJECT[:6], "0" * 64)
    with rejected("not_found", 404):
        run.put_block(at(8), LEASE, uuid4(), 0, OBJECT[:6], digest(OBJECT[:6]))
    for index in (-1, 2, 3):
        with rejected("invalid_block", 422):
            send(run, index, OBJECT[:6])
    with pytest.raises(ValueError):
        missing_blocks(PLAN.model_copy(update={"block_size_bytes": 16}), MANIFEST)
    with pytest.raises(ValidationError):
        api.MissingParts(object_id=KEY, indices=(1, 1))


@pytest.mark.parametrize("corrupted", [True, False])
def test_full_upload_alone_does_not_authorize_grading(
    uploading: RunProtocol, corrupted: bool
) -> None:
    run = uploading
    plan = run.put_manifest(at(5), LEASE, MANIFEST, digest(MANIFEST))
    for (_, index), (start, end) in missing_blocks(plan, MANIFEST).items():
        send(run, index, b"abcdef" if corrupted and index == 0 else OBJECT[start:end])
    if corrupted:
        with rejected("checksum_mismatch", 422):
            run.complete(at(59), CLOSE)
    with rejected("lease_expired"):
        run.complete(at(60), CLOSE)
    with rejected("lease_expired"):
        run.fail(at(61), api.RunFailure.model_validate(DATA["failure"]))
    assert run.snapshot(at(62)).receipt is None
