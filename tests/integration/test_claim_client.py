"""Runner controller tests for K2, no external services or device access."""

import json
import sqlite3
import ssl
import subprocess
from collections.abc import Callable, Iterator
from contextlib import closing
from dataclasses import dataclass, field
from datetime import timedelta
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Thread
from unittest.mock import Mock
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


@pytest.mark.parametrize("origin", ["http://server", "https://user@host", "https://host/path"])
def test_invalid_origins(origin: str) -> None:
    with pytest.raises(ValueError):
        HTTPSClaims(origin)


@pytest.fixture(scope="module")
def certificate(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, Path]:
    folder = tmp_path_factory.mktemp("runner-tls")
    key = folder / "key.pem"
    cert = folder / "cert.pem"
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-days",
            "1",
            "-subj",
            "/CN=localhost",
            "-addext",
            "subjectAltName=IP:127.0.0.1",
            "-keyout",
            str(key),
            "-out",
            str(cert),
        ],
        check=True,
        capture_output=True,
    )
    return cert, key


@dataclass
class Reply:
    status: int
    body: bytes = b""
    headers: dict[str, str] = field(default_factory=dict[str, str])


@dataclass
class Peer:
    origin: str
    transport: HTTPSClaims
    handle: Callable[[bytes], Reply | None]
    requests: list[tuple[str, str, bytes]] = field(default_factory=list[tuple[str, str, bytes]])


@pytest.fixture
def peer(certificate: tuple[Path, Path]) -> Iterator[Peer]:
    cert, key = certificate

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: object) -> None:
            pass

        def serve(self) -> None:
            body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
            state.requests.append((self.command, self.path, body))
            register = self.path.endswith("/registrations")
            file = "/profiles/" in self.path or "/files/" in self.path
            block = "/parts/" in self.path
            upload = block or self.path.endswith("/manifest")
            leased = upload or "/files/" in self.path
            binary = "application/octet-stream"
            if (
                self.headers.get("Authorization")
                != (None if register else "Bearer " + CREDENTIALS.token)
                or self.headers.get(api.PROTOCOL_HEADER)
                != (None if register else CREDENTIALS.protocol_version)
                or self.headers.get("Accept") != (binary if file else "application/json")
                or (
                    body
                    and self.headers.get("Content-Type")
                    != (binary if block else "application/json")
                )
                or self.headers.get(api.LEASE_HEADER)
                != (str(JOB.lease.lease_id) if leased else None)
                or self.headers.get(api.DIGEST_HEADER)
                != (sha256(body).hexdigest() if upload else None)
            ):
                self.send_error(401)
                return
            response = state.handle(body)
            if response is None:
                # Simulate a server-side COMMIT followed by a broken connection.
                self.close_connection = True
                return
            self.send_response(response.status)
            headers = {"X-Request-ID": str(uuid4()), "Cache-Control": "no-store"}
            if response.headers.get("Transfer-Encoding") == "chunked":
                headers["Content-Type"] = "application/json"
            elif response.status != 204:
                headers.update(
                    {"Content-Type": "application/json", "Content-Length": str(len(response.body))}
                )
            for name, value in (headers | response.headers).items():
                self.send_header(name, value)
            self.end_headers()
            if response.headers.get("Transfer-Encoding") == "chunked":
                self.wfile.write(
                    f"{len(response.body):X}\r\n".encode() + response.body + b"\r\n0\r\n\r\n"
                )
            elif response.body:
                self.wfile.write(response.body)

        do_GET = serve
        do_POST = serve
        do_PUT = serve

    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(cert, key)
    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        server.socket = tls.wrap_socket(server.socket, server_side=True)
        origin = f"https://127.0.0.1:{server.server_port}"
        state = Peer(origin, HTTPSClaims(origin, ca_file=str(cert)), lambda _: Reply(204))
        worker = Thread(target=lambda: server.serve_forever(poll_interval=0.01), daemon=True)
        worker.start()
        try:
            yield state
        finally:
            server.shutdown()
            worker.join(timeout=5)


