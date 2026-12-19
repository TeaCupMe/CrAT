"""Local, engineer-controlled PA1 authorization for the bounded H2 reader only."""

import json
import os
import re
import stat
import sys
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import lru_cache
from hashlib import file_digest, sha256
from pathlib import Path
from time import monotonic
from typing import Literal, cast
from uuid import UUID

from pydantic import Field, field_validator

from crat_contracts.common import Contract, PositiveCount, Sha256
from crat_contracts.hardware import (
    GpioLink,
    HardwareProfile,
    HostGpio,
    ResetLink,
    SwdLink,
    UartLink,
    UsbUart,
)
from crat_scenario.check_hardware import parse_document
from crat_scenario.source import MAX_BYTES

from .bench_map import BenchMap, Inventory
from .jlink_capture import Commander
from .linux_devices import MODE
from .pi_diagnostics import diagnose
from .pi_inventory import pinned, text

_DECISION = Path("/etc/crat-runner/pa1-h1.json")
_MACHINE = Path("/etc/machine-id")
_USB = Path("/sys/bus/usb/devices")
_COMMANDER = Path("/opt/SEGGER/JLink/JLinkExe")


class _Denied(ValueError):
    pass


class HostBinding(Contract):
    host_sha256: Sha256
    jlink_sha256: Sha256
    cp2102_sha256: Sha256


class _Protocol(HostBinding):
    format_id: Literal["crat.blackpill.pa1.h1/1"] = Field(alias="schema")
    decision: Literal["ALLOW_H2_READ_ONLY"]
    kit_id: str
    engineer: str
    valid_from: str
    valid_until: str
    marking: Literal["STM32F411CEU6"]
    pcb_revision: str
    schematic: str
    power_source: str
    clock_source: str
    bootloader: Literal["absent", "present"]
    pa1_series_ohm: PositiveCount
    wiring_verified: bool
    swd_nrst_verified: bool
    bcm16_disconnected: bool
    levels_compatible: bool
    common_ground: bool
    protection_verified: bool
    no_backfeed: bool
    boot_conflict_free: bool
    exclusive_use: bool
    readable_without_unlock: bool
    automatic_unlock_disabled: bool
    commander_sha256: Sha256
    libjlinkarm_sha256: Sha256
    profile_sha256: Sha256
    scenario_sha256: Sha256
    map_sha256: Sha256

    @field_validator("engineer", "pcb_revision", "schematic", "power_source", "clock_source")
    @classmethod
    def recorded(cls, value: str) -> str:
        if (
            not value.isprintable()
            or value.strip() != value
            or len(value) > 160
            or not any(c.isalnum() for c in value)
            or value.casefold()
            in {
                "tbd",
                "todo",
                "unknown",
                "none",
                "null",
                "n/a",
                "нет",
                "неизвестно",
                "неизвестна",
                "не указана",
            }
        ):
            raise ValueError("Missing H1 evidence")
        return value

    def check(self, kit_id: UUID) -> None:
        if not kit_id.int or self.kit_id != str(kit_id):
            raise _Denied("kit_mismatch")
        if not all(
            (
                self.wiring_verified,
                self.swd_nrst_verified,
                self.bcm16_disconnected,
                self.levels_compatible,
                self.common_ground,
                self.protection_verified,
                self.no_backfeed,
                self.boot_conflict_free,
                self.exclusive_use,
                self.readable_without_unlock,
                self.automatic_unlock_disabled,
            )
        ):
            raise _Denied("unconfirmed_safety_checks")


def unique_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    data = dict(pairs)
    if len(data) != len(pairs):
        raise _Denied("duplicate_key")
    return data


def utc_time(value: str) -> datetime:
    if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z", value):
        raise _Denied("invalid_period")
    return datetime.fromisoformat(value)


def _now() -> datetime:
    return datetime.now(UTC)


def service_group() -> int:
    if sys.platform != "linux" or not os.geteuid():
        raise _Denied("unsupported_account")
    import grp
    import pwd

    user = pwd.getpwnam("crat-runner")
    group = grp.getgrnam("crat-runner")
    if user.pw_uid != os.geteuid() or os.getegid() != user.pw_gid or user.pw_gid != group.gr_gid:
        raise _Denied("unsupported_account")
    return group.gr_gid


def check_ownership(
    info: os.stat_result, *, folder: bool = False, private_group: int | None = None
) -> None:
    regular = stat.S_ISDIR if folder else stat.S_ISREG
    if info.st_uid != 0 or not regular(info.st_mode) or info.st_mode & 0o022:
        raise _Denied("untrusted_file")
    if private_group is not None and (
        stat.S_IMODE(info.st_mode) != 0o640 or info.st_gid != private_group or info.st_nlink != 1
    ):
        raise _Denied("untrusted_decision")


