"""Run one network-side PA1 exchange. Linux service account, no instrument access."""

import argparse
import os
import re
import sqlite3
import stat
import sys
from collections.abc import Generator
from contextlib import closing, contextmanager
from importlib.metadata import version
from pathlib import Path
from tempfile import NamedTemporaryFile
from uuid import UUID

from crat_contracts import api
from crat_contracts.common import Contract
from crat_contracts.rest import SUPPORTED

from .claims import ClaimError
from .pa1_exchange import Client, ExchangeError
from .physical import PhysicalController, PhysicalHTTPS


class _Identity(Contract):
    attempt_id: UUID
    origin: str
    credentials: api.RunnerCredentials


def _private(info: os.stat_result) -> None:
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_nlink != 1
        or stat.S_IMODE(info.st_mode) != 0o600
        or (os.name == "posix" and info.st_uid != os.geteuid())
    ):
        raise PermissionError("Expected private file")


def _read(path: Path) -> bytes:
    if sys.platform != "linux":
        raise PermissionError("Linux required")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as src:
        info = os.fstat(fd)
        _private(info)
        data = src.read(16385)
        if not 0 < len(data) <= 16384 or len(data) != info.st_size:
            raise ValueError("Invalid file size")
        return data


def _identity(
    state: Path, origin: str, remote: PhysicalHTTPS, attempt: UUID, invite: Path | None
) -> api.RunnerCredentials:
    path = state / "pa1-identity.json"
    try:
        data = _read(path)
    except FileNotFoundError:
        if invite is None:
            raise ValueError("Invitation required") from None
        token = _read(invite).decode("ascii").rstrip("\r\n")
        if not re.fullmatch("[a-zA-Z0-9_-]{16,256}", token):
            raise ValueError("Invalid invitation") from None
        credentials = remote.register(
            api.Registration(
                schema_version="1.0",
                token=token,
                runner_version=version("crat-runner"),
                supported_protocols=("1.1",),
                supported_schemas=SUPPORTED.document_versions,
            )
        )
        identity = _Identity(attempt_id=attempt, origin=origin, credentials=credentials)
        tmp = NamedTemporaryFile(dir=state, delete=False)
        try:
            with tmp:
                tmp.write(identity.model_dump_json().encode())
                tmp.flush()
                os.fsync(tmp.fileno())
            os.link(tmp.name, path)
        finally:
            os.unlink(tmp.name)
        if sys.platform == "linux":
            directory = os.open(state, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        return credentials
    existing = _Identity.model_validate_json(data, strict=True)
    if existing.attempt_id != attempt or existing.origin != origin:
        raise ValueError("Different registration")
    return existing.credentials


@contextmanager
def _owner(state: Path) -> Generator[Path]:
    if sys.platform != "linux" or os.geteuid() == 0:
        raise PermissionError("Linux service account required")
    import fcntl

    state.mkdir(mode=0o700, exist_ok=True)
    info = state.lstat()
    if (
        not stat.S_ISDIR(info.st_mode)
        or stat.S_IMODE(info.st_mode) != 0o700
        or info.st_uid != os.geteuid()
    ):
        raise PermissionError("Private state required")
    if any(
        (state / name).exists()
        for name in ("identity.json", "monitor-identity.json", "controller.sqlite")
    ):
        raise PermissionError("Separate state required")
    flags = os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK
    fd = os.open(state / "owner.lock", flags, 0o600)
    try:
        _private(os.fstat(fd))
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        path = state / "pa1-controller.sqlite"
        database = os.open(path, flags, 0o600)
        try:
            _private(os.fstat(database))
        finally:
            os.close(database)
        yield path
    finally:
        os.close(fd)


def run(
    origin: str, state_dir: Path, attempt_id: UUID, invite: Path | None, inbox: Path, outbox: Path
) -> str:
    if not attempt_id.int or not all(p.is_absolute() for p in (state_dir, inbox, outbox)):
        raise ValueError("Invalid PA1 service parameters")
    if any(
        state_dir.resolve().is_relative_to(path.resolve())
        or path.resolve().is_relative_to(state_dir.resolve())
        for path in (inbox, outbox)
    ):
        raise ValueError("Private state must be outside the exchange")
    with _owner(state_dir) as path:
        remote = PhysicalHTTPS(origin)
        auth = _identity(state_dir, origin, remote, attempt_id, invite)
        client = Client(inbox, outbox, attempt_id)
        with closing(sqlite3.connect(path, timeout=0, check_same_thread=False)) as db:
            return PhysicalController(
                db, auth, remote, attempt_id=attempt_id, ready=client.ready, execute=client.execute
            ).once()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Одна физическая попытка PA1 по K2")
    parser.add_argument("--origin", required=True)
    parser.add_argument("--state-dir", required=True, type=Path)
    parser.add_argument("--attempt-id", required=True, type=UUID)
    parser.add_argument("--invite", type=Path, metavar="FILE")
    parser.add_argument("--inbox", type=Path, default=Path("/var/lib/crat-pa1/inbox"))
    parser.add_argument("--outbox", type=Path, default=Path("/var/lib/crat-pa1/outbox"))
    args = parser.parse_args(argv)
    try:
        result = run(
            args.origin, args.state_dir, args.attempt_id, args.invite, args.inbox, args.outbox
        )
    except ClaimError:
        print("Не удалось подтвердить обмен PA1 с сервером", file=sys.stderr)
        return 2
    except (OSError, ValueError, sqlite3.Error, ExchangeError):
        print("Проверьте регистрацию, доступы и локальное состояние PA1", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130
    print(result)
    return 0 if result == "COMPLETED" else 1


if __name__ == "__main__":
    sys.exit(main())