def test_https_lost_reply_replay_and_reconcile(peer: Peer, tmp_path: Path) -> None:
    path = tmp_path / "controller.sqlite"
    runs: list[RunProtocol] = []
    now = JOB.run.assigned_at + timedelta(seconds=10)

    def process(body: bytes) -> Reply | None:
        if not body:
            return Reply(
                200,
                runs[0].snapshot(now).model_dump_json().encode(),
                {"Transfer-Encoding": "chunked"},
            )
        claim = api.Claim.model_validate_json(body)
        if not runs:
            check_ready(READY, CREDENTIALS.profile, claim)
            job = JOB.model_copy(update={"request_id": claim.request_id})
            runs.append(RunProtocol(CREDENTIALS.runner_id, claim, job))
            return None
        return Reply(200, runs[0].replay_claim(now, claim).model_dump_json().encode())

    peer.handle = process
    with closing(sqlite3.connect(path)) as first:
        client = ClaimClient(first, CREDENTIALS, peer.transport)
        with pytest.raises(ClaimError):
            client.poll(READY, ACK.model_copy(update={"action": "STOP"}))
        assert not peer.requests
        with pytest.raises(ClaimError):
            client.poll(READY, ACK)
    with closing(sqlite3.connect(path)) as second:
        client = ClaimClient(second, CREDENTIALS, peer.transport, clock=lambda: 1000)
        result = client.poll(READY, ACK)
        assert result and result.deadline_ns == 50_000_001_000
        assert result.assignment.lease.lease_id == JOB.lease.lease_id
        assert len(runs) == 1 and peer.requests[0] == peer.requests[1]
        assert peer.requests[0][:2] == ("POST", "/api/v1/runner/claims")
    with closing(sqlite3.connect(path)) as third:
        client = ClaimClient(third, CREDENTIALS, peer.transport)
        assert client.reconcile(peer.transport.snapshot) == runs[0].snapshot(now)
        assert peer.requests[-1] == ("GET", f"/api/v1/runner/runs/{JOB.run.id}", b"")
        with pytest.raises(ClaimError):
            client.poll(READY, ACK)
        now = JOB.lease.expires_at
        expired = runs[0].snapshot(now)
        assert expired.lease is None
        wrong = expired.model_copy(update={"run": expired.run.model_copy(update={"id": uuid4()})})
        peer.handle = lambda _: Reply(200, wrong.model_dump_json().encode())
        with pytest.raises(ClaimError):
            client.reconcile(peer.transport.snapshot)
        assert client.active_run() == JOB.run.id
        peer.handle = process
        assert client.reconcile(peer.transport.snapshot) == expired
        assert client.active_run() is None
        assert client.reconcile(peer.transport.snapshot) is None
        assert len(peer.requests) == 5


def test_https_untrusted_certificate(peer: Peer) -> None:
    with pytest.raises(ClaimError):
        HTTPSClaims(peer.origin)(CREDENTIALS, api.Claim.model_validate(DATA["claim"]))
    assert not peer.requests


def test_https_claim_retries(peer: Peer) -> None:
    with closing(sqlite3.connect(":memory:")) as db:
        client = ClaimClient(db, CREDENTIALS, peer.transport)
        request_id = str(uuid4())
        error = json.dumps(
            {"request_id": request_id, "code": "unavailable", "message": "retry", "retryable": True}
        ).encode()
        headers = {"X-Request-ID": request_id, "Retry-After": "12"}
        peer.handle = lambda _: Reply(503, error, headers)
        with pytest.raises(Rejected) as rejection:
            client.poll(READY, ACK)
        assert rejection.value.retry_after == 12 and rejection.value.status == 503
        peer.handle = lambda _: Reply(204)
        assert client.poll(READY, ACK) is None
        assert client.poll(READY, ACK) is None
        assert peer.requests[0] == peer.requests[1] != peer.requests[2]


