"""Local two-user PA1 mailbox. No token, origin, lease ID, device path or command crosses it."""

import asyncio
import os
import stat
from base64 import b64decode, b64encode
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile
from time import monotonic_ns, sleep
from typing import Protocol
from uuid import UUID, uuid4

from pydantic import StrictBool, StrictInt

from crat_contracts.attempts import VersionRef
from crat_contracts.bundle import Bundle
from crat_contracts.common import Contract

PROFILE = "550a88a0a02ba2be5d9e724c57622b10e21c113f9e69d29db4463c9b5f2236b6"
IMAGE = "469193978cdb9c75dac067731577f15ce8eda3737651ab69ddf1eaf188791d16"
SIZE = 972
_NS = 1_000_000_000
_VALID = 3 * _NS
_MAX = 16 * 1024 * 1024


class ExchangeError(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class PhysicalJob:
    run_id: UUID
    attempt_id: UUID
    profile: VersionRef
    image: bytes = field(repr=False)


class LeaseCheck(Protocol):
    @property
    def until_ns(self) -> int: ...
    def __call__(self) -> None: ...


class _Hello(Contract):
    session: UUID
    attempt_id: UUID


class _Ready(_Hello):
    ready: StrictBool


class _Run(_Hello):
    run_id: UUID


class _Job(_Run):
    profile: VersionRef
    image_hex: str


class _Lease(_Run):
    until_ns: StrictInt


class _Result(_Run):
    ok: StrictBool
    manifest: str
    objects: dict[UUID, str]


def _put(path: Path, message: Contract, *, once: bool = False, before: int = 0) -> None:
    # Each endpoint writes only its own setgid directory. Files are never edited in place.
    new = NamedTemporaryFile(dir=path.parent, delete=False)
    tmp = Path(new.name)
    try:
        with new:
            new.write(message.model_dump_json().encode())
            new.flush()
            os.fsync(new.fileno())
            if os.name == "posix":
                os.fchmod(new.fileno(), 0o640)
        if before and monotonic_ns() >= before:
            raise ExchangeError("Authorization interrupted")
        if once:
            os.link(tmp, path)
        else:
            os.replace(tmp, path)
        if once and os.name == "posix":
            fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
    finally:
        tmp.unlink(missing_ok=True)


def _get[T: Contract](path: Path, model: type[T], limit: int = 4096) -> T | None:
    flags = os.O_RDONLY
    if os.name == "posix":
        flags |= os.O_NOFOLLOW | os.O_NONBLOCK
    elif path.is_symlink():
        raise ExchangeError("Invalid message")
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "rb") as source:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= limit:
            raise ExchangeError("Invalid message")
        if os.name == "posix":
            owner = path.parent.stat()
            if (info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode)) != (
                owner.st_uid,
                owner.st_gid,
                0o640,
            ):
                raise ExchangeError("Invalid permissions")
        data = source.read(limit + 1)
    if len(data) != info.st_size:
        raise ExchangeError("Invalid size")
    try:
        return model.model_validate_json(data, strict=True)
    except ValueError:
        raise ExchangeError("Invalid message") from None


def _private(inbox: Path, outbox: Path) -> None:
    if inbox.samefile(outbox):
        raise ExchangeError("Shared writable mailbox")
    for path in (inbox, outbox):
        if (
            path.is_symlink()
            or not path.is_dir()
            or os.name == "posix"
            and stat.S_IMODE(path.stat().st_mode) != 0o2750
        ):
            raise ExchangeError("Invalid mailbox")
    if os.name == "posix" and inbox.stat().st_gid != outbox.stat().st_gid:
        raise ExchangeError("Missing shared group")


def _match(run: _Run, message: _Run) -> None:
    if (message.session, message.attempt_id, message.run_id) != (
        run.session,
        run.attempt_id,
        run.run_id,
    ):
        raise ExchangeError("Unexpected job")


