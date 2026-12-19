"""CLI lifecycle and credential storage for the virtual K2 service."""

import os
import sqlite3
import sys
from contextlib import closing
from getpass import getpass
from importlib.metadata import version
from pathlib import Path
from tempfile import NamedTemporaryFile
from time import monotonic, sleep
from uuid import UUID

from crat_contracts.api import Registration, RunnerCredentials
from crat_contracts.common import Contract
from crat_contracts.rest import SUPPORTED

from .claims import ClaimError, HTTPSClaims, Rejected
from .controller import Controller
from .storage import DEFAULT_POLICY, StoragePolicy, set_protection


class Identity(Contract):
    origin: str
    credentials: RunnerCredentials


def _private(directory: Path) -> Path:
    if directory.is_symlink() or (os.name == "posix" and directory.stat().st_mode & 0o077):
        raise ValueError("Use a private runner directory")
    monitor = directory / "monitor-identity.json"
    if monitor.exists() or monitor.is_symlink() or (directory / "monitor-owner.sqlite").exists():
        raise ValueError("Use a dedicated virtual runner directory")
    return directory / "identity.json"


def replace_identity(directory: Path, identity: Identity) -> None:
    path = _private(directory)
    # Keep the old registration readable on a crash or failed write.
    pending_file = NamedTemporaryFile(dir=directory, delete=False)
    pending = Path(pending_file.name)
    try:
        with pending_file as output:
            output.write(identity.model_dump_json().encode())
            output.flush()
            os.fsync(output.fileno())
        os.replace(pending, path)
    finally:
        pending.unlink(missing_ok=True)


def register(directory: Path, origin: str, ca_file: str | None) -> int:
    try:
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        path = _private(directory)
        if path.exists() or path.is_symlink():
            print("Каталог уже содержит регистрацию", file=sys.stderr)
            return 2
        transport = HTTPSClaims(origin, ca_file=ca_file)
        token = getpass("Одноразовый токен: ") if sys.stdin.isatty() else sys.stdin.readline()
        auth = transport.register(
            Registration(
                schema_version="1.0",
                token=token.strip(),
                runner_version=version("crat-runner"),
                supported_protocols=SUPPORTED.runner_protocols,
                supported_schemas=SUPPORTED.document_versions,
            )
        )
        data = Identity(origin=origin, credentials=auth)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as output:
            output.write(data.model_dump_json().encode())
            output.flush()
            os.fsync(output.fileno())
        print(auth.runner_id)
        return 0
    except (ClaimError, OSError, ValueError, EOFError):
        print("Не удалось зарегистрировать виртуальный стенд", file=sys.stderr)
        return 2


def _loop(controller: Controller, once: bool) -> int:
    poll_at = 0.0
    while True:
        try:
            result = controller.once(poll=monotonic() >= poll_at)
        except ClaimError as exc:
            if isinstance(exc, Rejected):
                print(f"Сервер вернул HTTP {exc.status}", file=sys.stderr)
                if exc.status in (401, 403):
                    return 2
                delay = exc.retry_after or 5
            else:
                print("Обмен с сервером прерван", file=sys.stderr)
                delay = 5
            if once:
                return 2
            sleep(delay)
            continue
        if controller.pressure == "warning":
            print("Мало свободного места на диске раннера", file=sys.stderr)
        print(result, flush=True)
        if once or result == "STOP":
            return 0 if result in {"COMPLETED", "IDLE", "STOP"} else 1
        if result == "IDLE":
            poll_at = monotonic() + controller.timing.poll_seconds
        if result in {"READY", "IDLE"}:
            sleep(max(0.0, min(poll_at - monotonic(), controller.timing.heartbeat_seconds)))
        elif result in {"MAINTENANCE", "SELF_TEST", "RELOAD_PROFILE", "STORAGE_FULL"}:
            sleep(controller.timing.heartbeat_seconds)


def protect_result(directory: Path, run_id: UUID, *, release: bool) -> int:
    try:
        _private(directory)
        database = directory / "controller.sqlite"
        if database.is_symlink() or not database.is_file():
            raise ValueError("Missing database")
        with closing(sqlite3.connect(database)) as db:
            set_protection(db, run_id, not release)
        return 0
    except (OSError, ValueError, sqlite3.Error):
        print("Не удалось найти комплект или изменить защиту", file=sys.stderr)
        return 2


def serve(
    directory: Path, ca_file: str | None, once: bool, *, storage: StoragePolicy = DEFAULT_POLICY
) -> int:
    try:
        path = _private(directory)
        # A second process must not mark an executing run as interrupted.
        with closing(sqlite3.connect(directory / "owner.sqlite", timeout=0)) as lock:
            lock.execute("BEGIN EXCLUSIVE")
            identity = Identity.model_validate_json(path.read_bytes(), strict=True)
            remote = HTTPSClaims(identity.origin, ca_file=ca_file)

            def save(auth: RunnerCredentials) -> None:
                replace_identity(directory, Identity(origin=identity.origin, credentials=auth))

            with closing(
                sqlite3.connect(directory / "controller.sqlite", check_same_thread=False)
            ) as db:
                return _loop(
                    Controller(
                        db, identity.credentials, remote, save_identity=save, storage=storage
                    ),
                    once,
                )
    except (OSError, ValueError, sqlite3.Error):
        print("Проверьте параметры, доступ и каталог состояния раннера", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130
