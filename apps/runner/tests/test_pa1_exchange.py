"""Unprivileged PA1 mailbox tests with an injected monotonic clock."""

import asyncio
import json
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

import pytest

from crat_contracts.attempts import VersionRef
from crat_runner import pa1_exchange as exchange

IMAGE = b"test" * 243
NS = 10**9


class Clock:
    now = NS
    until_ns = 120 * NS

    def __call__(self) -> None:
        assert self.now < self.until_ns


class Pair:
    def __init__(self, path: Path, patch: pytest.MonkeyPatch):
        self.clock = Clock()
        patch.setattr(exchange, "monotonic_ns", lambda: self.clock.now)
        patch.setattr(exchange, "IMAGE", sha256(IMAGE).hexdigest())
        self.inbox = path / "inbox"
        self.outbox = path / "outbox"
        for directory in (self.inbox, self.outbox):
            directory.mkdir()
            directory.chmod(0o2750)
        self.job = exchange.PhysicalJob(
            uuid4(), uuid4(), VersionRef(id=uuid4(), version=1, sha256=exchange.PROFILE), IMAGE
        )
        self.client = exchange.Client(self.inbox, self.outbox, self.job.attempt_id)
        self.worker = exchange.Worker(self.inbox, self.outbox, self.job.attempt_id)
        self.hello = {"attempt_id": str(self.job.attempt_id), "session": str(uuid4())}
        self.run = {**self.hello, "run_id": str(self.job.run_id)}

    def put(self, name: str, **values: object) -> None:
        path = self.inbox / (name + ".json")
        path.write_text(json.dumps(values), encoding="utf8")
        path.chmod(0o640)

    def prepare(self, image: bytes = IMAGE) -> None:
        self.put("hello", **self.hello)
        self.put(
            "job",
            **self.run,
            profile=self.job.profile.model_dump(mode="json"),
            image_hex=image.hex(),
        )
        self.put("lease", **self.run, until_ns=self.clock.now + 3 * NS)


@pytest.fixture
def pair(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Pair:
    return Pair(tmp_path, monkeypatch)


def test_long_diagnosis_and_expired_signal(pair: Pair) -> None:
    pair.prepare()
    assert pair.worker.receive(lambda: True) == pair.job
    # The client renews while diagnosis occupies the worker.
    for _ in range(10):
        pair.clock.now += NS
        pair.put("lease", **pair.run, until_ns=pair.clock.now + 3 * NS)
    pair.worker.check()
    pair.clock.now += 3 * NS
    with pytest.raises(exchange.ExchangeError, match="expired"):
        pair.worker.check()
    pair.put("lease", **pair.run, until_ns=pair.clock.now + 3 * NS)
    with pytest.raises(exchange.ExchangeError, match="stopped"):
        pair.worker.check()


def test_stale_run_cannot_acknowledge_execution(pair: Pair) -> None:
    pair.prepare()
    pair.worker.receive(lambda: True)
    pair.put("executing", **(pair.run | {"run_id": str(uuid4())}))
    with pytest.raises(exchange.ExchangeError, match="Unexpected job"):
        pair.worker.executing()


def test_changed_firmware_rejected_before_start(pair: Pair) -> None:
    pair.prepare(b"x" * len(IMAGE))
    with pytest.raises(exchange.ExchangeError, match="Invalid job"):
        pair.worker.receive(lambda: True)
    assert not (pair.outbox / "started.json").exists()


def test_interrupted_client_cannot_revive_lease(pair: Pair) -> None:
    async def exercise() -> None:
        async def unexpected() -> None:
            pytest.fail("Unexpected execution")

        receive = asyncio.create_task(asyncio.to_thread(pair.worker.receive, lambda: True))
        assert await asyncio.to_thread(pair.client.ready)
        task = asyncio.create_task(pair.client.execute(pair.job, pair.clock, unexpected))
        assert await receive == pair.job
        pair.clock.now += 5 * NS
        with pytest.raises(exchange.ExchangeError, match="interrupted"):
            await asyncio.wait_for(task, 2)
        with pytest.raises(exchange.ExchangeError, match="expired"):
            pair.worker.check()

    asyncio.run(exercise())
