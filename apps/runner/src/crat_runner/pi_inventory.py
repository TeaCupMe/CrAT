"""Read-only Linux adapters for the Pi 3 bench. No transport or line requests."""

import os
import re
import stat
import struct
import sys
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from .bench_map import Adapter, BenchMap, Inventory


@contextmanager
def pinned(path: Path) -> Generator[Path]:
    """Hold the selected inode while checking its type, before opening it for I/O."""
    if sys.platform != "linux":
        yield path
        return
    fd = os.open(path, os.O_PATH | os.O_CLOEXEC | os.O_NOFOLLOW)
    try:
        if stat.S_ISLNK(os.fstat(fd).st_mode):
            raise ValueError("Unexpected symlink")
        yield Path(f"/proc/self/fd/{fd}")
    finally:
        os.close(fd)


def _read(source: Path, size: int = 4096) -> bytes:
    try:
        with source.open("rb", buffering=0) as stream:
            return stream.read(size)
    except OSError:
        return b""


def text(source: Path) -> str:
    return _read(source).decode("utf-8", "replace").strip("\0 \r\n")


def _device(node: Path, dev: str, access: int) -> str:
    """Require an actual Linux character device matching sysfs, never a symlink."""
    try:
        info = node.lstat()
        if not stat.S_ISCHR(info.st_mode):
            return "invalid_node"
        if sys.platform == "linux":
            if dev != f"{os.major(info.st_rdev)}:{os.minor(info.st_rdev)}":
                return "node_mismatch"
            return "ok" if os.access(node, access, effective_ids=True) else "access_denied"
        return "unsupported_os"
    except OSError:
        return "node_unavailable"


def _chip_info(node: Path, dev: str) -> dict[str, str | int]:
    if sys.platform != "linux":
        return {"error": "unsupported_os"}
    import fcntl

    # Only after checking the DT identity, sysfs device number and permissions.
    with pinned(node) as selected:
        info = selected.stat()
        if (
            not stat.S_ISCHR(info.st_mode)
            or dev != f"{os.major(info.st_rdev)}:{os.minor(info.st_rdev)}"
        ):
            return {"error": "node_mismatch"}
        # Linux arm64 GPIO_GET_CHIPINFO_IOCTL, no GPIO_GET_LINE*.
        with selected.open("rb", buffering=0) as gpio:
            data = fcntl.ioctl(gpio.fileno(), 0x8044B401, bytes(68))
        name, label, lines = struct.unpack("=32s32sI", data)
        return {
            "name": name.partition(b"\0")[0].decode("ascii", "replace"),
            "label": label.partition(b"\0")[0].decode("ascii", "replace"),
            "lines": lines,
        }