def test_https_invalid_responses_keep_poll(peer: Peer) -> None:
    error = json.dumps(
        {
            "request_id": str(uuid4()),
            "code": "lease_expired",
            "message": "expired",
            "retryable": False,
        }
    ).encode()
    with closing(sqlite3.connect(":memory:")) as db:
        client = ClaimClient(db, CREDENTIALS, peer.transport)
        for response in [
            Reply(204, headers={"Content-Length": "1"}),
            Reply(204, headers={"Cache-Control": "public"}),
            Reply(204, headers={"X-Request-ID": "broken"}),
            Reply(307, headers={"Location": peer.origin}),
            Reply(200, CREDENTIALS.token.encode()),
            Reply(200, bytes(65537)),
            Reply(409, error),  # Error and header correlation UUIDs differ.
        ]:
            peer.handle = lambda _, value=response: value
            with pytest.raises(ClaimError) as exc:
                client.poll(READY, ACK)
            assert not isinstance(exc.value, (Rejected, Expired))
            assert CREDENTIALS.token not in str(exc.value)
        claim = api.Claim.model_validate_json(peer.requests[0][2])
        body = JOB.model_copy(update={"request_id": claim.request_id}).model_dump_json().encode()
        # Even a parseable JSON assignment must not survive a truncated transfer.
        for headers in [
            {"Content-Length": str(len(body) + 1), "Connection": "close"},
            {"Content-Type": "text/html"},
        ]:
            peer.handle = lambda _, h=headers: Reply(200, body, h)
            with pytest.raises(ClaimError):
                client.poll(READY, ACK)
        assert len(peer.requests) == 9 and len(set(peer.requests)) == 1
        assert client.active_run() is None


def test_https_expired_lease_ends_pending_poll(peer: Peer) -> None:
    request_id = str(uuid4())
    error = json.dumps(
        {
            "request_id": request_id,
            "code": "lease_expired",
            "message": "expired",
            "retryable": False,
        }
    ).encode()
    peer.handle = lambda _: Reply(409, error, {"X-Request-ID": request_id})
    with closing(sqlite3.connect(":memory:")) as db:
        client = ClaimClient(db, CREDENTIALS, peer.transport)
        with pytest.raises(Expired):
            client.poll(READY, ACK)
        peer.handle = lambda _: Reply(204)
        assert client.poll(READY, ACK) is None
        assert peer.requests[0] != peer.requests[1]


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


def test_heartbeat_controls_access_to_claims(peer: Peer) -> None:
    with closing(sqlite3.connect(":memory:")) as db:
        client = ClaimClient(db, CREDENTIALS, peer.transport)
        for action in ("STOP", "RELOAD_PROFILE", "SELF_TEST", "MAINTENANCE", "CONTINUE"):
            ack = ACK.model_copy(update={"action": action})
            peer.handle = lambda _, a=ack: Reply(200, a.model_dump_json().encode())
            reply = peer.transport.heartbeat(CREDENTIALS, READY)
            assert reply == ack
            assert peer.requests[-1] == (
                "POST",
                "/api/v1/runner/heartbeats",
                READY.model_dump_json().encode(),
            )
            peer.handle = lambda _: Reply(204)
            if action == "CONTINUE":
                assert client.poll(READY, reply) is None
            else:
                with pytest.raises(ClaimError):
                    client.poll(READY, reply)
        assert len(peer.requests) == 6
        for body in (
            b"",
            b"{}",
            ACK.model_copy(update={"protocol_version": "2.0"}).model_dump_json().encode(),
        ):
            peer.handle = lambda _, data=body: Reply(200 if data else 204, data)
            with pytest.raises(ClaimError):
                peer.transport.heartbeat(CREDENTIALS, READY)


def grant(credentials: api.RunnerCredentials, claim: api.Claim) -> api.Assignment:
    return JOB.model_copy(update={"request_id": claim.request_id})


def test_durable_https_renewal_replays_only_unconfirmed_request(peer: Peer, tmp_path: Path) -> None:
    path = tmp_path / "renewals.sqlite"
    clock = 0
    with closing(sqlite3.connect(path)) as db:
        client = ClaimClient(db, CREDENTIALS, grant, clock=lambda: clock * 1_000_000_000)
        first = client.poll(READY, ACK)
        assert first is not None
        claim = api.Claim.model_validate(DATA["claim"]).model_copy(
            update={"request_id": first.assignment.request_id}
        )
        server = RunProtocol(CREDENTIALS.runner_id, claim, first.assignment)

        def renew(body: bytes) -> Reply | None:
            request = api.Renewal.model_validate_json(body)
            lease = server.renew(JOB.run.assigned_at + timedelta(seconds=clock), request)
            if len(peer.requests) == 1:
                return None
            return Reply(200, lease.model_dump_json().encode())

        peer.handle = renew
        clock = 15
        with pytest.raises(ClaimError):
            client.renew(first, peer.transport.renew)
        assert first.deadline_ns == 60_000_000_000
    with closing(sqlite3.connect(path)) as reopened:
        client = ClaimClient(reopened, CREDENTIALS, grant, clock=lambda: clock * 1_000_000_000)
        clock = 17
        second = client.renew(first, peer.transport.renew)
        assert second.deadline_ns == 75_000_000_000
        assert len(server.renewals) == 1
        clock = 30
        third = client.renew(second, peer.transport.renew)
        assert third.deadline_ns == 90_000_000_000
        assert len(server.renewals) == 2
        assert peer.requests[0] == peer.requests[1] != peer.requests[2]
        assert peer.requests[0][:2] == ("POST", f"/api/v1/runner/runs/{JOB.run.id}/renewals")
        client.confirm_terminal(server.snapshot(server.expiry))
        with pytest.raises(ClaimError, match="Unknown run"):
            client.renew(third, peer.transport.renew)
        assert len(peer.requests) == 3
    for secret in (CREDENTIALS.token, str(JOB.lease.lease_id)):
        assert secret.encode() not in path.read_bytes()