def owned_path(path: Path) -> Path:
    for directory in reversed(path.absolute().parents):
        info = directory.lstat()
        if stat.S_ISLNK(info.st_mode) and info.st_uid == 0:
            continue
        check_ownership(info, folder=True)
    resolved = path.resolve(strict=True)
    for directory in resolved.parents:
        check_ownership(directory.lstat(), folder=True)
    return resolved


def read_owned(path: Path, *, private_group: int | None = None) -> bytes:
    # Resolve the installer-managed current release directory once per read.
    if path.is_symlink():
        raise _Denied("untrusted_file")
    if private_group is not None and path.parent.is_symlink():
        raise _Denied("untrusted_decision")
    path = owned_path(path)
    limit = 16384 if private_group is not None else MAX_BYTES
    with pinned(path) as selected:
        info = selected.stat()
        check_ownership(info, private_group=private_group)
        if not 0 < info.st_size <= limit:
            raise _Denied("file_size")
        with selected.open("rb") as stream:
            data = stream.read(info.st_size + 1)
        if len(data) != info.st_size:
            raise _Denied("file_changed")
    return data


def trusted_manifest(path: Path) -> bytes:
    data = read_owned(path)
    if len(data) > 4096:
        raise _Denied("manifest_too_large")
    return data


def _protocol(group: int) -> tuple[_Protocol, bytes]:
    try:
        data = read_owned(_DECISION, private_group=group)
        raw = json.loads(data.decode("utf-8"), object_pairs_hook=unique_fields)
        if (
            not isinstance(raw, dict)
            or cast(dict[str, object], raw).get("decision") != "ALLOW_H2_READ_ONLY"
        ):
            raise _Denied("no_approval")
        return _Protocol.model_validate(raw, strict=True), data
    except _Denied:
        raise
    except (OSError, ValueError, RecursionError) as exc:
        raise _Denied("invalid_or_missing_decision") from exc


def bound_file(path: Path, digest: str) -> bytes:
    data = read_owned(path)
    if sha256(data).hexdigest() != digest:
        raise _Denied("document_changed")
    return data


def check_wiring(profile: HardwareProfile, mapping: BenchMap) -> None:
    gpio, serial, probe = (
        mapping.gpio.instrument,
        mapping.serial.instrument,
        mapping.probe.instrument,
    )
    host = profile.instruments.get(gpio)
    uart = profile.instruments.get(serial)
    if (
        (profile.id, profile.version, profile.target.platform)
        != ("blackpill_pa1", 1, "stm32f411ceu6")
        or mapping.gpio.observe != ["BCM27"]
        or not isinstance(host, HostGpio)
        or set(host.capabilities) != {"digital_input", "edge_detection"}
        or not isinstance(uart, UsbUart)
        or uart.modes != (MODE,)
        or profile.connections
        != {
            "PA1": (GpioLink(instrument=gpio, role="observe", channel="BCM27"),),
            "USART1": (UartLink(instrument=serial, role="uart", dut_tx="PA9", dut_rx="PA10"),),
            "SWD": (SwdLink(instrument=probe, role="program", swdio="PA13", swclk="PA14"),),
            "NRST": (ResetLink(instrument=probe, role="reset"),),
        }
    ):
        raise _Denied("unsupported_wiring")


def probe_identity(permit: HostBinding, mapping: BenchMap) -> str:
    # Local only. Serial numbers are never included in a report or in the map.
    host = text(_MACHINE)
    if (
        not re.fullmatch("[0-9a-f]{32}", host)
        or not int(host, 16)
        or sha256(host.encode()).hexdigest() != permit.host_sha256
    ):
        raise _Denied("host_mismatch")
    probe = text(_USB / mapping.probe.port / "serial")
    adapter = text(_USB / mapping.serial.port / "serial")
    if (
        not re.fullmatch(r"0*[1-9][0-9]{0,9}", probe)
        or sha256(probe.encode()).hexdigest() != permit.jlink_sha256
        or not adapter
        or not adapter.isprintable()
        or sha256(adapter.encode()).hexdigest() != permit.cp2102_sha256
    ):
        raise _Denied("usb_identity_mismatch")
    return probe.lstrip("0")


@dataclass(frozen=True)
class Readiness:
    scenario: Path
    profile: Path
    mapping: Path
    kit_id: UUID = field(repr=False)

    def check(self) -> dict[str, object]:
        """Only metadata. This path never constructs a Commander or attaches to the DUT."""
        guard = _Guard(self)
        ready = guard.authorize()
        return {
            "schema": "crat.blackpill.pa1.h1-check/1",
            "h2_read_ready": ready,
            "dut_access": False,
            "write_authorized": False,
            "jobs_authorized": False,
            "problem": guard.problem,
        }

    def reader(self) -> Commander:
        """Create an inert, serial-bound H2 reader. Caller owns the bench exclusively."""
        guard = _Guard(self)
        if not guard.authorize() or guard.binding is None:
            raise PermissionError("H2 read not authorized")
        return Commander(serial=guard.binding[0], speed_khz=1000, authorize=guard.authorize)


