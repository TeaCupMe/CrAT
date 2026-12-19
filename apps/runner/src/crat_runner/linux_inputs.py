"""Explicit, opt-in binding of a live pair. The caller owns admission and programming."""

import os
import re
import stat
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from crat_contracts.hardware import GpioLink, HardwareProfile, HostGpio, UartLink, UsbUart
from crat_scenario.hardware import validate_profile

from .bench import lab_output_pin
from .bench_map import BenchMap, Inventory
from .instruments import Instrument
from .linux_devices import MODE, LinuxGpio, LinuxUart
from .linux_transport import InputLine, LinuxClock, Terminal
from .pi_inventory import PiInventory, pinned, text


@dataclass(frozen=True)
class _Pair:
    uart: Path
    gpio: Path


def _pair(mapping: BenchMap, snapshot: Inventory) -> _Pair:
    serial = snapshot.usb_candidates.serial
    access = snapshot.usb_access.get("serial")
    selector = mapping.serial
    if (
        snapshot.scope != "bench"
        or snapshot.problems
        or snapshot.warnings
        or not re.fullmatch(r"Raspberry Pi 3 Model B( Rev [0-9.]+)?", snapshot.host)
        or snapshot.os != ["ubuntu", "24.04"]
        or len(serial) != 1
        or (serial[0].port, serial[0].vid, serial[0].pid)
        != (selector.port, selector.vid, selector.pid)
        or len(serial[0].tty) != 1
        or not re.fullmatch("ttyUSB[0-9]+", serial[0].tty[0])
        or "cp210x" not in serial[0].drivers
        or access is None
        or access.status != "rw"
        or access.path != "/dev/" + serial[0].tty[0]
        or len(snapshot.gpio) != 1
    ):
        raise ValueError("Expected one matched CP2102 and one GPIO controller")
    name = snapshot.gpio[0]
    chip = snapshot.gpio_info.get(name)
    if (
        chip is None
        or chip.model_dump()
        != {"name": name, "label": mapping.gpio.label, "lines": mapping.gpio.lines}
        or set(snapshot.gpio_info) != {name}
        or snapshot.gpio_labels.get(name, mapping.gpio.label) != mapping.gpio.label
        or snapshot.gpio_candidates not in (None, [name])
    ):
        raise ValueError("Unexpected GPIO inventory")
    return _Pair(Path("/dev") / serial[0].tty[0], Path("/dev") / name)


def _identity(path: Path, metadata: Path) -> tuple[int, int, int]:
    if sys.platform != "linux":
        raise OSError("Unsupported system")
    status = path.stat()
    if not stat.S_ISCHR(status.st_mode) or text(metadata / "dev") != (
        f"{os.major(status.st_rdev)}:{os.minor(status.st_rdev)}"
    ):
        raise OSError("Device number changed")
    return status.st_dev, status.st_ino, status.st_rdev


class _Session:
    def __init__(
        self, pair: _Pair, selectors: BenchMap, expected: Inventory, authorize: Callable[[], bool]
    ):
        self.pair, self.selectors, self.expected = pair, selectors, expected
        self.authorize = authorize
        self.tty = Path("/sys/class/tty") / pair.uart.name
        self.chip = Path("/sys/bus/gpio/devices") / pair.gpio.name
        self.usb = Path("/sys/bus/usb/devices") / selectors.serial.port
        self.signature: tuple[object, ...] | None = None

    def _signature(self) -> tuple[object, ...]:
        device = text(self.usb / "devnum")
        if not device.isdecimal() or self.pair.uart.is_symlink() or self.pair.gpio.is_symlink():
            raise OSError("Changed binding")
        return (
            _identity(self.pair.uart, self.tty),
            _identity(self.pair.gpio, self.chip),
            self.usb.stat().st_ino,
            device,
            self.tty.resolve(strict=True),
            self.chip.resolve(strict=True),
        )

    def present(self) -> bool:
        if sys.platform != "linux" or os.geteuid() == 0 or os.uname().machine != "aarch64":
            return False
        signature = self._signature()
        return self.signature is None or self.signature == signature

    def _verify(self) -> None:
        if self.authorize() is not True or not self.present():
            raise OSError("Not admitted")
        before = self._signature()
        release = dict(
            line.split("=", 1) for line in text(Path("/etc/os-release")).splitlines() if "=" in line
        )
        host = text(Path("/proc/device-tree/model"))
        system = [release.get(k, "").strip('"') for k in ("ID", "VERSION_ID")]
        if host != self.expected.host or system != self.expected.os:
            raise OSError("Host changed")
        current, _ = PiInventory(Path("/"), self.selectors).collect(
            host, system, False, inputs_only=True
        )
        if _pair(self.selectors, current) != self.pair or before != self._signature():
            raise OSError("Binding changed")
        self.signature = before

    def _open(self, serial: bool) -> int:
        self._verify()
        if self.signature is None or sys.platform != "linux":
            raise OSError("Not verified")
        node = self.pair.uart if serial else self.pair.gpio
        with pinned(node) as selected:
            metadata = self.tty if serial else self.chip
            if _identity(selected, metadata) != self.signature[0 if serial else 1]:
                raise OSError("Node changed")
            if self.authorize() is not True or not self.present():
                raise OSError("Not admitted")
            flags = os.O_RDWR | os.O_NOCTTY if serial else os.O_RDONLY
            return os.open(selected, flags | os.O_NONBLOCK | os.O_CLOEXEC)

    def terminal(self) -> Terminal:
        fd = self._open(True)
        try:
            return Terminal(fd)
        except BaseException:
            os.close(fd)
            raise

    def line(self) -> InputLine:
        fd = self._open(False)
        try:
            return InputLine(fd)
        finally:
            os.close(fd)


def bind_inputs(
    profile: HardwareProfile,
    selectors: BenchMap,
    inventory: Inventory,
    *,
    authorize: Callable[[], bool],
) -> tuple[LinuxClock, dict[str, Instrument]]:
    """Construct inert drivers. Only initialize() may open a tty or request the input."""
    validate_profile(profile)
    gpio, serial = selectors.gpio.instrument, selectors.serial.instrument
    controller, adapter = profile.instruments.get(gpio), profile.instruments.get(serial)
    if (
        not isinstance(controller, HostGpio)
        or controller.model != "Raspberry Pi 3 Model B"
        or not LinuxGpio.capabilities.issubset(controller.capabilities)
        or not isinstance(adapter, UsbUart)
        or adapter.model != "CP2102"
        or MODE not in adapter.modes
        or selectors.gpio.observe != ["BCM27"]
        or profile.connections.get(lab_output_pin(profile))
        != (GpioLink(instrument=gpio, role="observe", channel="BCM27"),)
        or profile.connections.get("USART1")
        != (UartLink(instrument=serial, role="uart", dut_tx="PA9", dut_rx="PA10"),)
    ):
        raise ValueError("Unsupported input profile")
    selectors = selectors.model_copy(deep=True)
    inventory = inventory.model_copy(deep=True)
    session = _Session(_pair(selectors, inventory), selectors, inventory, authorize)
    clock = LinuxClock()
    return clock, {
        serial: LinuxUart(
            serial, clock, authorize=authorize, connect=session.terminal, present=session.present
        ),
        gpio: LinuxGpio(
            gpio, clock, authorize=authorize, connect=session.line, present=session.present
        ),
    }