def test_renewal_checks_identity_and_last_confirmed_deadline(peer: Peer) -> None:
    now = 0
    with closing(sqlite3.connect(":memory:")) as db:
        client = ClaimClient(db, CREDENTIALS, grant, clock=lambda: now)
        first = client.poll(READY, ACK)
        assert first is not None
        for response in [
            Reply(204),
            Reply(200, b"{}"),
            Reply(200, JOB.lease.model_copy(update={"run_id": uuid4()}).model_dump_json().encode()),
            Reply(
                200, JOB.lease.model_copy(update={"lease_id": uuid4()}).model_dump_json().encode()
            ),
        ]:
            peer.handle = lambda _, value=response: value
            with pytest.raises(ClaimError):
                client.renew(first, peer.transport.renew)
        assert len(set(peer.requests)) == 1

        def delayed(_: api.RunnerCredentials, run_id: UUID, request: api.Renewal) -> api.Lease:
            nonlocal now
            now = first.deadline_ns
            return JOB.lease

        now = first.deadline_ns - 1
        with pytest.raises(Expired):
            client.renew(first, delayed)
        with pytest.raises(Expired):
            client.renew(first, peer.transport.renew)
        assert len(peer.requests) == 4
        assert client.active_run() == JOB.run.id


@pytest.mark.parametrize("reason", ["lease_expired", "lease_mismatch"])
def test_refused_renewal_keeps_run_until_terminal_snapshot(reason: str) -> None:
    def refuse(_: api.RunnerCredentials, run_id: UUID, request: api.Renewal) -> api.Lease:
        raise Rejected(409, reason)

    with closing(sqlite3.connect(":memory:")) as db:
        client = ClaimClient(db, CREDENTIALS, grant)
        first = client.poll(READY, ACK)
        assert first is not None
        with pytest.raises(Expired):
            client.renew(first, refuse)
        with pytest.raises(ClaimError, match="existing run"):
            client.poll(READY, ACK)
        claim = api.Claim.model_validate(DATA["claim"]).model_copy(
            update={"request_id": first.assignment.request_id}
        )
        server = RunProtocol(CREDENTIALS.runner_id, claim, first.assignment)
        client.confirm_terminal(server.snapshot(server.expiry))
        assert db.execute("SELECT count(*) FROM runner_renewals").fetchone() == (0,)
        assert client.poll(READY, ACK) is not None


