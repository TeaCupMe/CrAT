"""Loop back K2 bytes into the state machine. No network, real firmware or devices."""

import asyncio
import os
import sqlite3
import sys
from collections.abc import Awaitable, Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import fields, replace
from hashlib import sha256
from importlib.metadata import version
from pathlib import Path
from unittest.mock import Mock
from uuid import UUID, uuid4

import pytest
from tests.integration.test_claim_client import CREDENTIALS, JOB
from tests.integration.test_uart_blocks import PROFILE, SOURCE, synthetic_capture

from crat_contracts import api
from crat_contracts.bundle import Bundle
from crat_contracts.common import Contract
from crat_contracts.rest import REQUEST_ID
from crat_contracts.runs import StudentOrigin
from crat_runner import claims, pa1_exchange, pa1_service, physical
from crat_runner.bundle import pack_physical_journal
from crat_runner.claims import ClaimError
from crat_server.runner_protocol import RunProtocol

IMAGE = b"synthetic".ljust(972, b"\0")
PREFIX = "/api/v1/runner/physical"


class Server:
    def __init__(self, path: Path, patch: pytest.MonkeyPatch):
        patch.setattr(physical, "IMAGE", sha256(IMAGE).hexdigest())
        self.path = path
        self.attempt = uuid4()
        self.job = JOB.model_copy(
            update={
                "run": JOB.run.model_copy(
                    update={"origin": StudentOrigin(type="STUDENT", attempt_id=self.attempt)}
                ),
                "firmware": JOB.firmware.model_copy(
                    update={"sha256": physical.IMAGE, "size_bytes": 972}
                ),
                "profile": JOB.profile.model_copy(update={"sha256": physical.PROFILE}),
                "scenario": JOB.scenario.model_copy(update={"sha256": physical.SCENARIO}),
            }
        )
        self.auth = CREDENTIALS.model_copy(
            update={"protocol_version": "1.1", "profile": self.job.profile}
        )
        self.files = {"scenario": SOURCE.encode(), "profile": PROFILE, "firmware": IMAGE}
        self.run: RunProtocol
        self.calls: list[str] = []
        self.executions = 0
        self.ready = True
        self.drop = ""
        self.mode = ""
        self.remote = physical.PhysicalHTTPS("https://invalid.example")
        connection = Mock()
        connection.request.side_effect = self.request
        connection.getresponse.side_effect = lambda: self.response
        patch.setattr(claims, "HTTPSConnection", Mock(return_value=connection))

    def request(self, method: str, path: str, body: bytes | None, headers: dict[str, str]) -> None:
        assert path.startswith(PREFIX + "/")
        assert method in ("GET", "POST", "PUT")
        route = path[len(PREFIX) :].removeprefix("/runs/" + str(self.job.run.id))
        self.calls.append(route)
        if route != "/registrations":
            assert headers["Authorization"] == "Bearer " + self.auth.token
            assert headers[api.PROTOCOL_HEADER] == "1.1"
        result = self.dispatch(route, body or b"", headers)
        if self.drop and route.startswith(self.drop):
            self.drop = ""
            raise OSError("interrupted after delivery")
        data = result.model_dump_json().encode() if isinstance(result, Contract) else result
        meta = {REQUEST_ID: str(uuid4()), "Cache-Control": "no-store"}
        if data is not None:
            meta["Content-Length"] = str(len(data))
            if isinstance(result, bytes):
                meta["Content-Type"] = "application/octet-stream"
                meta[api.DIGEST_HEADER] = sha256(result).hexdigest()
            else:
                meta["Content-Type"] = "application/json"
        self.response = Mock(status=204 if result is None else 200)
        self.response.read.return_value = data
        self.response.getheader.side_effect = meta.get

    def dispatch(self, route: str, data: bytes, headers: dict[str, str]) -> Contract | bytes | None:
        now = self.job.lease.server_time
        lease = self.job.lease.lease_id
        if route == "/registrations":
            assert api.Registration.model_validate_json(data).supported_protocols == ("1.1",)
            return self.auth
        if route.startswith("/profiles/"):
            return PROFILE
        if route == "/heartbeats":
            health = api.Heartbeat.model_validate_json(data)
            assert health.supported_protocols == ("1.1",)
            return api.HeartbeatAck(
                schema_version="1.0",
                profile=self.auth.profile,
                timing=self.auth.timing,
                protocol_version="1.1",
                action="STOP" if self.mode == "stop" and self.executions else "CONTINUE",
            )
        if route == "/claims":
            claim = api.Claim.model_validate_json(data)
            self.job = self.job.model_copy(update={"request_id": claim.request_id})
            self.run = RunProtocol(self.auth.runner_id, claim, self.job, protocol_version="1.1")
            return self.job
        if route.startswith("/files/"):
            assert headers[api.LEASE_HEADER] == str(lease)
            return self.files[route.split("/")[-1]]
        if route == "/flashing":
            return self.run.start_flashing(now, api.LeaseRequest.model_validate_json(data))
        if route == "/progress":
            self.run.report(now, api.Progress.model_validate_json(data))
            return None
        if route == "/renewals":
            return self.run.renew(now, api.Renewal.model_validate_json(data))
        if route == "/failures":
            return self.run.fail(now, api.RunFailure.model_validate_json(data))
        if route == "/manifest":
            return self.run.put_manifest(now, lease, data, headers[api.DIGEST_HEADER])
        if route.startswith("/objects/"):
            _, _, obj, _, part = route.split("/")
            self.run.put_block(now, lease, UUID(obj), int(part), data, headers[api.DIGEST_HEADER])
            return None
        if route == "/complete":
            return self.run.complete(now, api.Completion.model_validate_json(data))
        assert route == ""
        return self.run.snapshot(now)

    async def execute(
        self,
        job: physical.PhysicalJob,
        check: Callable[[], None],
        executing: Callable[[], Awaitable[None]],
    ) -> Bundle:
        self.executions += 1
        assert {f.name for f in fields(job)} == {"run_id", "attempt_id", "profile", "image"}
        assert job.attempt_id == self.attempt and job.image == IMAGE
        check()
        if self.mode == "stop" or self.mode == "renew":
            await asyncio.sleep(1.1)
            check()
        if self.mode == "fault":
            raise OSError
        if self.mode != "missing":
            await executing()
        if self.mode == "duplicate":
            await executing()
        report, _, _ = synthetic_capture()
        for step in report.steps:
            item = step.reading
            if item and item.source.instrument == "host_gpio":
                step.reading = replace(
                    item,
                    quality=item.quality.model_copy(update={"warnings": ("uncalibrated_gpio",)}),
                )
        report.image_sha256 = physical.IMAGE
        report.runner_version = version("crat-runner")
        report.devices = tuple(
            replace(d, driver=physical.DRIVERS[d.instrument]) for d in report.devices
        )
        run_id = uuid4() if self.mode == "mismatch" else job.run_id
        return pack_physical_journal(report, run_id, job.profile, phase_journal=False)

    def once(self, *, poll: bool = True) -> str:
        with closing(sqlite3.connect(self.path, check_same_thread=False)) as db:
            controller = physical.PhysicalController(
                db,
                self.auth,
                self.remote,
                attempt_id=self.attempt,
                ready=lambda: self.ready,
                execute=self.execute,
            )
            return controller.once(poll=poll)