@dataclass
class PiInventory:
    root: Path
    selectors: BenchMap

    def gpio(self) -> tuple[dict[str, dict[str, str | int]], list[str]]:
        bus = self.root / "sys/bus/gpio/devices"
        matches: list[Path] = []
        for chip in bus.glob("gpiochip*"):
            if not re.fullmatch(r"gpiochip[0-9]+", chip.name):
                continue
            # Match the Pi SoC first. Never try unrelated GPIO expanders by index.
            compatible = _read(chip / "of_node/compatible")
            if not compatible:
                compatible = _read(chip.resolve().parent / "of_node/compatible")
            if b"brcm,bcm2835-gpio" in compatible.split(b"\0"):
                matches.append(chip)
        if len(matches) != 1:
            return {}, ["gpio_ambiguous" if matches else "gpio_controller_unresolved"]
        chip = matches[0]
        node = self.root / "dev" / chip.name
        dev = text(chip / "dev")
        status = _device(node, dev, os.R_OK)
        if status != "ok":
            return {chip.name: {"error": status}}, [f"gpio_{status}"]
        try:
            info: dict[str, str | int] = _chip_info(node, dev)
        except OSError:
            return {chip.name: {"error": "io_error"}}, ["gpio_metadata_unavailable"]
        if "error" in info or info.get("name") != chip.name or text(chip / "dev") != dev:
            return {chip.name: {"error": "unavailable"}}, ["gpio_metadata_unavailable"]
        return {chip.name: info}, []

    def _tty(self, port: Path) -> tuple[list[str], list[str]]:
        owner = port.resolve()
        names: list[str] = []
        drivers: set[str] = set()
        for tty in (self.root / "sys/class/tty").glob("ttyUSB*"):
            if not re.fullmatch(r"ttyUSB[0-9]+", tty.name):
                continue
            resolved = tty.resolve()
            if owner not in resolved.parents:
                continue
            interface = owner / resolved.relative_to(owner).parts[0]
            if not interface.name.startswith(port.name + ":"):
                continue
            # A matching ancestor hub must never own a child's tty.
            if any(
                (parent / "idVendor").exists() and parent != owner
                for parent in resolved.parents
                if owner in parent.parents
            ):
                continue
            names.append(tty.name)
            driver = tty / "device/driver"
            if not driver.exists():
                driver = interface / "driver"
            if driver.exists():
                drivers.add(driver.resolve().name)
        return sorted(names), sorted(drivers)

    def _endpoint(self, role: Adapter, usb: Path, ttys: list[str]) -> tuple[Path, Path] | None:
        if role == "serial":
            if len(ttys) != 1:
                return None
            return self.root / "dev" / ttys[0], self.root / "sys/class/tty" / ttys[0]
        bus, number = text(usb / "busnum"), text(usb / "devnum")
        if bus != usb.name.partition("-")[0] or not re.fullmatch(r"[1-9][0-9]{0,2}", number):
            return None
        return self.root / "dev/bus/usb" / bus.zfill(3) / number.zfill(3), usb

    def collect(
        self, model: str, system: list[str], verify_jlink: bool, *, inputs_only: bool = False
    ) -> tuple[Inventory, str]:
        """Enumerate kernel metadata, inspect only unique, mapped endpoints."""
        chips, problems = self.gpio()
        candidates: dict[Adapter, list[dict[str, object]]] = {"probe": [], "serial": []}
        access: dict[Adapter, dict[str, str]] = {}
        verification = "skipped" if verify_jlink else "not_requested"
        bus = self.root / "sys/bus/usb/devices"
        devices = {
            item: (text(item / "idVendor").lower(), text(item / "idProduct").lower())
            for item in bus.iterdir()
            if re.fullmatch(r"[0-9]+-[0-9]+(?:\.[0-9]+)*", item.name)
        }
        roles: tuple[Adapter, ...] = ("serial",) if inputs_only else ("probe", "serial")
        for role in roles:
            selector = self.selectors.probe if role == "probe" else self.selectors.serial
            identity = (selector.vid, selector.pid)
            expected_ids = devices.get(bus / selector.port)
            if expected_ids is not None and not all(
                re.fullmatch(r"[a-f0-9]{4}", value) for value in expected_ids
            ):
                problems.append(f"{role}_identity_unavailable")
            matches = [item for item, ids in devices.items() if ids == identity]
            for usb in matches:
                entry: dict[str, object] = {
                    "port": usb.name,
                    "vid": selector.vid,
                    "pid": selector.pid,
                    "product": "",
                    "tty": [],
                    "drivers": [],
                }
                candidates[role].append(entry)
                if len(matches) != 1 or usb.name != selector.port:
                    continue
                ttys, drivers = self._tty(usb) if role == "serial" else ([], [])
                entry.update(tty=ttys, drivers=drivers)
                if role == "serial" and "cp210x" not in drivers:
                    continue
                link = self._endpoint(role, usb, ttys)
                if link is None:
                    problems.append(f"{role}_address_unavailable")
                    continue
                node, sysfs = link
                dev = text(sysfs / "dev")
                status = _device(node, dev, os.R_OK | os.W_OK)
                if status == "ok" and role == "probe" and verify_jlink:
                    descriptor = _read(usb / "descriptors", 18)
                    valid = (
                        len(descriptor) == 18
                        and descriptor[:2] == b"\x12\x01"
                        and struct.unpack_from("<HH", descriptor, 8)
                        == (int(selector.vid, 16), int(selector.pid, 16))
                    )
                    verification = "matched" if valid else "descriptor_mismatch"
                    if not valid:
                        status = "descriptor_mismatch"
                if (
                    text(sysfs / "dev") != dev
                    or (text(usb / "idVendor").lower(), text(usb / "idProduct").lower()) != identity
                    or self._endpoint(role, usb, ttys) != link
                    or role == "serial"
                    and self._tty(usb) != (ttys, drivers)
                ):
                    status = "changed"
                    if role == "probe" and verify_jlink:
                        verification = "changed"
                if status != "ok":
                    problems.append(f"{role}_{status}")
                access[role] = {
                    "path": "/" + node.relative_to(self.root).as_posix(),
                    "status": "rw" if status == "ok" else status,
                }
        return Inventory.model_validate(
            {
                "schema": "crat.bench.inventory/1",
                "scope": "bench",
                "admission": "requires_engineer",
                "host": model,
                "os": system,
                "gpio": list(chips),
                "gpio_info": chips,
                "usb_candidates": candidates,
                "usb_access": access,
                "problems": problems,
            }
        ), verification