@pytest.mark.parametrize(
    "drop",
    [
        "part",
        "complete",
        "unknown",
        "flashing",
        "one_missing",
        "expired",
        "corrupt",
        "test_part",
        "test_unknown",
    ],
)
def test_live_virtual_cli(
    peer: Peer,
    tmp_path: Path,
    certificate: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    drop: str,
) -> None:
    from io import StringIO

    from crat_contracts.runs import TestOrigin
    from crat_runner.cli import main
    from crat_runner.demo import samples
    from crat_runner.simulation import Firmware
    from crat_scenario import parse_scenario
    from crat_scenario.hardware import get_platform
    from crat_server.analysis.bundle import analyze_bundle

    root = Path(__file__).resolve().parents[2] / "examples"
    source = JOB.run
    if drop.startswith("test_"):
        drop = drop.removeprefix("test_")
        origin = TestOrigin(type="TEST", request_id=JOB.run.id)
        source = source.model_copy(update={"origin": origin})
    image = samples(get_platform("stm32f103c8t6"))[Firmware.PARTIAL]
    if drop == "unknown":
        image += b"x"
    files = {
        "firmware": image,
        "scenario": (root / "scenarios/uart_gpio_control.yaml").read_bytes(),
        "profile": (root / "profiles/bluepill_basic.yaml").read_bytes(),
    }
    firmware = JOB.firmware.model_copy(
        update={"sha256": sha256(image).hexdigest(), "size_bytes": len(image)}
    )
    now = JOB.lease.server_time
    runs: list[RunProtocol] = []
    lost = False

    def process(body: bytes) -> Reply | None:
        nonlocal lost
        method, path, _ = peer.requests[-1]
        operation = path.rsplit("/", 1)[-1]
        if operation == "registrations":
            assert api.Registration.model_validate_json(body).token == "invite"
            return Reply(200, CREDENTIALS.model_dump_json().encode())
        if "/profiles/" in path or "/files/" in path:
            data = files[operation if "/files/" in path else "profile"]
            return Reply(
                200,
                data,
                {
                    "Content-Type": "application/octet-stream",
                    api.DIGEST_HEADER: sha256(data).hexdigest(),
                },
            )
        if operation == "heartbeats":
            assert api.Heartbeat.model_validate_json(body).state in {"READY", "BUSY"}
            timing = api.RunnerTiming(renewal_seconds=1) if drop == "part" else ACK.timing
            return Reply(200, ACK.model_copy(update={"timing": timing}).model_dump_json().encode())
        if operation == "claims":
            assert not runs
            claim = api.Claim.model_validate_json(body)
            job = JOB.model_copy(
                update={"request_id": claim.request_id, "firmware": firmware, "run": source}
            )
            runs.append(RunProtocol(CREDENTIALS.runner_id, claim, job, block_size=8192))
            return Reply(200, job.model_dump_json().encode())
        run = runs[0]
        if operation == "progress":
            assert method == "PUT"
            run.report(now, api.Progress.model_validate_json(body))
            return Reply(204)
        if operation == "renewals":
            lease = run.renew(now, api.Renewal.model_validate_json(body))
            return Reply(200, lease.model_dump_json().encode())
        if operation == "flashing":
            if drop == "part":
                from time import sleep

                sleep(1.1)
            lease = run.start_flashing(now, api.LeaseRequest.model_validate_json(body))
            return None if drop == operation else Reply(200, lease.model_dump_json().encode())
        if operation == "failures":
            failure = api.RunFailure.model_validate_json(body)
            return Reply(200, run.fail(now, failure).model_dump_json().encode())
        if operation == "manifest":
            plan = run.put_manifest(now, JOB.lease.lease_id, body, sha256(body).hexdigest())
            return Reply(200, plan.model_dump_json().encode())
        if "/parts/" in path:
            assert method == "PUT"
            run.put_block(
                now,
                JOB.lease.lease_id,
                UUID(path.split("/")[-3]),
                int(operation),
                body,
                sha256(body).hexdigest(),
            )
            if not lost and drop in {"part", "expired", "corrupt"} and operation == "1":
                lost = True
                return None
            return Reply(204)
        if operation == "complete":
            if drop == "one_missing" and not lost:
                assert run.upload
                key = next(key for key in run.upload.parts if key[1] == 1)
                del run.upload.parts[key]
                lost = True
                return _api_error(409, "result_incomplete")
            receipt = run.complete(now, api.Completion.model_validate_json(body))
            return None if drop == operation else Reply(200, receipt.model_dump_json().encode())
        assert method == "GET" and operation == str(JOB.run.id)
        current = run.expiry if drop in {"expired", "complete"} else now
        return Reply(200, run.snapshot(current).model_dump_json().encode())

    peer.handle = process
    folder = tmp_path / "state"
    options = ["--state", str(folder), "--ca-file", str(certificate[0])]
    monkeypatch.setattr("sys.stdin", StringIO("invite\n"))
    assert main(["register-virtual", "--origin", peer.origin, *options]) == 0
    launch = ["serve-virtual", "--once", *options]
    if drop == "unknown":
        assert main(launch) == 1
        assert runs[0].failure and runs[0].failure.code == "INVALID_FILE"
        assert not any(path.endswith("/flashing") for _, path, _ in peer.requests)
        return
    assert main(launch) == 2
    journal = (folder / "controller.sqlite").read_bytes()
    if drop != "flashing":
        with closing(sqlite3.connect(folder / "controller.sqlite")) as db:
            wire = db.execute("SELECT job FROM uploads").fetchone()[0]
            assert json.loads(wire)["run"]["origin"] == source.origin.model_dump(mode="json")
    assert (
        str(JOB.lease.lease_id).encode() not in journal
        and CREDENTIALS.token.encode() not in journal
    )
    count_before = len(peer.requests)
    if drop in ("expired", "corrupt"):
        if drop == "corrupt":
            with closing(sqlite3.connect(folder / "controller.sqlite")) as db, db:
                db.execute("UPDATE upload_objects SET data=X'00'")
        assert main(launch) == 1
        if drop == "corrupt":
            assert runs[0].failure and runs[0].failure.code == "UPLOAD_FAILED"
        else:
            assert runs[0].status.value == "EXPIRED"
        assert runs[0].receipt is None
        assert not any("/parts/" in path for _, path, _ in peer.requests[count_before:])
        with closing(sqlite3.connect(folder / "controller.sqlite")) as db:
            assert db.execute("SELECT confirmed_ns FROM upload_state").fetchone() == (None,)
            assert db.execute("SELECT count(*) FROM upload_objects").fetchone()[0] > 0
    elif drop == "flashing":
        assert main(launch) == 1
        assert runs[0].failure and runs[0].failure.code == "RUNNER_RESTARTED"
    else:
        assert main(launch) == 0
        run = runs[0]
        assert run.receipt
        if drop == "part":
            assert run.renewals
        analysis = analyze_bundle(
            run.accepted_bundle(),
            run.assignment,
            run.receipt,
            parse_scenario(files["scenario"].decode()),
            files["profile"],
        )
        assert len(analysis.metrics) == 28 and any(m.status == "timeout" for m in analysis.metrics)
        parts = [path for _, path, _ in peer.requests if "/parts/" in path]
        retries = [
            (path, body) for _, path, body in peer.requests[count_before:] if "/parts/" in path
        ]
        if drop == "one_missing":
            assert len(retries) == 1 and retries[0][0].endswith("/parts/1")
            assert any((p, b) == retries[0] for _, p, b in peer.requests[:count_before])
            assert len(parts) == len(set(parts)) + 1
        else:
            assert parts and len(parts) == len(set(parts))
            if drop == "complete":
                assert len(peer.requests[count_before:]) == 1 and not retries
            if drop == "part":
                assert retries and retries[0][0].endswith("/parts/2")
        with closing(sqlite3.connect(folder / "controller.sqlite")) as db:
            assert db.execute("SELECT confirmed_ns FROM upload_state").fetchone()[0] is not None
            assert db.execute("SELECT count(*) FROM upload_objects").fetchone()[0] > 0
    assert len([path for _, path, _ in peer.requests if path.endswith("/flashing")]) == 1