@pytest.fixture
def server(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Server]:
    server = Server(tmp_path / "pa1.sqlite", monkeypatch)
    yield server
    if server.path.exists():
        data = server.path.read_bytes()
        assert server.auth.token.encode() not in data
        assert str(server.job.lease.lease_id).encode() not in data


def test_registration_and_heartbeat(server: Server) -> None:
    registration = api.Registration(
        schema_version="1.0",
        runner_version=version("crat-runner"),
        supported_schemas=("1.0",),
        supported_protocols=("1.1",),
        token="test",
    )
    with pytest.raises(ClaimError):
        server.remote.register(registration.model_copy(update={"supported_protocols": ("1.0",)}))
    assert not server.calls
    assert server.remote.register(registration) == server.auth
    server.ready = False
    assert server.once() == "FAULTED"
    server.ready = True
    assert server.once(poll=False) == "READY" and "/claims" not in server.calls
    server.attempt = uuid4()
    with pytest.raises(ClaimError, match="Different physical"):
        server.once()


def test_only_dedicated_state(server: Server) -> None:
    with closing(sqlite3.connect(server.path)) as db:
        db.execute("CREATE TABLE runner_claims (runner TEXT)")
    with pytest.raises(ClaimError, match="separate"):
        server.once()
    assert not server.calls


@pytest.mark.parametrize("lost", ["/manifest", "/objects/", "/complete"])
def test_after_lost_upload_response(server: Server, lost: str) -> None:
    server.drop = lost
    with pytest.raises(ClaimError):
        server.once()
    server.ready = False
    assert server.once() == "COMPLETED"
    assert server.once() == "COMPLETED"
    assert (
        server.executions == server.calls.count("/flashing") == server.calls.count("/claims") == 1
    )
    assert server.run.accepted_bundle().objects
    blocks = [x for x in server.calls if x.startswith("/objects/")]
    assert len(blocks) == len(set(blocks))


