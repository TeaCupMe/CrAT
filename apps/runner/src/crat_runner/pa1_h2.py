"""Explicit local H2 read. Never called by K2, passive diagnostics or the monitor."""

import os
import re
import stat
import sys
from collections.abc import Generator
from contextlib import contextmanager, nullcontext
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic

from .f411_images import PAIR, CheckError, read_bounded, validate_pair, verify_readback
from .instruments import DriverError
from .jlink_capture import Capture, Commander
from .pa1_h1 import Readiness, trusted_manifest
from .pi_inventory import pinned

STATE = Path("/var/lib/crat-runner")
_RELEASES = Path("/opt/crat-runner/releases")
_SUFFIXES = ("idcode.bin", "flash-kib.bin", "readback.bin")


def installed_manifest(trial: bool) -> bytes:
    # Never search a user-supplied build, checkout, PATH or working directory.
    release = Path(sys.prefix).resolve().parent
    if release.parent != _RELEASES or not re.fullmatch("[0-9a-f]{20}", release.name):
        raise CheckError("installed_release_required")
    return trusted_manifest(release / ("f411-pa1-brr136.sha256" if trial else "f411.sha256"))


def _private(directory: Path) -> None:
    info = directory.stat()
    if not stat.S_ISDIR(info.st_mode) or (
        os.name == "posix" and (info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700)
    ):
        raise CheckError("private_directory_required")


@contextmanager
def exclusive_session() -> Generator[None]:
    if sys.platform != "linux" or not os.geteuid():
        raise CheckError("unsupported_account")
    import fcntl

    # The fixed service directory is shared by all H2 invocations regardless
    # of their kit ID, release, output path or image choice.
    fd = os.open(STATE, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        _private(Path(f"/proc/self/fd/{fd}"))
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise CheckError("session_busy") from exc
        yield
    finally:
        os.close(fd)


def _prepare(records: Path, role: str, pair: dict[str, bytes]) -> bytes | None:
    _private(records)
    other = "reference" if role == "partial" else "partial"
    files = {path.name for path in records.iterdir()}
    if not files:
        return None
    if files != {f"{other}.{suffix}" for suffix in _SUFFIXES}:
        raise CheckError("output_conflict")
    verify_readback(other, pair[other], records)
    return read_bounded(records / f"{other}.idcode.bin", 4)


def _require(reader: Commander) -> None:
    if reader.authorize() is not True:
        raise CheckError("engineering_approval_required")


def _save(records: Path, role: str, result: Capture, reader: Commander) -> None:
    # Stage files privately, never replace a previous successful capture.
    linked: list[Path] = []
    with TemporaryDirectory(dir=records, prefix=".h2-") as work:
        for suffix, data in zip(
            _SUFFIXES, (result.idcode, result.size_kib, result.image), strict=True
        ):
            fd = os.open(Path(work) / suffix, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
        _require(reader)
        try:
            for suffix in _SUFFIXES:
                target = records / f"{role}.{suffix}"
                os.link(Path(work) / suffix, target)
                linked.append(target)
            _require(reader)
        except BaseException:
            for target in linked:
                target.unlink(missing_ok=True)
            raise


def capture(
    source: Readiness,
    *,
    image: str | None,
    build: Path | None,
    pa1_brr136: bool = False,
    records: Path | None = None,
) -> dict[str, object]:
    """One redacted journal entry. Only matching captures can leave the temporary directory."""
    started = monotonic()
    report: dict[str, object] = {
        "schema": "crat.blackpill.pa1.h2-capture/1",
        "started_at": datetime.now(UTC).isoformat(),
        "image": image if image in PAIR else None,
        "image_set": ("pa1-brr136" if pa1_brr136 else "baseline") if image in PAIR else None,
        "write_authorized": False,
        "jobs_authorized": False,
        "saved": False,
        "ok": False,
    }
    stage = "selection"
    try:
        if image is None:
            if build is not None or records is not None or pa1_brr136:
                raise CheckError("invalid_selection")
        elif image not in PAIR or build is None:
            raise CheckError("invalid_selection")
        stage = "session"
        with (
            exclusive_session(),
            pinned(records) if records is not None else nullcontext() as output,
        ):
            prior = None
            expected = b""
            if image is not None and build is not None:
                stage = "images"
                pair = validate_pair(build, installed_manifest(pa1_brr136), pa1_brr136=pa1_brr136)
                expected = pair[image]
                if output is not None:
                    stage = "output"
                    prior = _prepare(output, image, pair)
            stage = "h1"
            reader = source.reader()
            stage = "capture"
            result = reader.capture(len(expected))
            stage = "verify"
            if image is not None:
                result.verify(expected)
                if prior is not None and prior != result.idcode:
                    raise CheckError("target_revision_mismatch")
                if output is not None:
                    stage = "output"
                    _save(output, image, result, reader)
                    report["saved"] = True
        stage = "complete"
        report["ok"] = True
    except (CheckError, DriverError) as error:
        report["problem"] = error.reason if isinstance(error, DriverError) else str(error)
    except PermissionError:
        report["problem"] = "engineering_approval_required" if stage == "h1" else "access_denied"
    except (OSError, ValueError, RuntimeError):
        report["problem"] = "unavailable"
    except KeyboardInterrupt:
        report["problem"] = "interrupted"
    report["stage"] = stage
    report["elapsed_ms"] = int((monotonic() - started) * 1000)
    return report