def _api_error(status: int, code: str) -> Reply:
    req_id = str(uuid4())
    body = {"request_id": req_id, "code": code, "message": "unavailable", "retryable": False}
    return Reply(status, json.dumps(body).encode(), {"X-Request-ID": req_id})


def _profile(data: bytes) -> Reply:
    return Reply(
        200,
        data,
        {
            "Content-Type": "application/octet-stream",
            api.DIGEST_HEADER: sha256(data).hexdigest(),
        },
    )


@pytest.mark.parametrize("old_available", [False, True])
def test_virtual_profile_rotation_restarts_in_maintenance(
    peer: Peer,
    tmp_path: Path,
    certificate: tuple[Path, Path],
    old_available: bool,
) -> None:
    from crat_runner.service import Identity, serve

    profiles = Path(__file__).resolve().parents[2] / "examples/profiles"
    old = (profiles / "bluepill_basic.yaml").read_bytes()
    data = (profiles / "blackpill_basic.yaml").read_bytes()
    replacement = JOB.profile.model_copy(update={"id": uuid4(), "sha256": sha256(data).hexdigest()})
    identity = Identity(origin=peer.origin, credentials=CREDENTIALS)
    directory = tmp_path / "state"
    directory.mkdir(mode=0o700)
    path = directory / "identity.json"
    path.write_bytes(identity.model_dump_json().encode())
    actions = ["RELOAD_PROFILE", "MAINTENANCE", "SELF_TEST", "CONTINUE"]
    reports: list[api.Heartbeat] = []

    def process(body: bytes) -> Reply:
        _, route, _ = peer.requests[-1]
        if route.endswith(f"/profiles/{JOB.profile.id}"):
            return _profile(old) if old_available else _api_error(404, "not_found")
        if route.endswith(f"/profiles/{replacement.id}"):
            return _profile(data)
        if route.endswith("/heartbeats"):
            reports.append(api.Heartbeat.model_validate_json(body))
            action = actions[len(reports) - 1]
            ack = ACK.model_copy(update={"action": action, "profile": replacement})
            return Reply(200, ack.model_dump_json().encode())
        assert route.endswith("/claims") and len(reports) == 4
        return Reply(204)

    peer.handle = process
    # Each invocation owns a new controller, including the first one after rotation.
    for expected in (1, 1, 1, 0):
        assert serve(directory, str(certificate[0]), True) == expected
        saved = Identity.model_validate_json(path.read_bytes())
        assert saved == identity.model_copy(
            update={"credentials": CREDENTIALS.model_copy(update={"profile": replacement})}
        )
    first = reports[0]
    assert first.profile == JOB.profile
    if old_available:
        assert first.state == "READY" and first.self_test == "PASSED"
    else:
        assert (
            first.state == "INITIALIZING" and first.self_test == "PENDING" and not first.instruments
        )
    assert len(reports) == 4
    assert all(
        h.profile == replacement and h.state == "READY" and h.self_test == "PASSED"
        for h in reports[1:]
    )
    assert sum(p.endswith("/claims") for _, p, _ in peer.requests) == 1
    assert sum(p.endswith(f"/profiles/{JOB.profile.id}") for _, p, _ in peer.requests) == 1
    assert CREDENTIALS.token.encode() not in (directory / "controller.sqlite").read_bytes()


