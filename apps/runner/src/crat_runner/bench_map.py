"""Compare an offline, redacted Linux inventory with a local Pi 3 bench map."""

import re
from dataclasses import asdict
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from crat_contracts.hardware import HardwareProfile
from crat_scenario import ParsedScenario
from crat_scenario.hardware import BCM_CHANNELS

Port = Annotated[str, Field(pattern=r"^[1-9][0-9]{0,2}-[1-9][0-9]?(?:\.[1-9][0-9]?)*$")]
Chip = Annotated[str, Field(pattern=r"^gpiochip[0-9]+$")]
type Adapter = Literal["probe", "serial"]


class _Input(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


class _UsbSelector(_Input):
    instrument: str
    port: Port


class _Probe(_UsbSelector):
    vid: Literal["1366"]
    pid: Literal["0105"]


class _Serial(_UsbSelector):
    vid: Literal["10c4"]
    pid: Literal["ea60"]


class _Controller(_Input):
    instrument: str
    label: Literal["pinctrl-bcm2835"]
    lines: Literal[54]
    observe: list[str]


class BenchMap(_Input):
    format: Literal["crat.bench.map/1"] = Field(alias="schema")
    probe: _Probe
    serial: _Serial
    gpio: _Controller

    @model_validator(mode="after")
    def distinct(self) -> Self:
        names = {self.probe.instrument, self.serial.instrument, self.gpio.instrument}
        pins = set(self.gpio.observe)
        if (
            len(names) != 3
            or "" in names
            or self.probe.port == self.serial.port
            or not pins
            or not pins <= BCM_CHANNELS
            or len(pins) != len(self.gpio.observe)
        ):
            raise ValueError("Overlapping or invalid local selectors")
        return self


class _Device(_Input):
    port: Port
    vid: str
    pid: str
    product: str
    tty: list[str]
    drivers: list[str]


class _Candidates(_Input):
    probe: list[_Device]
    serial: list[_Device]


class _Access(_Input):
    status: str
    path: str | None = None


class _Chip(_Input):
    name: Chip
    label: str
    lines: int


class _Unavailable(_Input):
    error: str


class Inventory(_Input):
    format: Literal["crat.bench.inventory/1"] = Field(alias="schema")
    scope: Literal["bench", "host"]
    host: str
    os: list[str]
    gpio: list[Chip]
    gpio_info: dict[Chip, _Chip | _Unavailable] = Field(default_factory=dict)
    gpio_labels: dict[Chip, str] = Field(default_factory=dict)
    gpio_candidates: list[Chip] | None = None
    usb_candidates: _Candidates
    usb_access: dict[Adapter, _Access] = Field(default_factory=dict[Adapter, _Access])
    other_usb: list[_Device] = Field(default_factory=list[_Device])
    problems: list[str]
    warnings: list[str] = Field(default_factory=list)
    admission: Literal["requires_engineer"]


def _usb(snapshot: Inventory, role: Adapter, selector: _Probe | _Serial) -> list[str]:
    if snapshot.scope != "bench":
        return ["bench_snapshot_required"]
    candidates = snapshot.usb_candidates
    matches = candidates.probe if role == "probe" else candidates.serial
    if len(matches) != 1:
        return ["ambiguous" if matches else "missing"]
    device = matches[0]
    all_devices = candidates.probe + candidates.serial + snapshot.other_usb
    if any(
        other is not device
        and (other.port == device.port or (other.vid, other.pid) == (selector.vid, selector.pid))
        for other in all_devices
    ):
        return ["ambiguous"]
    if (device.port, device.vid, device.pid) != (selector.port, selector.vid, selector.pid):
        return ["binding_mismatch"]
    issues: list[str] = []
    access = snapshot.usb_access.get(role)
    if access is None:
        issues.append("access_unchecked")
    elif access.status != "rw":
        issues.append("access_unavailable")
    if role == "probe":
        # The optional J-Link virtual COM port must never stand in for the USB node.
        if access and access.status == "rw":
            node = re.fullmatch(r"/dev/bus/usb/([0-9]{3})/([0-9]{3})", access.path or "")
            if not node or not int(node[2]) or int(node[1]) != int(selector.port.split("-")[0]):
                issues.append("wrong_usb_node")
    else:
        if "cp210x" not in device.drivers:
            issues.append("driver_missing")
        if (
            len(device.tty) != 1
            or not re.fullmatch(r"ttyUSB[0-9]+", device.tty[0])
            or any(device.tty[0] in d.tty for d in all_devices if d is not device)
        ):
            issues.append("tty_unresolved")
        elif access and access.status == "rw" and access.path != "/dev/" + device.tty[0]:
            issues.append("wrong_tty_node")
    return issues


def _gpio(snapshot: Inventory, selector: _Controller) -> tuple[list[str], list[str]]:
    if not snapshot.gpio:
        return ["missing"], []
    info = snapshot.gpio_info
    if not info:
        return ["gpio_info_unchecked"], []
    if len(set(snapshot.gpio)) != len(snapshot.gpio) or set(info) != set(snapshot.gpio):
        return ["gpio_info_inconsistent"], []
    found: list[str] = []
    denied: list[str] = []
    for name, entry in info.items():
        if isinstance(entry, _Unavailable):
            if entry.error != "EACCES":
                return ["gpio_info_unavailable"], []
            if snapshot.gpio_labels.get(name) == selector.label:
                return ["possible_controller_inaccessible"], []
            denied.append(name)
            continue
        if (
            entry.name != name
            or entry.lines <= 0
            or snapshot.gpio_labels.get(name, entry.label) != entry.label
        ):
            return ["gpio_info_inconsistent"], []
        if (entry.label, entry.lines) == (selector.label, selector.lines):
            found.append(name)
    if len(found) != 1:
        return ["ambiguous" if found else "controller_missing"], []
    if snapshot.gpio_candidates is not None and snapshot.gpio_candidates != found:
        return ["gpio_candidates_inconsistent"], []
    # A known controller remains visible even when unrelated chips could not be inspected.
    # Partial evidence always blocks the overall snapshot check.
    return [], [f"{chip}_access_denied" for chip in sorted(denied)]


def inspect(
    profile: HardwareProfile, lab: ParsedScenario, selectors: BenchMap, snapshot: Inventory
) -> dict[str, object]:
    """Return a diagnostic projection. No device nodes or credentials are returned."""
    bindings = lab.check_profile(profile)
    global_issues: list[str] = []
    if not re.fullmatch(r"Raspberry Pi 3 Model B( Rev [0-9.]+)?", snapshot.host):
        global_issues.append("host_model")
    if snapshot.os != ["ubuntu", "24.04"]:
        global_issues.append("host_os")
    if snapshot.scope != "bench":
        global_issues.append("bench_snapshot_required")
    if snapshot.problems:
        global_issues.append("inventory_reported_problems")

    gpio_issues, warnings = _gpio(snapshot, selectors.gpio)
    if warnings:
        global_issues.append("partial_gpio_inventory")
    if set(snapshot.warnings) - set(warnings):
        global_issues.append("inventory_reported_warnings")
    for b in bindings:
        if b.instrument == selectors.gpio.instrument and (
            b.channel not in selectors.gpio.observe or b.capability == "digital_output"
        ):
            gpio_issues.append("channel_not_observable")

    checks = (
        (
            "probe",
            selectors.probe.instrument,
            "jlink",
            "J-Link",
            _usb(snapshot, "probe", selectors.probe),
        ),
        (
            "serial",
            selectors.serial.instrument,
            "usb_uart",
            "CP2102",
            _usb(snapshot, "serial", selectors.serial),
        ),
        ("gpio", selectors.gpio.instrument, "rpi_gpio", "Raspberry Pi 3 Model B", gpio_issues),
    )
    names = {name for _, name, *_ in checks}
    if names != set(profile.instruments):
        global_issues.append("instrument_set_mismatch")
    instruments: dict[str, object] = {}
    blocked: list[str] = []
    for role, name, driver, model, issues in checks:
        instrument = profile.instruments.get(name)
        if not instrument or (instrument.driver, instrument.model) != (driver, model):
            issues.append("profile_mismatch")
        conflicting = any(
            issue.startswith(role + "_") or (role == "serial" and issue == "tty_unresolved")
            for issue in snapshot.problems
            if not (role == "gpio" and warnings and issue == "gpio_info_unavailable")
        )
        if conflicting and not issues:
            issues.append("inventory_conflict")
        if issues:
            blocked.append(role)
        instruments[role] = {
            "status": "excluded" if issues else "candidate",
            "issues": sorted(set(issues)),
            "channels": sorted({b.channel for b in bindings if b.instrument == name}),
        }
    return {
        "profile": profile.id,
        "profile_version": profile.version,
        "declared_platform": profile.target.platform,
        "bindings": [asdict(b) for b in bindings],
        "instruments": instruments,
        "excluded": blocked,
        "warnings": warnings,
        "problems": global_issues,
        "snapshot_matches": not global_issues and not blocked,
    }
