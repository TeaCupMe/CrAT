"""Passive Pi diagnostics on a synthetic /sys; no hardware, even on a Pi host."""

import json
import os
import stat
import struct
import sys
from contextlib import nullcontext
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, Mock

import pytest

from crat_runner import pi_diagnostics as pi
from crat_runner import pi_inventory as linux
from crat_runner.cli import main

EXAMPLES = Path(__file__).resolve().parents[3] / "examples"
SCENARIO = EXAMPLES / "scenarios/uart_gpio_control_f411.yaml"
PROFILE = EXAMPLES / "profiles/blackpill_basic.yaml"
MAP = EXAMPLES / "bench/pi3-map.json"
GPIO = "sys/bus/gpio/devices"
USB = "sys/bus/usb/devices"
PROBE = USB + "/2-2.1"
SERIAL = USB + "/2-2.2"


@dataclass
class Rig:
    root: Path
    uid: int = 1155
    machine: str = "aarch64"
    tty_driver: str = "cp210x"
    checked: list[str] = field(default_factory=list[str])
    gpio: list[str] = field(default_factory=list[str])
    denied: set[str] = field(default_factory=set[str])
    timers: list[int] = field(default_factory=list[int])
    monitored: list[str] = field(default_factory=list[str])

    def put(self, name: str, content: str | bytes) -> Path:
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content.encode() if isinstance(content, str) else content)
        return path

    def device(self, node: Path, dev: str, access: int) -> str:
        name = node.relative_to(self.root).as_posix()
        self.checked.append(name)
        assert dev in {"188:4", "189:133", "254:0"}
        assert access == (os.R_OK if name.endswith("gpiochip0") else os.R_OK | os.W_OK)
        return "access_denied" if name in self.denied else "ok"

    def chip(self, node: Path, dev: str) -> dict[str, str | int]:
        assert node == self.root / "dev/gpiochip0" and dev == "254:0"
        self.gpio.append(node.name)
        return {"name": node.name, "label": "pinctrl-bcm2835", "lines": 54}

    def check(
        self,
        *,
        verify: bool = True,
        mapping: Path = MAP,
        profile: Path = PROFILE,
        timeout: int = 10,
    ) -> dict[str, Any]:
        report = pi.diagnose(SCENARIO, profile, mapping, verify_jlink=verify, timeout=timeout)
        assert report["admission"] == "requires_engineer" and not report["dut_verified"]
        assert "SECRET" not in json.dumps(report)
        return report


