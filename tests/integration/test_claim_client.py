"""Runner controller tests for K2, no external services or device access."""

import json
import sqlite3
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch
from uuid import UUID, uuid4

import pytest

from crat_contracts import api
from crat_runner.claims import ClaimClient, ClaimError, Expired, HTTPSClaims, Rejected
from crat_server.rest import ApiProblem
from crat_server.runner_protocol import RunProtocol, check_ready

DATA = json.loads(
    (Path(__file__).resolve().parents[2] / "examples/contracts/runner.json").read_bytes()
)
JOB = api.Assignment.model_validate(DATA["assignment"])
READY = api.Heartbeat.model_validate(DATA["heartbeat"])
CREDENTIALS = api.RunnerCredentials(
    schema_version="1.0",
    runner_id=UUID(DATA["runner_id"]),
    bench_id=JOB.run.bench_id,
    profile=JOB.profile,
    token="sample-runner-token",
    protocol_version="1.0",
    timing=api.RunnerTiming(),
)
ACK = api.HeartbeatAck(
    schema_version="1.0",
    profile=JOB.profile,
    protocol_version="1.0",
    timing=CREDENTIALS.timing,
    action="CONTINUE",
)


def test_lost_claim_response_and_restart(tmp_path: Path) -> None:
    db_file = tmp_path / "controller.sqlite"
    server: list[RunProtocol] = []
    start = JOB.run.assigned_at

    def send(creds: api.RunnerCredentials, claim: api.Claim) -> api.Assignment:
        check_ready(READY, creds.profile, claim)
        if not server:
            job = JOB.model_copy(update={"request_id": claim.request_id})
            server.append(RunProtocol(creds.runner_id, claim, job))
            raise TimeoutError
        assert claim == server[0].claim
        return server[0].replay_claim(start + timedelta(seconds=10), claim)

    first = sqlite3.connect(db_file)
    with pytest.raises(TimeoutError):
        ClaimClient(first, CREDENTIALS, send).poll(READY, ACK)
    first.close()
    db = sqlite3.connect(db_file)
    client = ClaimClient(db, CREDENTIALS, send, clock=lambda: 1000)
    reservation = client.poll(READY, ACK)
    assert reservation and reservation.assignment.lease.lease_id == JOB.lease.lease_id
    assert reservation.deadline_ns == 50_000_001_000
    assert client.active_run() == JOB.run.id
    with pytest.raises(Expired):
        reservation.require_active(reservation.deadline_ns)
    with pytest.raises(ClaimError):
        client.poll(READY, ACK)
    with pytest.raises(ClaimError):
        client.confirm_terminal(server[0].snapshot(start + timedelta(seconds=59)))
    client.confirm_terminal(server[0].snapshot(start + timedelta(seconds=60)))
    assert client.active_run() is None
    db.close()
    for secret in (CREDENTIALS.token, str(JOB.lease.lease_id)):
        assert secret.encode() not in db_file.read_bytes()
        assert secret not in repr(reservation)


def test_server_expiry_after_lost_response() -> None:
    calls: list[api.Claim] = []

    def send(creds: api.RunnerCredentials, claim: api.Claim) -> api.Assignment | None:
        calls.append(claim)
        if len(calls) == 1:
            raise TimeoutError
        if len(calls) == 2:
            job = JOB.model_copy(update={"request_id": calls[0].request_id})
            server = RunProtocol(creds.runner_id, calls[0], job)
            try:
                return server.replay_claim(job.lease.expires_at, claim)
            except ApiProblem as exc:
                raise Rejected(exc.status_code, exc.code) from None
        return None

    client = ClaimClient(sqlite3.connect(":memory:"), CREDENTIALS, send)
    with pytest.raises(TimeoutError):
        client.poll(READY, ACK)
    with pytest.raises(Expired):
        client.poll(READY, ACK)
    assert client.poll(READY, ACK) is None and client.poll(READY, ACK) is None
    assert calls[0] == calls[1] and len({c.request_id for c in calls}) == 3


