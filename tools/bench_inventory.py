"""Passive BluePill Basic inventory. Never requests or drives GPIO lines."""

import argparse
import errno
import json
import re
import struct
import sys
from pathlib import Path
from typing import TypedDict


class Device(TypedDict):
    port: str
    product: str
    vid: str
    pid: str
    tty: list[str]
    drivers: list[str]


def read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace").strip("\0 \r\n")
    except OSError:
        return ""


def chip_info(device: Path) -> dict[str, str | int]:
    """Linux ARM/arm64 and x86: _IOR(0xB4, 0x01, struct gpiochip_info)."""
    if sys.platform != "linux":
        return {"error": "unsupported_os"}
    import fcntl

    try:
        if device.is_symlink() or not device.is_char_device():
            return {"error": "not_gpio_device"}
        with device.open("rb", buffering=0) as chip:
            raw = fcntl.ioctl(chip.fileno(), 0x8044B401, bytes(68))
    except OSError as exc:
        return {"error": errno.errorcode.get(exc.errno or 0, "io_error")}
    return decode_chip(raw)


def decode_chip(raw: bytes) -> dict[str, str | int]:
    name, label, lines = struct.unpack("=32s32sI", raw)
    return {
        "name": name.partition(b"\0")[0].decode("utf8", "replace"),
        "label": label.partition(b"\0")[0].decode("utf8", "replace"),
        "lines": lines,
    }


def inventory(root: Path, *, host_only: bool = False, gpio_info: bool = False) -> dict[str, object]:
    model = read(root / "proc/device-tree/model")
    os_info = dict(
        line.split("=", 1) for line in read(root / "etc/os-release").splitlines() if "=" in line
    )
    os_id = os_info.get("ID", "").strip('"')
    version = os_info.get("VERSION_ID", "").strip('"')
    problems: list[str] = []
    if not re.fullmatch(r"Raspberry Pi 3 Model B( Rev [0-9.]+)?", model):
        problems.append("host_model")
    if (os_id, version) != ("ubuntu", "24.04"):
        problems.append("host_os")

    gpio = sorted(
        p.name for p in (root / "dev").glob("gpiochip*") if re.fullmatch(r"gpiochip[0-9]+", p.name)
    )
    chips = {name: chip_info(root / "dev" / name) for name in gpio} if gpio_info else {}
    warnings: list[str] = []
    candidates = [
        name
        for name, info in chips.items()
        if info.get("name") == name
        and info.get("label") == "pinctrl-bcm2835"
        and info.get("lines") == 54
    ]
    if gpio_info and gpio:
        errors = {name: info["error"] for name, info in chips.items() if "error" in info}
        if len(candidates) > 1:
            problems.append("gpio_controller_ambiguous")
        elif not candidates:
            problems.append("gpio_controller_missing")
        # Only an inventory of this host can tolerate inaccessible extra devices.
        # Never select or authorize a chip for real I/O based on partial discovery.
        if errors:
            if (
                host_only
                and not problems
                and len(candidates) == 1
                and all(error == "EACCES" for error in errors.values())
            ):
                warnings.extend(f"{name}_access_denied" for name in errors)
            else:
                problems.append("gpio_info_unavailable")
    if not gpio:
        problems.append("gpio_missing")
    devices: dict[str, list[Device]] = {"probe": [], "serial": []}
    other: list[Device] = []
    bus = root / "sys/bus/usb/devices"
    nodes = sorted(p for p in bus.glob("*") if ":" not in p.name and not p.name.startswith("usb"))
    ttys: dict[Path, list[str]] = {p.resolve(): [] for p in nodes}
    for tty in sorted((root / "sys/class/tty").glob("tty*")):
        if not re.fullmatch(r"tty(?:USB|ACM)[0-9]+", tty.name):
            continue
        if not (root / "dev" / tty.name).exists():
            continue
        # A hub is also an ancestor. Only the nearest USB device owns this tty.
        for parent in tty.resolve().parents:
            if parent in ttys:
                ttys[parent].append(tty.name)
                break
    for usb in nodes:
        product = read(usb / "product")
        vid = read(usb / "idVendor").lower()
        pid = read(usb / "idProduct").lower()
        if (vid, pid) == ("1366", "0105") or re.search(r"\bJ-Link\b", product, re.I):
            role = "probe"
        elif re.search(r"\bCP210[2x]\w*\b", product, re.I):
            role = "serial"
        elif vid:
            role = ""
        else:
            continue
        ports = ttys[usb.resolve()]
        interfaces = bus.glob(usb.name + ":*")
        drivers = sorted(
            {p.resolve().name for interface in interfaces if (p := interface / "driver").exists()}
        )
        target = devices[role] if role else other
        target.append(
            {
                "port": usb.name,
                "product": product if role else "",
                "drivers": drivers,
                "vid": vid,
                "pid": pid,
                "tty": ports,
            }
        )
    for role, matches in devices.items():
        if host_only:
            continue
        if len(matches) != 1:
            problems.append(f"{role}_missing" if not matches else f"{role}_ambiguous")
        elif role == "serial" and len(matches[0]["tty"]) != 1:
            problems.append("tty_unresolved")
    return {
        "schema": "crat.bench.inventory/1",
        "scope": "host" if host_only else "bench",
        "host": model,
        "os": [os_id, version],
        "gpio": gpio,
        "usb_candidates": devices,
        "other_usb": other,
        "gpio_info": chips,
        "gpio_candidates": candidates,
        "warnings": warnings,
        "gpio_labels": {
            name: (chips[name].get("label") if name in chips else None)
            or read(root / "sys/bus/gpio/devices" / name / "label")
            for name in gpio
        },
        "problems": problems,
        "admission": "requires_engineer",
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host-only", action="store_true", help="Check host without adapters")
    parser.add_argument(
        "--gpio-info",
        action="store_true",
        help="Open GPIO chips read-only to query labels and line counts",
    )
    args = parser.parse_args()
    result = inventory(Path("/"), host_only=args.host_only, gpio_info=args.gpio_info)
    print(json.dumps(result, indent=2))
    return 1 if result["problems"] else 0


if __name__ == "__main__":
    sys.exit(main())
