"""Local, passive, time-limited diagnostics. No K2, firmware or session with a DUT."""

import json
import os
import re
import signal
import stat
import struct
import sys
from functools import lru_cache
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import Any

from crat_contracts.hardware import HardwareProfile
from crat_scenario import ParsedScenario, ScenarioError, parse_scenario
from crat_scenario.check_hardware import parse_document
from crat_scenario.hardware import HardwareError
from crat_scenario.source import MAX_BYTES

from .bench_map import BenchMap, inspect, map_issues
from .pi_inventory import PiInventory, pinned, text


class Expired(Exception):
    pass


def _timeout(*_: object) -> None:
    raise Expired


def _input(path: Path) -> str:
    with pinned(path) as selected:
        if not selected.is_file() or selected.stat().st_size > MAX_BYTES:
            raise ValueError("Expected local regular file")
        with selected.open("rb") as stream:
            data = stream.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise ValueError("Input too large")
    return data.decode("utf-8-sig")


def _unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate key")
    return result


def read_map(mapping: Path) -> BenchMap:
    return BenchMap.model_validate(json.loads(_input(mapping), object_pairs_hook=_unique))


def _elf(path: Path, *, executable: bool = False) -> str:
    try:
        if not stat.S_ISREG(path.stat().st_mode):
            return "not_regular"
        if executable and not os.access(path, os.X_OK):
            return "not_executable"
        with path.open("rb") as stream:
            header = stream.read(64)
    except FileNotFoundError:
        return "missing"
    except OSError:
        return "unavailable"
    if (
        len(header) != 64
        or header[:7] != b"\x7fELF\x02\x01\x01"
        or int.from_bytes(header[16:18], "little") not in ((2, 3) if executable else (3,))
        or int.from_bytes(header[18:20], "little") != 183
    ):
        return "incompatible_elf"
    return "arm64_elf"


def _dependencies(root: Path) -> dict[str, str]:
    standard = root / "usr/lib/aarch64-linux-gnu"
    paths = [root / path for path in ("opt/SEGGER/JLink", "usr/bin", "usr/local/bin")]
    exe = next((p / "JLinkExe" for p in paths if (p / "JLinkExe").exists()), paths[0] / "JLinkExe")
    libs = [exe.resolve().parent, standard, root / "usr/lib", root / "usr/local/lib"]
    link = next(
        (p / "libjlinkarm.so" for p in libs if (p / "libjlinkarm.so").exists()),
        libs[0] / "libjlinkarm.so",
    )
    try:
        serial = version("pyserial")
    except PackageNotFoundError:
        serial = "missing"
    return {
        "JLinkExe": _elf(exe, executable=True),
        "libjlinkarm": _elf(link),
        "libusb": _elf(standard / "libusb-1.0.so.0"),
        "libgpiod": _elf(standard / "libgpiod.so.2"),
        "pyserial": serial,
    }


# Parse only when document bytes change. Never cache a hardware report,
# permissions, identity, an authorization result or a file by pathname.
@lru_cache(maxsize=1)
def _lab(source: str) -> ParsedScenario:
    lab = parse_scenario(source)
    lab.check_execution()
    return lab


@lru_cache(maxsize=1)
def _profile(source: str) -> HardwareProfile:
    return parse_document(source, HardwareProfile)