@pytest.mark.parametrize("fault", ["forbidden", "continue", "digest", "version"])
def test_profile_rotation_never_polls_with_unverified_state(peer: Peer, fault: str) -> None:
    from crat_runner.controller import Controller

    data = (
        Path(__file__).resolve().parents[2] / "examples/profiles/blackpill_basic.yaml"
    ).read_bytes()
    replacement = JOB.profile.model_copy(
        update={
            "id": uuid4(),
            "sha256": sha256(data).hexdigest(),
            "version": 2 if fault == "version" else 1,
        }
    )

    def process(body: bytes) -> Reply:
        _, route, _ = peer.requests[-1]
        if route.endswith(f"/profiles/{JOB.profile.id}"):
            return (
                _api_error(403, "forbidden")
                if fault == "forbidden"
                else _api_error(404, "not_found")
            )
        if route.endswith(f"/profiles/{replacement.id}"):
            return _profile(data + b"x" if fault == "digest" else data)
        assert route.endswith("/heartbeats")
        ack = (
            ACK
            if fault == "continue"
            else ACK.model_copy(update={"action": "RELOAD_PROFILE", "profile": replacement})
        )
        return Reply(200, ack.model_dump_json().encode())

    peer.handle = process
    with closing(sqlite3.connect(":memory:")) as db:
        controller = Controller(db, CREDENTIALS, peer.transport)
        with pytest.raises(ClaimError):
            controller.once()
        assert controller.auth == controller.client.credentials == CREDENTIALS
        assert not any(p.endswith("/claims") for _, p, _ in peer.requests)
        assert (
            len(peer.requests) == {"forbidden": 1, "continue": 2, "digest": 3, "version": 3}[fault]
        )


def test_failed_profile_rotation_preserves_registration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from crat_runner import service

    directory = tmp_path / "state"
    directory.mkdir(mode=0o700)
    original = service.Identity(origin="https://example.org", credentials=CREDENTIALS)
    path = directory / "identity.json"
    path.write_bytes(original.model_dump_json().encode())

    def fail_replace(source: Path, target: Path) -> None:
        assert source.parent == directory and target == path
        assert service.Identity.model_validate_json(source.read_bytes()) != original
        raise OSError("Simulated replacement failure")

    monkeypatch.setattr(service.os, "replace", fail_replace)
    updated = CREDENTIALS.model_copy(update={"profile": JOB.scenario})
    with pytest.raises(OSError, match="replacement failure"):
        service.replace_identity(
            directory, service.Identity(origin=original.origin, credentials=updated)
        )
    assert list(directory.iterdir()) == [path]
    assert service.Identity.model_validate_json(path.read_bytes()) == original


