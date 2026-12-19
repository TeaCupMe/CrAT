"""Bounded F411 protocol for a private OpenOCD 0.12 Tcl pipe. No process launch."""

import os
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import Path
from stat import S_IMODE
from typing import Protocol
from uuid import UUID

from . import jlink_program as jp
from .instruments import DeviceInfo, DriverError
from .openocd_pipe import OpenOcdPipe

type Check = Callable[[], None]
_ARGV = ("/usr/bin/openocd", "-f", "/proc/self/fd/4")
_ERASE = tuple(f"flash erase_sector 0 {sector} {sector}" for sector in jp.SECTORS)
_WRITE = "flash write_bank 0 /proc/self/fd/3 0"
_SIZE = 512 * 1024
# RM0383, table 6. No second bank, OTP region or SRAM work area is registered.
_SECTOR_KIB = (16, 16, 16, 16, 64, 128, 128, 128)


class Pipe(Protocol):
    """One isolated process. Bound frames, check during waits and seal both files."""

    @property
    def simulated(self) -> bool: ...
    def start(self, argv: tuple[str, ...], image: bytes, config: bytes, check: Check) -> None: ...
    def request(self, frame: bytes, check: Check) -> bytes: ...
    def close(self) -> None: ...


@dataclass(frozen=True, slots=True, repr=False)
class Binding:
    uid_sha256: str
    options_sha256: str


@dataclass(frozen=True, slots=True)
class Bench:
    kit_id: UUID
    target_id: UUID
    uid_sha256: str = field(repr=False)
    probe_serial: str = field(repr=False)
    bootloader_absent: bool


def _require(condition: bool, reason: str) -> None:
    if not condition:
        raise DriverError("probe", "openocd", reason)


def _config(serial: str, programming: bool) -> bytes:
    _require(
        type(serial) is str
        and re.fullmatch("[1-9][0-9]{0,9}", serial) is not None
        and int(serial) <= 0xFFFFFFFF,
        "invalid_probe",
    )
    return (
        "gdb_port disabled\ntelnet_port disabled\ntcl_port pipe\n"
        "adapter driver jlink\n"
        f"adapter serial {serial}\n"
        "transport select swd\nadapter speed 1000\n"
        "swd newdap pa1 cpu -expected-id 0x2ba01477\n"
        "dap create pa1.dap -chain-position pa1.cpu\n"
        "target create pa1.cpu cortex_m -endian little -dap pa1.dap\n"
        + (
            "reset_config srst_only srst_nogate\nflash bank pa1.flash stm32f2x 0 0 0 0 pa1.cpu\n"
            if programming
            else ""
        )
        + "init\n"
    ).encode("ascii")


def _rpc(pipe: Pipe, command: str, check: Check) -> str:
    check()
    frame = (
        "if {[catch {" + command + '} result]} {set reply ERR} else {set reply "OK:$result"}\x1a'
    )
    raw = pipe.request(frame.encode("ascii"), check)
    check()
    _require(
        type(raw) is bytes
        and len(raw) <= 32768
        and raw.startswith(b"OK:")
        and raw.endswith(b"\x1a")
        and raw.count(b"\x1a") == 1
        and b"\0" not in raw
        and raw.isascii(),
        "invalid_reply",
    )
    return raw[3:-1].decode("ascii").strip()