def _check(
    report: dict[str, Any],
    scenario: Path,
    profile: Path,
    mapping: Path,
    verify_jlink: bool,
    root: Path,
    machine: str,
    uid: int,
    ports: tuple[str, str] | None = None,
) -> None:
    if uid == 0:
        report["problems"] = ["privileged_user"]
        return
    stage = "profile"
    try:
        hardware = _profile(_input(profile))
        stage = "scenario"
        lab = _lab(_input(scenario))
        stage = "map"
        selectors = read_map(mapping)
        if ports:
            updated = selectors.model_dump(by_alias=True)
            updated["probe"]["port"], updated["serial"]["port"] = ports
            selectors = BenchMap.model_validate(updated)
        issues = map_issues(hardware, lab.check_profile(hardware), selectors)
    except (ScenarioError, HardwareError) as exc:
        report["problems"] = [exc.code]
        return
    except (OSError, ValueError, RecursionError):
        report["problems"] = [f"invalid_{stage}"]
        return
    if issues:
        report["problems"] = issues
        return
    model = text(root / "proc/device-tree/model")
    release = dict(
        line.split("=", 1) for line in text(root / "etc/os-release").splitlines() if "=" in line
    )
    system = [release.get(k, "").strip('"') for k in ("ID", "VERSION_ID")]
    account = any(
        parts[0] == "crat-runner" and len(parts) >= 3 and parts[2] == str(uid)
        for line in (root / "etc/passwd").read_text(encoding="utf-8").splitlines()
        if (parts := line.split(":"))
    )
    bits = 8 * struct.calcsize("P")
    report["host"] = {
        "model": model,
        "os": system,
        "machine": machine,
        "bits": bits,
        "python": ".".join(str(n) for n in sys.version_info[:3]),
        "service_account": account,
    }
    problems: list[str] = report["problems"]
    if not re.fullmatch(r"Raspberry Pi 3 Model B( Rev [0-9.]+)?", model):
        problems.append("host_model")
    if system != ["ubuntu", "24.04"]:
        problems.append("host_os")
    if machine != "aarch64" or bits != 64:
        problems.append("host_architecture")
    if sys.version_info[:2] != (3, 12):
        problems.append("python_version")
    if problems:
        return
    if not account:
        problems.append("service_account_unverified")
    dependencies = _dependencies(root)
    report["dependencies"] = dependencies
    for name in ("JLinkExe", "libjlinkarm", "libusb"):
        if dependencies[name] != "arm64_elf":
            problems.append(f"{name}_{dependencies[name]}")
    snapshot, verification = PiInventory(root, selectors).collect(model, system, verify_jlink)
    result = inspect(hardware, lab, selectors, snapshot)
    report.update(result)
    report["inventory"] = snapshot.model_dump(mode="json", by_alias=True)
    report["jlink_verification"] = verification
    problems.extend(snapshot.problems)
    problems.extend(report["problems"])
    for role, instrument in report["instruments"].items():
        problems.extend(f"{role}_{issue}" for issue in instrument["issues"])
    report["problems"] = sorted(set(problems))
    report["ok"] = bool(result["snapshot_matches"] and not problems)


def _initial(verify_jlink: bool) -> dict[str, Any]:
    return {
        "schema": "crat.runner.pi-diagnostics/1",
        "ok": False,
        "admission": "requires_engineer",
        "dut_verified": False,
        "host": {},
        "dependencies": {},
        "inventory": {},
        "instruments": {},
        "warnings": [],
        "problems": [],
        "jlink_verification": "skipped" if verify_jlink else "not_requested",
    }


def diagnose(
    scenario: Path,
    profile: Path,
    mapping: Path,
    *,
    verify_jlink: bool,
    timeout: int,
    ports: tuple[str, str] | None = None,
) -> dict[str, Any]:
    report = _initial(verify_jlink)
    if sys.platform != "linux":
        report["problems"] = ["unsupported_os"]
        return report
    if not 1 <= timeout <= 60:
        report["problems"] = ["invalid_timeout"]
        return report
    previous = signal.signal(signal.SIGALRM, _timeout)
    try:
        signal.alarm(timeout)
        _check(
            report,
            scenario,
            profile,
            mapping,
            verify_jlink,
            Path("/"),
            os.uname().machine,
            os.geteuid(),
            ports,
        )
    except Expired:
        report.update(ok=False, problems=["diagnostic_timeout"])
    except (OSError, ValueError, RuntimeError):
        report.update(ok=False, problems=["inventory_unavailable"])
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous or signal.SIG_DFL)
    return report