@lru_cache(maxsize=1)
def approved_profile(raw: bytes) -> HardwareProfile:
    return parse_document(raw.decode("utf-8-sig"), HardwareProfile)


def file_stamp(info: os.stat_result) -> tuple[int, ...]:
    return info.st_dev, info.st_ino, info.st_size, info.st_ctime_ns, info.st_mtime_ns


@lru_cache(maxsize=2)
def tool_digest(path: Path, stamp: tuple[int, ...]) -> str:
    # Hash once per unchanged root-owned inode. Re-reading the whole library
    # on every poll would delay revocation on a Pi with slow storage.
    with pinned(path) as selected:
        info = selected.stat()
        check_ownership(info)
        if file_stamp(info) != stamp:
            raise _Denied("jlink_installation_changed")
        with selected.open("rb") as stream:
            value = file_digest(stream, "sha256").hexdigest()
        if file_stamp(selected.stat()) != stamp:
            raise _Denied("jlink_installation_changed")
    return value


def _check_tools(permit: _Protocol) -> None:
    for path, expected in (
        (_COMMANDER, permit.commander_sha256),
        (_COMMANDER.with_name("libjlinkarm.so"), permit.libjlinkarm_sha256),
    ):
        target = owned_path(path)
        info = target.stat()
        check_ownership(info)
        if tool_digest(target, file_stamp(info)) != expected:
            raise _Denied("jlink_installation_changed")


def _diagnose(source: Readiness, permit: _Protocol, *, initial: bool) -> tuple[str, Inventory]:
    bound_file(source.scenario, permit.scenario_sha256)
    hardware = approved_profile(bound_file(source.profile, permit.profile_sha256))
    selectors = BenchMap.model_validate(
        json.loads(
            bound_file(source.mapping, permit.map_sha256).decode("utf-8-sig"),
            object_pairs_hook=unique_fields,
        )
    )
    check_wiring(hardware, selectors)
    result = diagnose(
        source.scenario,
        source.profile,
        source.mapping,
        verify_jlink=True,
        timeout=10 if initial else 1,
    )
    if (
        result.get("ok") is not True
        or result.get("snapshot_matches") is not True
        or result.get("problems") != []
        or result.get("warnings") != []
        or result.get("jlink_verification") != "matched"
        or result.get("host", {}).get("service_account") is not True
        or result.get("host", {}).get("model") != "Raspberry Pi 3 Model B Rev 1.2"
        or not _COMMANDER.is_file()
        or not os.access(_COMMANDER, os.X_OK)
    ):
        raise _Denied("diagnostics_failed")
    _check_tools(permit)
    inventory = Inventory.model_validate(result["inventory"])
    serial = probe_identity(permit, selectors)
    # A current-release switch or map change during the diagnostic must fail closed.
    bound_file(source.scenario, permit.scenario_sha256)
    bound_file(source.profile, permit.profile_sha256)
    bound_file(source.mapping, permit.map_sha256)
    return serial, inventory


@dataclass(repr=False)
class _Guard:
    source: Readiness
    binding: tuple[str, Inventory] | None = None
    decision: bytes | None = None
    deadline: float | None = None
    problem: str | None = None

    def authorize(self) -> bool:
        """Recheck on each Commander poll. A single failure permanently closes this reader."""
        if self.problem is not None:
            return False
        try:
            group = service_group()
            permit, raw = _protocol(group)
            permit.check(self.source.kit_id)
            if self.decision is not None and self.decision != raw:
                raise _Denied("decision_changed")
            start, end = utc_time(permit.valid_from), utc_time(permit.valid_until)
            tick = monotonic()
            now = _now()
            if not start <= now < end:
                raise _Denied("outside_validity")
            if self.deadline is None:
                self.deadline = tick + (end - now).total_seconds()
            if tick >= self.deadline:
                raise _Denied("outside_validity")
            binding = _diagnose(self.source, permit, initial=self.binding is None)
            if self.binding is not None and self.binding != binding:
                raise _Denied("binding_changed")
            if read_owned(_DECISION, private_group=group) != raw:
                raise _Denied("decision_changed")
            if not start <= _now() < end or monotonic() >= self.deadline:
                raise _Denied("outside_validity")
            self.decision, self.binding = raw, binding
            return True
        except _Denied as denial:
            self.problem = str(denial)
        except (KeyError, OSError, ValueError, RuntimeError, TypeError, AttributeError):
            self.problem = "check_unavailable"
        return False