def _read(pipe: Pipe, address: int, width: int, count: int, check: Check) -> bytes:
    words = _rpc(pipe, f"read_memory 0x{address:08x} {width} {count}", check).split()
    _require(len(words) == count, "invalid_length")
    data = bytearray()
    for word in words:
        _require(
            re.fullmatch(r"0x[0-9A-Fa-f]{1,8}|0|[1-9][0-9]{0,9}", word) is not None, "invalid_word"
        )
        value = int(word, 0)
        _require(value < (1 << width), "invalid_word")
        data.extend(value.to_bytes(width // 8, "little"))
    return bytes(data)


def _identity(pipe: Pipe, check: Check) -> Binding:
    device = _read(pipe, 0xE0042000, 32, 1, check)
    _require(device == b"\x31\x64\x00\x10", "wrong_target")
    _require(_read(pipe, 0x1FFF7A22, 16, 1, check) == b"\x00\x02", "wrong_target")
    uid = _read(pipe, 0x1FFF7A10, 32, 3, check)
    _require(uid not in (bytes(12), b"\xff" * 12), "invalid_uid")
    regs = _read(pipe, 0x40023C0C, 32, 3, check)
    sr = int.from_bytes(regs[:4], "little")
    cr = int.from_bytes(regs[4:8], "little")
    options = int.from_bytes(regs[8:], "little")
    # Allow EOP but no errors, busy or pending operation. Require both locks,
    # RDP level 0, nWRP for all eight sectors and no PCROP mode.
    _require(sr in (0, 1) and cr == 0x80000000, "flash_state")
    _require((options & 0x80FFFF03) == 0x00FFAA01, "protected")
    return Binding(sha256(uid).hexdigest(), sha256(regs[8:]).hexdigest())


def read_binding(probe_serial: str, pipe: Pipe, check: Check) -> Binding:
    """Local preflight only. Caller owns the read grant and exclusive session."""
    config = _config(probe_serial, False)
    check()
    try:
        pipe.start(_ARGV, b"", config, check)
        return _identity(pipe, check)
    finally:
        pipe.close()


def _geometry(report: str) -> None:
    # 'flash info' uses relative offsets. Ignore the free-form chip description.
    lines = [line.strip() for line in report.splitlines() if line.strip().startswith("#")]
    _require(
        len(lines) == 9
        and re.fullmatch(
            r"#0 : stm32f2x at 0x0{1,9}8000000, size 0x00080000, buswidth 0, chipwidth 0", lines[0]
        )
        is not None,
        "wrong_bank",
    )
    offset = 0
    for n, kib in enumerate(_SECTOR_KIB):
        size = kib * 1024
        expected = f"#{n:3}: 0x{offset:08x} (0x{size:x} {kib}kB) not protected"
        _require(lines[n + 1] == expected, "wrong_sector")
        offset += size


def _sync(directory: Path) -> None:
    if os.name == "posix":
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def _reserve(path: Path) -> bool:
    try:
        fd = os.open(path, os.O_EXCL | os.O_CREAT | os.O_WRONLY, 0o600)
    except FileExistsError:
        return False
    try:
        os.fsync(fd)
        _sync(path.parent)
    finally:
        os.close(fd)
    return True


class OpenOcdTransport:
    """One session. A pending marker survives process exit and any uncertain outcome."""

    _model = True

    def __init__(self, settings: Bench, build: Path, pipe: Pipe, state_dir: Path):
        _require(type(settings) is Bench and settings.bootloader_absent is True, "invalid_bench")
        self._config = _config(settings.probe_serial, True)
        self._settings = settings
        self._pair = jp.validate_pair(build, jp.installed_manifest(True), pa1_brr136=True)
        self._pipe = pipe
        self._pending = state_dir / "pa1-trial.pending"
        self._permit: jp.TrialPermit | None = None
        self._outside = ""
        self._dirty = False
        self._armed = False
        self._fault = False
        self._erased = 0
        self._reads = 0
        self._written = False
        self._committed = False
        self._closed = False

    @property
    def simulated(self) -> bool:
        return self._pipe.simulated

    def claim(self, permit: jp.TrialPermit, check: Check) -> bool:
        check()
        _require(self.simulated is self._model, "physical_backend_disabled")
        _require(not self._closed and not self._fault and self._permit is None, "invalid_state")
        _require(
            type(permit) is jp.TrialPermit
            and type(permit.request_id) is UUID
            and permit.request_id.int != 0
            and permit.kit_id == self._settings.kit_id
            and permit.target_id == self._settings.target_id
            and (permit.flash_start, permit.flash_end_exclusive) == (jp.ORIGIN, jp.END)
            and permit.role in self._pair,
            "wrong_permit",
        )
        root = self._pending.parent
        _require(root.is_dir() and not root.is_symlink(), "unsafe_state")
        if os.name == "posix":
            info = root.stat()
            _require(S_IMODE(info.st_mode) == 0o700 and info.st_uid == os.geteuid(), "unsafe_state")
        if not _reserve(self._pending):
            return False
        if not _reserve(root / ("pa1-trial.used-" + permit.request_id.hex)):
            self._pending.unlink()
            _sync(root)
            return False
        self._permit = permit
        try:
            check()
            self._pipe.start(_ARGV, self._pair[permit.role], self._config, check)
            self._check_target(check)
            _rpc(self._pipe, "halt 1000", check)
            self._check_target(check, halted=True)
            _geometry(_rpc(self._pipe, "flash info 0", check))
            return True
        except BaseException:
            self.block()
            self.release()
            raise

    def _check_target(self, check: Check, *, halted: bool = False) -> None:
        permit = self._permit
        if permit is None or self._closed or self._fault or self.simulated is not self._model:
            raise DriverError("probe", "openocd", "invalid_state")
        actual = _identity(self._pipe, check)
        _require(
            actual == Binding(self._settings.uid_sha256, permit.expected_options_sha256),
            "binding_changed",
        )
        if halted:
            _require(_rpc(self._pipe, "pa1.cpu curstate", check) == "halted", "not_halted")

    def _region(self, base: int, size: int, check: Check) -> bytes:
        # 1024 words keep even maximal decimal responses below the pipe limit.
        return b"".join(
            _read(self._pipe, base + offset, 32, 1024, check) for offset in range(0, size, 4096)
        )

    def inspect(self, check: Check) -> jp.Status:
        self._check_target(check, halted=True)
        permit = self._permit
        assert permit is not None
        if not self._outside or self._dirty:
            outside = sha256(self._region(jp.END, _SIZE - jp.WINDOW, check)).hexdigest()
            _require(not self._outside or self._outside == outside, "outside_changed")
            self._outside = outside
            self._dirty = False
            self._check_target(check, halted=True)
        return jp.Status(
            permit.kit_id,
            permit.target_id,
            b"\x31\x64\x00\x10",
            b"\x00\x02",
            permit.expected_options_sha256,
            self._outside,
            True,
            True,
            True,
            False,
            0,
        )

    def arm(self, check: Check) -> bool:
        self._check_target(check, halted=True)
        _require(
            not self._armed and bool(self._outside) and self._pending.is_file(), "not_reserved"
        )
        self._armed = True
        return True

    def erase_sector(self, number: int, check: Check) -> None:
        _require(
            self._armed and type(number) is int and number in jp.SECTORS and number == self._erased,
            "invalid_sector",
        )
        self._check_target(check, halted=True)
        _rpc(self._pipe, _ERASE[number], check)
        self._erased += 1
        self._dirty = self._erased == 4

    def read_window(self, check: Check) -> bytes:
        _require(self._erased == 4 and not self._dirty and not self._committed, "invalid_state")
        self._check_target(check, halted=True)
        data = self._region(jp.ORIGIN, jp.WINDOW, check)
        permit = self._permit
        assert permit is not None
        expected = self._pair[permit.role].ljust(jp.WINDOW, b"\xff") if self._written else jp.ERASED
        _require(data == expected, "readback_mismatch")
        self._reads += 1
        return data

    def program_origin(self, image: bytes, check: Check) -> None:
        permit = self._permit
        _require(
            permit is not None
            and self._reads == 1
            and not self._written
            and type(image) is bytes
            and image == self._pair[permit.role],
            "unexpected_image",
        )
        self._check_target(check, halted=True)
        _rpc(self._pipe, _WRITE, check)
        self._written = self._dirty = True

    def commit(self, check: Check) -> bool:
        self._check_target(check, halted=True)
        _require(self._written and self._reads == 3 and not self._committed, "invalid_state")
        self._committed = True
        return True

    def reset_verified(self, run: bool, check: Check) -> None:
        _require(self._committed and type(run) is bool, "invalid_state")
        self._check_target(check)
        _rpc(self._pipe, "reset run" if run else "reset halt", check)
        state = "running" if run else "halted"
        _rpc(self._pipe, f"pa1.cpu arp_waitstate {state} 1000", check)
        self._check_target(check)
        _require(_rpc(self._pipe, "pa1.cpu curstate", check) == state, "wrong_reset_state")

    def block(self) -> None:
        self._fault = True

    def release(self) -> None:
        if self._permit is None or self._closed:
            return
        self._closed = True
        self._pipe.close()
        if not self._fault and (self._committed or not self._armed):
            self._pending.unlink()
            _sync(self._pending.parent)


class _IsolatedTransport(OpenOcdTransport):
    _model = False

    def __init__(self, settings: Bench, build: Path, state_dir: Path):
        super().__init__(settings, build, OpenOcdPipe(), state_dir)


class _PhysicalProgrammer(jp.TrialProgrammer):
    info = DeviceInfo(
        "probe", "linux.openocd_jlink", "0.12.0", frozenset({"flash", "reset"}), False
    )

    def flash(self, image: bytes, *, address: int, sha256: str) -> None:
        super().flash(image, address=address, sha256=sha256)
        self.verify(image, address=address)

    def reset(self) -> None:
        self.reset_run()

    def hold_reset(self) -> None:
        self.reset_halt()

    def __init__(
        self,
        settings: Bench,
        build: Path,
        state_dir: Path,
        *,
        authorize: Callable[[], jp.TrialPermit | None],
        timeout_seconds: int,
    ):
        super().__init__(
            _IsolatedTransport(settings, build, state_dir),
            build,
            authorize=authorize,
            timeout_seconds=timeout_seconds,
        )


def physical_programmer(
    settings: Bench,
    build: Path,
    state_dir: Path,
    *,
    authorize: Callable[[], jp.TrialPermit | None],
    timeout_seconds: int = 60,
) -> jp.TrialProgrammer:
    """Explicit local assembly only. The caller owns the engineering grant and H2 lock."""
    return _PhysicalProgrammer(
        settings, build, state_dir, authorize=authorize, timeout_seconds=timeout_seconds
    )