@pytest.mark.parametrize(
    "unexpected",
    (
        {"profile": JOB.scenario},
        {"request_id": uuid4()},
        {"run": JOB.run.model_copy(update={"bench_id": uuid4()})},
        {},
    ),
)
def test_local_expiry_and_identity_checks(unexpected: dict[str, object]) -> None:
    def send(creds: api.RunnerCredentials, claim: api.Claim) -> api.Assignment:
        return JOB.model_copy(update={"request_id": claim.request_id} | unexpected)

    times = iter((0, 60_000_000_000))
    client = ClaimClient(sqlite3.connect(":memory:"), CREDENTIALS, send, clock=lambda: next(times))
    with pytest.raises(ClaimError if unexpected else Expired):
        client.poll(READY, ACK)
    assert client.active_run() is None


def test_https_poll_contract_and_retry() -> None:
    for bad in ("http://server", "https://user@host", "https://host/path"):
        with pytest.raises(ValueError):
            HTTPSClaims(bad)
    client = ClaimClient(
        sqlite3.connect(":memory:"), CREDENTIALS, HTTPSClaims("https://server:9443")
    )
    with patch("crat_runner.claims.HTTPSConnection") as connect:
        conn = connect.return_value
        response = conn.getresponse.return_value
        with pytest.raises(ClaimError):
            client.poll(READY, ACK.model_copy(update={"action": "STOP"}))
        connect.assert_not_called()
        response.status = 503
        response.read.return_value = json.dumps(
            {
                "code": "unavailable",
                "request_id": str(uuid4()),
                "retryable": True,
                "message": "retry",
            }
        ).encode()
        response.getheader.return_value = "12"
        with pytest.raises(Rejected) as err:
            client.poll(READY, ACK)
        assert err.value.retry_after == 12
        method, path, body, headers = conn.request.call_args.args
        assert (method, path) == ("POST", "/api/v1/runner/claims")
        assert headers["Authorization"] == "Bearer " + CREDENTIALS.token
        assert headers[api.PROTOCOL_HEADER] == "1.0"
        claim = api.Claim.model_validate_json(body)
        response.status = 200
        response.read.return_value = (
            JOB.model_copy(update={"request_id": claim.request_id}).model_dump_json().encode()
        )
        assert client.poll(READY, ACK)
        assert body == conn.request.call_args.args[2]
        assert conn.close.call_count == 2


@pytest.mark.parametrize("outcome", ["empty", "lease_expired", "bench_not_ready", "assigned"])
def test_lost_poll_with_disconnected_optional_instrument(outcome: str) -> None:
    extra = api.InstrumentHealth(
        instrument="optional",
        driver="rdc2",
        driver_version="1",
        channels=("A",),
        status="AVAILABLE",
    )
    full = READY.model_copy(update={"instruments": (*READY.instruments, extra)})
    calls: list[api.Claim] = []

    def send(creds: api.RunnerCredentials, claim: api.Claim) -> api.Assignment | None:
        calls.append(claim)
        if len(calls) == 1:
            raise TimeoutError
        if len(calls) == 2:
            if outcome == "assigned":
                return JOB.model_copy(update={"request_id": claim.request_id})
            if outcome != "empty":
                raise Rejected(409, outcome)
        if len(calls) == 3 and outcome == "assigned":
            raise Rejected(409, "lease_expired")
        return None

    with sqlite3.connect(":memory:") as db:
        with pytest.raises(TimeoutError):
            ClaimClient(db, CREDENTIALS, send).poll(full, ACK)
        client = ClaimClient(db, CREDENTIALS, send)
        if outcome == "empty":
            assert client.poll(READY, ACK) is None
        else:
            with pytest.raises(ClaimError):
                client.poll(READY, ACK)
        assert len(calls) == 2 and calls[0] == calls[1]
        assert client.active_run() is None
        if outcome == "assigned":
            with pytest.raises(Expired):
                client.poll(READY, ACK)
            assert calls[2] == calls[0]
        assert client.poll(READY, ACK) is None
        assert calls[-1].request_id != calls[0].request_id
        assert "optional" not in calls[-1].available_instruments
    db.close()
