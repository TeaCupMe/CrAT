"""Passive BluePill Basic inventory. No device nodes are opened."""

import json
import re
import sys
from pathlib import Path
from typing import TypedDict


class Device(TypedDict):
    port: str
    product: str
    vid: str
    pid: str
    tty: list[str]


def read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace").strip("\0 \r\n")
    except OSError:
        return ""


def inventory(root: Path) -> dict[str, object]:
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

    gpio = sorted(p.name for p in (root / "dev").glob("gpiochip[0-9]*"))
    if not gpio:
        problems.append("gpio_missing")
    devices: dict[str, list[Device]] = {"probe": [], "serial": []}
    for usb in sorted((root / "sys/bus/usb/devices").glob("*")):
        product = read(usb / "product")
        if re.search(r"\bJ-Link\b", product, re.I):
            role = "probe"
        elif re.search(r"\bCP210[2x]\w*\b", product, re.I):
            role = "serial"
        else:
            continue
        ports = sorted(
            node.name
            for node in (root / "sys/class/tty").glob("ttyUSB*")
            if usb.resolve() in node.resolve().parents and (root / "dev" / node.name).exists()
        )
        devices[role].append(
            {
                "port": usb.name,
                "product": product,
                "vid": read(usb / "idVendor"),
                "pid": read(usb / "idProduct"),
                "tty": ports,
            }
        )
    for role, matches in devices.items():
        if len(matches) != 1:
            problems.append(f"{role}_missing" if not matches else f"{role}_ambiguous")
        elif role == "serial" and len(matches[0]["tty"]) != 1:
            problems.append("tty_unresolved")
    return {
        "schema": "crat.bench.inventory/1",
        "host": model,
        "os": [os_id, version],
        "gpio": gpio,
        "usb_candidates": devices,
        "problems": problems,
        "admission": "requires_engineer",
    }


def main() -> int:
    result = inventory(Path("/"))
    print(json.dumps(result, indent=2))
    return 1 if result["problems"] else 0


if __name__ == "__main__":
    sys.exit(main())