def test_disk_pressure_blocks_new_claims_until_recovered(
    peer: Peer, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from crat_runner import storage
    from crat_runner.controller import Controller

    reports: list[api.Heartbeat] = []
    raw = (
        Path(__file__).resolve().parents[2] / "examples/profiles/bluepill_basic.yaml"
    ).read_bytes()

    def process(body: bytes) -> Reply:
        route = peer.requests[-1][1]
        if "/profiles/" in route:
            return _profile(raw)
        if route.endswith("/heartbeats"):
            reports.append(api.Heartbeat.model_validate_json(body))
            return Reply(200, ACK.model_dump_json().encode())
        assert route.endswith("/claims") and reports[-1].state == "READY"
        return Reply(204)

    peer.handle = process
    with closing(sqlite3.connect(tmp_path / "controller.sqlite")) as db:
        client = Controller(db, CREDENTIALS, peer.transport)
        monkeypatch.setattr(storage, "disk_usage", Mock(return_value=(100, 99, 1)))
        assert client.once() == "STORAGE_FULL"
        assert reports[-1].state == "FAULTED" and not reports[-1].instruments
        assert not db.execute("SELECT * FROM runner_claims").fetchall()
        monkeypatch.setattr(storage, "disk_usage", Mock(return_value=(10**9, 0, 10**9)))
        assert client.once() == "IDLE"
        assert sum(p.endswith("/claims") for _, p, _ in peer.requests) == 1


@pytest.mark.parametrize("action", ["MAINTENANCE", "CONTINUE", "SELF_TEST", "RELOAD_PROFILE"])
def test_passive_monitor_uses_only_isolated_tls_routes(
    peer: Peer,
    certificate: tuple[Path, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    action: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from io import StringIO

    from crat_runner.bench_map import Inventory
    from crat_runner.cli import main

    root = Path(__file__).resolve().parents[2] / "examples"
    profile = (root / "profiles/blackpill_basic.yaml").read_bytes()
    digest = sha256(profile).hexdigest()
    auth = CREDENTIALS.model_copy(
        update={"profile": CREDENTIALS.profile.model_copy(update={"sha256": digest})}
    )
    ack = ACK.model_copy(update={"profile": auth.profile, "action": action})
    inventory = Inventory.model_validate_json(
        (root / "bench/synthetic-inventory.json").read_bytes()
    )
    inventory.usb_candidates.probe.clear()
    inventory.usb_candidates.serial.clear()
    monkeypatch.setattr("crat_runner.monitor.scan", Mock(return_value=inventory))
    monkeypatch.setattr("sys.stdin", StringIO("test-monitor-invite\n"))

    def respond(_body: bytes) -> Reply:
        _, path, _ = peer.requests[-1]
        if path == "/api/v1/runner/monitors/registrations":
            return Reply(200, auth.model_dump_json().encode())
        if path == f"/api/v1/runner/profiles/{auth.profile.id}":
            return Reply(
                200,
                profile,
                {"Content-Type": "application/octet-stream", api.DIGEST_HEADER: digest},
            )
        return Reply(200, ack.model_dump_json().encode())

    peer.handle = respond
    state = tmp_path / "monitor"
    args = ["--state", str(state), "--ca-file", str(certificate[0])]
    assert main(["register-monitor-pi", "--origin", peer.origin, *args]) == 0
    assert main(["monitor-pi", "--map", str(root / "bench/pi3-map.json"), "--once", *args]) == (
        0 if action == "MAINTENANCE" else 2
    )
    assert [(method, path) for method, path, _ in peer.requests] == [
        ("POST", "/api/v1/runner/monitors/registrations"),
        ("GET", f"/api/v1/runner/profiles/{auth.profile.id}"),
        ("POST", "/api/v1/runner/monitors/heartbeats"),
    ]
    body = peer.requests[-1][2]
    report = api.MonitorHeartbeat.model_validate_json(body, strict=True)
    assert report.state == "INITIALIZING" and report.self_test == "PENDING"
    assert [item.presence for item in report.instruments] == ["MISSING", "MISSING", "DETECTED"]
    output = capsys.readouterr()
    for secret in ("test-monitor-invite", auth.token, "gpiochip", "ttyUSB", "/dev/"):
        assert secret not in output.out + output.err and secret.encode() not in body