def test_after_lost_flashing_response(server: Server) -> None:
    server.drop = "/flashing"
    with pytest.raises(ClaimError):
        server.once()
    assert server.once() == server.once() == "FAILED"
    assert server.run.failure and server.run.failure.code == "RUNNER_RESTARTED"
    assert server.executions == 0 and server.calls.count("/flashing") == 1


@pytest.mark.parametrize("kind", ["firmware", "profile", "scenario", "attempt"])
def test_wrong_file_or_attempt(server: Server, kind: str) -> None:
    if kind == "attempt":
        server.attempt = uuid4()
    else:
        server.files[kind] += b"!"
    try:
        result = server.once()
    except ClaimError:
        result = server.once()
    assert result == "FAILED"
    assert not server.executions and "/flashing" not in server.calls


@pytest.mark.parametrize("mode", ["fault", "duplicate", "missing", "mismatch", "stop", "renew"])
def test_supervision(server: Server, mode: str) -> None:
    server.mode = mode
    server.auth = server.auth.model_copy(
        update={"timing": api.RunnerTiming(heartbeat_seconds=1, renewal_seconds=1)}
    )
    result = server.once()
    assert server.executions == 1 and server.calls.count("/flashing") == 1
    if mode == "renew":
        assert result == "COMPLETED" and "/renewals" in server.calls
    else:
        assert result == "FAILED" and "/manifest" not in server.calls


@pytest.mark.skipif(sys.platform != "linux", reason="setgid exchange and flock require Linux")
def test_cli_and_local_worker(
    server: Server,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    if sys.platform != "linux" or not os.geteuid():
        pytest.skip("Requires unprivileged Linux")
    monkeypatch.setattr(pa1_exchange, "IMAGE", physical.IMAGE)
    state = tmp_path / "state"
    inbox = tmp_path / "inbox"
    outbox = tmp_path / "outbox"
    for path in (inbox, outbox):
        path.mkdir()
        path.chmod(0o2750)
    invite = tmp_path / "invite"
    invite.write_bytes(b"synthetic-temporary-invitation\n")
    invite.chmod(0o600)
    args = [
        "--origin",
        "https://invalid.example",
        "--state-dir",
        str(state),
        "--attempt-id",
        str(server.attempt),
        "--inbox",
        str(inbox),
        "--outbox",
        str(outbox),
    ]
    worker = pa1_exchange.Worker(inbox, outbox, server.attempt)
    server.drop = "/objects/"

    def simulate() -> None:
        def ready() -> bool:
            # A second process must fail before any registration or claim.
            assert pa1_service.main(args) == 2
            return True

        async def executing() -> None:
            worker.executing()

        job = worker.receive(ready, timeout_seconds=8)
        assert job.run_id == server.job.run.id
        result = asyncio.run(server.execute(job, worker.check, executing))
        worker.complete(result)

    with ThreadPoolExecutor(max_workers=1) as pool:
        child = pool.submit(simulate)
        assert pa1_service.main([*args, "--invite", str(invite)]) == 2
        child.result(timeout=10)
    assert not server.drop and server.executions == 1
    assert pa1_service.main(args) == 0
    assert pa1_service.main(args) == 0
    assert (
        server.calls.count("/registrations")
        == server.calls.count("/flashing")
        == server.executions
        == 1
    )
    wrong = [str(uuid4()) if x == str(server.attempt) else x for x in args]
    assert pa1_service.main(wrong) == 2
    assert (state / "pa1-identity.json").stat().st_mode & 0o777 == 0o600
    captured = capsys.readouterr()
    outputs = (captured.out + captured.err).encode()
    for path in (inbox, outbox):
        for file in path.iterdir():
            assert file.stat().st_mode & 0o777 == 0o640
            outputs += file.read_bytes()
    for secret in (
        server.auth.token.encode(),
        str(server.job.lease.lease_id).encode(),
        invite.read_bytes().strip(),
        b"invalid.example",
    ):
        assert secret not in outputs
    with pytest.raises(pa1_exchange.ExchangeError):
        pa1_exchange.Worker(inbox, outbox, server.attempt).receive(lambda: True, timeout_seconds=1)


@pytest.mark.skipif(sys.platform != "linux", reason="Linux account and file modes required")
def test_cli_refuses_unsafe_invite(server: Server, tmp_path: Path) -> None:
    invite = tmp_path / "invite"
    invite.write_bytes(b"synthetic-temporary-invitation\n")
    invite.chmod(0o644)
    args = [
        "--origin",
        "https://invalid.example",
        "--state-dir",
        str(tmp_path / "state"),
        "--attempt-id",
        str(server.attempt),
        "--invite",
        str(invite),
    ]
    assert pa1_service.main(args) == 2
    assert not server.calls