class Worker:
    """Isolated endpoint. It can only consume one job from this mailbox."""

    def __init__(self, inbox: Path, outbox: Path, attempt_id: UUID):
        _private(inbox, outbox)
        self._in = inbox
        self._out = outbox
        self._attempt = attempt_id
        self._run: _Run | None = None
        self._executing = False
        self._stopped = False

    def receive(self, ready: Callable[[], bool], timeout_seconds: int = 180) -> PhysicalJob:
        if self._run or self._stopped or (self._out / "started.json").exists():
            raise ExchangeError("Job already consumed")
        end = monotonic_ns() + timeout_seconds * _NS
        hello = None
        while monotonic_ns() < end:
            current = _get(self._in / "hello.json", _Hello)
            if current != hello:
                hello = current
                if hello:
                    if hello.attempt_id != self._attempt:
                        raise ExchangeError("Wrong attempt")
                    ok = ready() is True
                    _put(self._out / "ready.json", _Ready(**hello.model_dump(), ready=ok))
                    if not ok:
                        raise ExchangeError("Worker unavailable")
            if hello:
                job = _get(self._in / "job.json", _Job)
                if job:
                    run = _Run(**hello.model_dump(), run_id=job.run_id)
                    _match(run, job)
                    if (
                        len(job.image_hex) != SIZE * 2
                        or job.profile.sha256 != PROFILE
                        or job.profile.version != 1
                    ):
                        raise ExchangeError("Invalid image")
                    image = bytes.fromhex(job.image_hex)
                    if (
                        len(image) != SIZE
                        or sha256(image).hexdigest() != IMAGE
                        or monotonic_ns() >= end
                    ):
                        raise ExchangeError("Invalid job")
                    _put(self._out / "started.json", run, once=True)
                    self._run = run
                    self.check()
                    return PhysicalJob(run.run_id, self._attempt, job.profile, image)
            sleep(0.05)
        raise ExchangeError("No job")

    def check(self) -> None:
        if not self._run or self._stopped:
            raise ExchangeError("Worker stopped")
        try:
            lease = _get(self._in / "lease.json", _Lease)
            if not lease:
                raise ExchangeError("Missing lease")
            _match(self._run, lease)
            now = monotonic_ns()
            if not now < lease.until_ns <= now + _VALID:
                raise ExchangeError("Authorization expired")
        except BaseException:
            self._stopped = True
            raise

    def executing(self) -> None:
        self.check()
        if not self._run or self._executing:
            raise ExchangeError("Unexpected execution")
        _put(self._out / "executing.json", self._run)
        while True:
            self.check()
            ack = _get(self._in / "executing.json", _Run)
            if ack:
                _match(self._run, ack)
                self._executing = True
                return
            sleep(0.025)

    def complete(self, bundle: Bundle) -> None:
        self.check()
        if (
            not self._run
            or not self._executing
            or len(bundle.manifest) + sum(map(len, bundle.objects.values())) > _MAX
        ):
            raise ExchangeError("Unexpected result")
        message = _Result(
            **self._run.model_dump(),
            ok=True,
            manifest=b64encode(bundle.manifest).decode(),
            objects={k: b64encode(v).decode() for k, v in bundle.objects.items()},
        )
        self.check()
        _put(self._out / "result.json", message, once=True)
        self._stopped = True

    def fail(self) -> None:
        self._stopped = True
        if self._run:
            _put(
                self._out / "result.json",
                _Result(**self._run.model_dump(), ok=False, manifest="", objects={}),
                once=True,
            )


class Client:
    def __init__(self, inbox: Path, outbox: Path, attempt_id: UUID):
        self._in = inbox
        self._out = outbox
        self._hello = _Hello(session=uuid4(), attempt_id=attempt_id)
        self._ready = False
        self._used = False

    def ready(self) -> bool:
        if self._used:
            return False
        if self._ready:
            return True
        _private(self._in, self._out)
        if any((self._out / name).exists() for name in ("started.json", "result.json")):
            raise ExchangeError("Mailbox consumed")
        _put(self._in / "hello.json", self._hello)
        end = monotonic_ns() + 30 * _NS
        while monotonic_ns() < end:
            reply = _get(self._out / "ready.json", _Ready)
            if reply and reply.session == self._hello.session:
                self._ready = reply.attempt_id == self._hello.attempt_id and reply.ready
                return self._ready
            sleep(0.05)
        return False

    async def execute(
        self, job: PhysicalJob, check: LeaseCheck, executing: Callable[[], Awaitable[None]]
    ) -> Bundle:
        if self._used or not self._ready or job.attempt_id != self._hello.attempt_id:
            raise ExchangeError("Unexpected assignment")
        self._used = True
        run = _Run(**self._hello.model_dump(), run_id=job.run_id)

        # Only the sender can verify continuous renewal. The isolated worker
        # can spend several seconds in a diagnostic without polling the mailbox.
        last = 0

        def pulse(until: int) -> None:
            nonlocal last
            _put(
                self._in / "lease.json",
                _Lease(**run.model_dump(), until_ns=until),
                before=last if until else 0,
            )
            last = until

        async def wait() -> Bundle:
            acknowledged = False
            while True:
                check()
                if not acknowledged:
                    event = _get(self._out / "executing.json", _Run)
                    if event:
                        _match(run, event)
                        await executing()
                        check()
                        _put(self._in / "executing.json", run)
                        acknowledged = True
                reply = _get(self._out / "result.json", _Result, 2 * _MAX)
                if reply:
                    _match(run, reply)
                    if not acknowledged or not reply.ok:
                        raise ExchangeError("Execution failed")
                    bundle = Bundle(
                        b64decode(reply.manifest, validate=True),
                        {k: b64decode(v, validate=True) for k, v in reply.objects.items()},
                    )
                    if len(bundle.manifest) + sum(map(len, bundle.objects.values())) > _MAX:
                        raise ExchangeError("Oversized result")
                    check()
                    return bundle
                await asyncio.sleep(0.025)

        check()
        pulse(min(check.until_ns, monotonic_ns() + _VALID))
        task = asyncio.create_task(wait())
        try:
            _put(
                self._in / "job.json",
                _Job(**run.model_dump(), profile=job.profile, image_hex=job.image.hex()),
                once=True,
            )
            while not task.done():
                await asyncio.wait([task], timeout=0.25)
                check()
                if not task.done():
                    pulse(min(check.until_ns, monotonic_ns() + _VALID))
            return task.result()
        finally:
            task.cancel()
            try:
                pulse(0)
            finally:
                await asyncio.gather(task, return_exceptions=True)
