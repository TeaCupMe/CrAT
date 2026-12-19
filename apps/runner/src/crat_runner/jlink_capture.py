"""H2 only. Bounded F411 register and Flash readback through SEGGER J-Link Commander."""

import os
import re
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic

from crat_scenario.hardware import get_platform
from crat_scenario.image import MAX_FIRMWARE_BYTES

from .instruments import DriverError
from .pi_inventory import pinned

PLATFORM = get_platform("stm32f411ceu6")
IDCODE = 0xE0042000
FLASH_KIB = 0x1FFF7A22


def check_identity(idcode: bytes, size_kib: bytes) -> None:
    """STM32F411xC and xE share a DEV_ID. Check the density independently."""
    if (
        len(idcode) != 4
        or int.from_bytes(idcode, "little") & 0xFFF != 0x431
        or len(size_kib) != 2
        or int.from_bytes(size_kib, "little") * 1024 != PLATFORM.flash.size_bytes
    ):
        raise ValueError("unexpected_target")


@dataclass(frozen=True)
class Capture:
    idcode: bytes
    size_kib: bytes
    image: bytes = field(repr=False)

    def verify(self, expected: bytes) -> None:
        check_identity(self.idcode, self.size_kib)
        if not 0 < len(expected) <= MAX_FIRMWARE_BYTES or self.image != expected:
            raise DriverError("probe", "verify", "readback_mismatch")


def _read_exact(path: Path, length: int) -> bytes:
    with pinned(path) as selected:
        if selected.stat().st_size != length or not selected.is_file():
            raise DriverError("probe", "read", "invalid_length")
        with selected.open("rb") as stream:
            value = stream.read(length + 1)
    if len(value) != length:
        raise DriverError("probe", "read", "invalid_length")
    return value


@dataclass(frozen=True)
class Commander:
    """Local H2 transport only. A SWD attach may disturb the target even for reads.

    The caller owns the bench exclusively and must continually attest H1 and
    the live USB binding. Never call this from passive discovery or K2.
    """

    serial: str = field(repr=False)
    speed_khz: int
    authorize: Callable[[], bool] = field(repr=False)
    timeout_seconds: int = 15

    def __post_init__(self) -> None:
        if not re.fullmatch(r"[1-9][0-9]{0,9}", self.serial):
            raise ValueError("invalid_probe_selector")
        if type(self.speed_khz) is not int or not 1 <= self.speed_khz <= 1000:
            raise ValueError("invalid_swd_speed")
        if type(self.timeout_seconds) is not int or not 1 <= self.timeout_seconds <= 60:
            raise ValueError("invalid_timeout")

    def _require_access(self) -> None:
        if self.authorize() is not True:
            raise DriverError("probe", "access", "engineering_approval_required")
        if sys.platform != "linux" or os.geteuid() == 0:
            raise DriverError("probe", "access", "unsupported_host")

    def _invoke(self, work: Path) -> None:
        self._require_access()
        deadline = monotonic() + self.timeout_seconds
        # No shell, inherited stdin, dynamic command text or vendor logs in the API.
        with subprocess.Popen(
            [
                "/opt/SEGGER/JLink/JLinkExe",
                "-USB",
                self.serial,
                "-Device",
                "STM32F411CE",
                "-If",
                "SWD",
                "-Speed",
                str(self.speed_khz),
                "-NoGui",
                "1",
                "-ExitOnError",
                "1",
                "-AutoConnect",
                "1",
                "-CommandFile",
                "inspect.jlink",
            ],
            cwd=work,
            env={"PATH": "/usr/bin:/bin", "HOME": str(work), "LANG": "C"},
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
        ) as process:
            try:
                while True:
                    self._require_access()
                    remaining = deadline - monotonic()
                    if remaining <= 0:
                        raise DriverError("probe", "read", "commander_timeout")
                    try:
                        code = process.wait(timeout=min(remaining, 0.1))
                    except subprocess.TimeoutExpired:
                        continue
                    if monotonic() >= deadline:
                        raise DriverError("probe", "read", "commander_timeout")
                    if code:
                        raise DriverError("probe", "read", "commander_failed")
                    return
            finally:
                if process.poll() is None:
                    process.kill()

    def capture(self, length: int = 0) -> Capture:
        """Read two documented identity registers and optionally a bounded Flash prefix."""
        if type(length) is not int or not 0 <= length <= MAX_FIRMWARE_BYTES:
            raise ValueError("invalid_readback_size")
        self._require_access()
        commands = [
            f"SaveBin idcode.bin 0x{IDCODE:08X} 4",
            f"SaveBin flash-kib.bin 0x{FLASH_KIB:08X} 2",
        ]
        if length:
            commands.append(f"SaveBin readback.bin 0x{PLATFORM.flash.start:08X} 0x{length:X}")
        try:
            with TemporaryDirectory(prefix="crat-probe-") as directory:
                work = Path(directory)
                (work / "inspect.jlink").write_text(
                    "\n".join([*commands, "Exit", ""]), encoding="ascii"
                )
                self._invoke(work)
                self._require_access()
                code = _read_exact(work / "idcode.bin", 4)
                size_kib = _read_exact(work / "flash-kib.bin", 2)
                check_identity(code, size_kib)
                image = _read_exact(work / "readback.bin", length) if length else b""
                return Capture(code, size_kib, image)
        except ValueError:
            raise DriverError("probe", "identify", "unexpected_target") from None
        except OSError:
            raise DriverError("probe", "read", "commander_io") from None