@pytest.fixture
def rig(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Rig:
    rig = Rig(tmp_path)
    rig.put("etc/os-release", 'ID=ubuntu\nVERSION_ID="24.04"\n')
    rig.put("etc/passwd", "crat-runner:x:1155:1155:SECRET:/nonexistent:/usr/sbin/nologin\n")
    rig.put("proc/device-tree/model", b"Raspberry Pi 3 Model B Rev 1.2\0")
    elf = b"\x7fELF\x02\x01\x01" + bytes(9) + b"\x03\0\xb7\0" + bytes(44)
    rig.put("opt/SEGGER/JLink/JLinkExe", elf).chmod(0o755)
    rig.put("opt/SEGGER/JLink/libjlinkarm.so", elf)
    rig.put("usr/lib/aarch64-linux-gnu/libusb-1.0.so.0", elf)
    rig.put(GPIO + "/gpiochip0/of_node/compatible", b"brcm,bcm2835-gpio\0")
    rig.put(GPIO + "/gpiochip0/dev", "254:0")
    rig.put(GPIO + "/gpiochip1/of_node/compatible", "unrelated")
    rig.put(GPIO + "/gpiochip2/dev", "254:2")
    for parent, vid, pid in (
        (PROBE, "1366", "0105"),
        (SERIAL, "10c4", "ea60"),
        (USB + "/2-2", "0424", "9514"),
    ):
        rig.put(parent + "/idVendor", vid)
        rig.put(parent + "/idProduct", pid)
        rig.put(parent + "/serial", "SECRET")
    rig.put(PROBE + "/dev", "189:133")
    rig.put(PROBE + "/busnum", "2")
    rig.put(PROBE + "/devnum", "6")
    rig.put(PROBE + "/descriptors", b"\x12\x01" + bytes(6) + b"\x66\x13\x05\x01" + bytes(6))
    rig.put("sys/class/tty/ttyACM0/dev", "166:0")
    rig.put("sys/class/tty/ttyUSB4/dev", "188:4")
    rig.put("sys/class/tty/ttyUSB4/device/driver", "driver link")
    rig.put("sys/class/tty/ttyUSB1/dev", "188:1")
    resolve = Path.resolve
    owner = resolve(tmp_path / SERIAL)
    tty = tmp_path / "sys/class/tty/ttyUSB4"

    def canonical(path: Path, strict: bool = False) -> Path:
        if path == tty:
            return owner / "2-2.2:1.0/ttyUSB4/tty/ttyUSB4"
        if path == tty / "device/driver":
            return tmp_path / rig.tty_driver
        return resolve(path, strict=strict)

    monkeypatch.setattr(Path, "resolve", canonical)
    monkeypatch.setattr(pi, "Path", Mock(return_value=tmp_path))
    monkeypatch.setattr(pi, "sys", SimpleNamespace(platform="linux", version_info=sys.version_info))
    monkeypatch.setattr(
        pi,
        "signal",
        SimpleNamespace(
            signal=Mock(),
            alarm=rig.timers.append,
            SIGALRM=14,
            SIG_DFL=0,
        ),
    )
    monkeypatch.setattr(
        pi,
        "os",
        SimpleNamespace(
            uname=lambda: SimpleNamespace(machine=rig.machine),
            geteuid=lambda: rig.uid,
            access=os.access,
            X_OK=os.X_OK,
        ),
    )
    monkeypatch.setattr(linux, "_device", rig.device)
    monkeypatch.setattr(linux, "_chip_info", rig.chip)
    original: Any = Path.open

    def guard(path: Path, *args: Any, **kwargs: Any) -> Any:
        if path.is_relative_to(tmp_path):
            relative = path.relative_to(tmp_path).as_posix()
            rig.monitored.append(relative)
            assert not relative.startswith("dev/") and path.name not in ("serial", "product")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", guard)
    return rig


def test_passive_cli(rig: Rig, capsys: pytest.CaptureFixture[str]) -> None:
    assert (
        main(
            [
                "diagnose-pi",
                str(SCENARIO),
                "--map",
                str(MAP),
                "--profile",
                str(PROFILE),
                "--timeout",
                "7",
                "--verify-jlink",
            ]
        )
        == 0
    )
    report = json.loads(capsys.readouterr().out)
    assert report["schema"] == "crat.runner.pi-diagnostics/1" and report["ok"]
    assert report["admission"] == "requires_engineer" and not report["dut_verified"]
    assert report["jlink_verification"] == "matched" and not report["problems"]
    assert report["instruments"]["gpio"]["channels"] == ["BCM27"]
    assert report["dependencies"]["JLinkExe"] == "arm64_elf"
    assert report["inventory"]["usb_access"]["probe"]["path"] == "/dev/bus/usb/002/006"
    assert report["inventory"]["usb_access"]["serial"]["path"] == "/dev/ttyUSB4"
    assert report["inventory"]["gpio"] == ["gpiochip0"]
    assert rig.checked == ["dev/gpiochip0", "dev/bus/usb/002/006", "dev/ttyUSB4"]
    assert rig.gpio == ["gpiochip0"] and rig.timers == [7, 0]
    assert "SECRET" not in json.dumps(report)


def test_installed_blackpill_ports(
    rig: Rig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(sys, "prefix", str(tmp_path / "venv"))
    for path in (SCENARIO, PROFILE, MAP):
        (tmp_path / path.name).write_bytes(path.read_bytes())
    original = json.loads(MAP.read_bytes())
    updated = json.loads(MAP.read_bytes())
    updated["probe"]["port"] = "1-1.5"
    updated["serial"]["port"] = "1-1.4"
    encoded = json.dumps(updated)
    (tmp_path / MAP.name).write_text(encoded, encoding="utf-8")
    assert (
        main(
            [
                "diagnose-pi",
                "--verify-jlink",
                "--blackpill-usb",
                original["probe"]["port"],
                original["serial"]["port"],
            ]
        )
        == 0
    )
    report = json.loads(capsys.readouterr().out)
    assert report["ok"] and report["jlink_verification"] == "matched"
    assert (tmp_path / MAP.name).read_text("utf8") == encoded
    before = rig.checked.copy()
    for port in ("../bad", "1-1.4"):
        assert main(["diagnose-pi", "--blackpill-usb", port, "1-1.4"]) == 1
        assert json.loads(capsys.readouterr().out)["problems"] == ["invalid_map"]
        assert rig.checked == before


def test_descriptor_read_requires_opt_in(rig: Rig) -> None:
    rig.put(PROBE + "/descriptors", b"broken")
    rig.monitored.clear()
    report = rig.check(verify=False)
    assert report["ok"] and report["jlink_verification"] == "not_requested"
    assert PROBE + "/descriptors" not in rig.monitored
    checked = rig.check()
    assert "probe_descriptor_mismatch" in checked["problems"] and not checked["ok"]


@pytest.mark.parametrize(
    ("name", "code"),
    [
        ("dev/gpiochip0", "gpio_access_denied"),
        ("dev/bus/usb/002/006", "probe_access_denied"),
        ("dev/ttyUSB4", "serial_access_denied"),
    ],
)
def test_insufficient_service_permissions(rig: Rig, name: str, code: str) -> None:
    rig.denied.add(name)
    report = rig.check()
    assert not report["ok"] and code in report["problems"]
    if name.endswith("gpiochip0"):
        assert not rig.gpio
    if "usb/" in name:
        assert PROBE + "/descriptors" not in rig.monitored


@pytest.mark.parametrize(
    ("change", "code"),
    [
        ("2-2.3", "probe_ambiguous"),
        ("tty", "serial_driver_missing"),
        ("gpio", "gpio_ambiguous"),
        ("bus", "probe_address_unavailable"),
        ("gone", "serial_missing"),
    ],
)
def test_no_inspection_of_unrelated_or_ambiguous_nodes(rig: Rig, change: str, code: str) -> None:
    if change == "tty":
        rig.tty_driver = "cdc_acm"
    elif change == "gpio":
        rig.put(GPIO + "/gpiochip2/of_node/compatible", "brcm,bcm2835-gpio")
    elif change == "bus":
        rig.put(PROBE + "/busnum", "1")
    elif change == "gone":
        rig.put(SERIAL + "/idVendor", "ffff")
    else:
        rig.put(USB + "/" + change + "/idVendor", "1366")
        rig.put(USB + "/" + change + "/idProduct", "0105")
    report = rig.check()
    assert not report["ok"] and code in report["problems"]
    if code.startswith("serial"):
        assert "dev/ttyUSB4" not in rig.checked
    elif code.startswith("probe"):
        assert "dev/bus/usb/002/006" not in rig.checked
    else:
        assert not rig.gpio


def test_unplug_during_usb_check(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    def hotplug(node: Path, dev: str, access: int) -> str:
        if node.name == "006":
            rig.put(PROBE + "/devnum", "7")
        return rig.device(node, dev, access)

    monkeypatch.setattr(linux, "_device", hotplug)
    report = rig.check()
    assert "probe_changed" in report["problems"] and report["jlink_verification"] == "changed"


def test_check_host_and_service_user(rig: Rig) -> None:
    rig.uid = 0
    assert rig.check()["problems"] == ["privileged_user"]
    rig.uid = 500
    rig.machine = "armv7l"
    assert rig.check()["problems"] == ["host_architecture"]
    rig.machine = "aarch64"
    rig.put("etc/os-release", "ID=debian")
    assert rig.check()["problems"] == ["host_os"]
    assert not rig.checked
    rig.put("etc/os-release", "ID=ubuntu\nVERSION_ID=24.04")
    report = rig.check()
    assert not report["ok"] and report["problems"] == ["service_account_unverified"]


def test_bad_dependencies_do_not_hide_device_results(rig: Rig) -> None:
    rig.put("opt/SEGGER/JLink/JLinkExe", b"SECRET")
    report = rig.check()
    assert report["snapshot_matches"] and not report["ok"]
    assert "JLinkExe_incompatible_elf" in report["problems"]


def test_reject_bad_profile_map_or_pin_before_devices(rig: Rig) -> None:
    assert not rig.check(profile=EXAMPLES / "profiles/bluepill_basic.yaml")["ok"]
    broken = rig.put("invalid.json", '{"name":"SECRET","name":"duplicate"}')
    assert rig.check(mapping=broken)["problems"] == ["invalid_map"]
    wrong = rig.put("pins.json", MAP.read_text().replace("BCM27", "BCM12"))
    assert rig.check(mapping=wrong)["problems"] == ["channel_not_observable"]
    assert not rig.checked


def test_timeout_closes_alarm_and_returns_single_reason(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert rig.check(timeout=0)["problems"] == ["invalid_timeout"]
    monkeypatch.setattr(linux, "_chip_info", Mock(side_effect=pi.Expired))
    report = rig.check()
    assert report["problems"] == ["diagnostic_timeout"] and not report["ok"]
    assert rig.timers == [10, 0] and rig.checked == ["dev/gpiochip0"]


def test_gpio_ioctl_is_chip_info_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    selectors = linux.BenchMap.model_validate_json(MAP.read_bytes())
    chip = tmp_path / GPIO / "gpiochip0"
    (chip / "of_node").mkdir(parents=True)
    (chip / "of_node/compatible").write_bytes(b"brcm,bcm2835-gpio")
    (chip / "dev").write_bytes(b"254:0")
    node = MagicMock()
    node.stat.return_value = SimpleNamespace(st_mode=stat.S_IFCHR, st_rdev=42)
    stream = node.open.return_value.__enter__.return_value
    stream.fileno.return_value = 128
    ioctl = Mock(return_value=struct.pack("=32s32sI", b"gpiochip0", b"pinctrl-bcm2835", 54))
    monkeypatch.setattr(linux, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setitem(sys.modules, "fcntl", SimpleNamespace(ioctl=ioctl))
    monkeypatch.setattr(linux, "_device", Mock(return_value="ok"))
    monkeypatch.setattr(linux, "pinned", Mock(return_value=nullcontext(node)))
    major = Mock(return_value=254)
    monkeypatch.setattr(
        linux, "os", SimpleNamespace(R_OK=os.R_OK, major=major, minor=Mock(return_value=0))
    )
    adapter = linux.PiInventory(tmp_path, selectors)
    info, failures = adapter.gpio()
    assert not failures and info["gpiochip0"]["lines"] == 54
    node.open.assert_called_once_with("rb", buffering=0)
    ioctl.assert_called_once_with(128, 0x8044B401, bytes(68))
    major.return_value = 188
    assert adapter.gpio()[1] == ["gpio_metadata_unavailable"]
    assert node.open.call_count == ioctl.call_count == 1


def test_wrong_host_cli_has_no_io(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(pi, "sys", SimpleNamespace(platform="other"))
    assert main(["diagnose-pi", "unused", "--map", "unused", "--profile", "unused"]) == 1
    report = json.loads(capsys.readouterr().out)
    assert report["problems"] == ["unsupported_os"] and report["inventory"] == {}


def test_monitor_rescans_hardware_without_opening_serial_or_usb(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    from uuid import uuid4

    from crat_contracts import api
    from crat_runner import monitor
    from crat_runner.bench_map import BenchMap

    monkeypatch.setattr(monitor, "sys", pi.sys)
    monkeypatch.setattr(monitor, "os", pi.os)
    monkeypatch.setattr(monitor, "signal", pi.signal)

    def fixture_root(name: str) -> Path:
        return rig.root / name.lstrip("/")

    monkeypatch.setattr(monitor, "Path", fixture_root)
    selectors = BenchMap.model_validate_json(MAP.read_bytes())
    job = api.Assignment.model_validate(
        json.loads((EXAMPLES / "contracts/runner.json").read_bytes())["assignment"]
    )
    auth = api.RunnerCredentials(
        schema_version="1.0",
        runner_id=uuid4(),
        bench_id=job.run.bench_id,
        token="SECRET",
        protocol_version="1.1",
        timing=api.RunnerTiming(),
        profile=job.profile,
    )

    def observed() -> list[str]:
        snapshot = monitor.scan(selectors)
        health = monitor.presence(auth, selectors, snapshot)
        assert "SECRET" not in health.model_dump_json()
        return [entry.presence for entry in health.instruments]

    assert observed() == ["DETECTED", "DETECTED", "DETECTED"]
    rig.denied.update(("dev/ttyUSB4", "dev/bus/usb/002/006"))
    assert observed() == ["INACCESSIBLE", "INACCESSIBLE", "DETECTED"]
    rig.put(PROBE + "/idVendor", "ffff")
    rig.put(SERIAL + "/idVendor", "ffff")
    assert observed() == ["MISSING", "MISSING", "DETECTED"]
    rig.put(PROBE + "/idVendor", "")
    assert observed() == ["UNKNOWN", "MISSING", "DETECTED"]
    assert PROBE + "/descriptors" not in rig.monitored
