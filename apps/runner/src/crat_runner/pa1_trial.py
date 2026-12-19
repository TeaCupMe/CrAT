"""One isolated, owner-authorized BlackPill trial. No HTTP client or runner credentials."""

import json
import os
import sys
from collections.abc import Callable
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from time import monotonic_ns
from typing import Literal
from uuid import UUID

from pydantic import Field

from crat_contracts.attempts import VersionRef
from crat_contracts.bundle import Bundle
from crat_contracts.common import Sha256
from crat_scenario import ParsedScenario, parse_scenario

from . import pa1_h1 as h1
from .bench import Bench
from .bench_map import Inventory
from .bundle import pack_physical_journal
from .execution import ExecutionObserver, execute
from .f411_images import validate_pair
from .instruments import DriverError, Reception, Trace
from .jlink_openocd import Bench as Target
from .jlink_openocd import physical_programmer
from .jlink_program import END, ORIGIN, TrialPermit
from .linux_inputs import bind_inputs
from .openocd_pipe import require_isolation
from .pa1_exchange import IMAGE, PROFILE
from .pa1_h2 import STATE, exclusive_session, installed_manifest
from .pi_diagnostics import diagnose, read_map
from .pi_inventory import text
from .report import RunReport

_GRANT = Path("/etc/crat-runner/pa1-trial.json")
_OPENOCD = Path("/usr/bin/openocd")
_SCENARIO = "7ee06bd04a24ecb953ebf564ed343305fe5f5bc60bbe10a1db02f62449e2c8e2"
_MAP = "e6df19c922f9eab668e33d0923bfeb990a2cf228efe63ec39e01a8a1f507110f"
_USB = Path("/sys/bus/usb/devices")


class Approval(h1.HostBinding):
    format_id: Literal["crat.blackpill.pa1.trial/1"] = Field(alias="schema")
    decision: Literal["PROGRAM_AND_TEST_64K", "RUN_MOODLE_REFERENCE_64K"]
    engineer: str = Field(pattern=r"^[a-zA-Z0-9_.-]{1,64}$")
    pcb: Literal["WeAct V3.0"]
    target: Literal["STM32F411CEU6"]
    wiring: Literal["SWD_NRST_USART1_PA1_1K_BCM27"]
    exclusive: bool
    bootloader_absent: bool
    common_ground_levels_no_backfeed: bool
    valid_from: str
    valid_until: str
    kit_id: str
    target_id: str
    request_id: str
    uid_sha256: Sha256
    options_sha256: Sha256
    openocd_sha256: Sha256
    role: Literal["reference", "partial"]
    image_sha256: Sha256

    def permit(self, request: UUID, *, moodle: bool = False) -> TrialPermit:
        if moodle:
            if (
                self.decision != "RUN_MOODLE_REFERENCE_64K"
                or self.role != "reference"
                or self.image_sha256 != IMAGE
            ):
                raise PermissionError("moodle_approval_required")
        elif self.decision != "PROGRAM_AND_TEST_64K":
            raise PermissionError("local_approval_required")
        if not (
            self.exclusive and self.bootloader_absent and self.common_ground_levels_no_backfeed
        ):
            raise PermissionError("unconfirmed")
        ids = (self.request_id, self.kit_id, self.target_id)
        if (
            str(request) != self.request_id
            or len(set(ids)) != 3
            or any(str(UUID(value)) != value or not UUID(value).int for value in ids)
        ):
            raise PermissionError("wrong_request")
        start, end = h1.utc_time(self.valid_from), h1.utc_time(self.valid_until)
        tick = monotonic_ns()
        now = datetime.now(UTC)
        if not start <= now < end or (end - start).total_seconds() > 3600:
            raise PermissionError("invalid_period")
        return TrialPermit(
            request,
            UUID(self.kit_id),
            UUID(self.target_id),
            self.role,
            self.options_sha256,
            ORIGIN,
            END,
            tick + int((end - now).total_seconds() * 1e9),
        )


def _approval(group: int) -> tuple[Approval, bytes]:
    raw = h1.read_owned(_GRANT, private_group=group)
    return Approval.model_validate(
        json.loads(raw.decode("utf8"), object_pairs_hook=h1.unique_fields), strict=True
    ), raw


def _devices() -> tuple[str, ...]:
    ports = (_USB / "1-1.5", _USB / "1-1.4")
    return tuple(text(port / key) for port in ports for key in ("devnum", "serial"))


class _Guard:
    def __init__(self, request: UUID, check: Callable[[], None] | None, *, moodle: bool):
        self.group = h1.service_group()
        self.approval, self.raw = _approval(self.group)
        self.permit = self.approval.permit(request, moodle=moodle)
        self.start = h1.utc_time(self.approval.valid_from)
        self.end = h1.utc_time(self.approval.valid_until)
        self.stamp = h1.file_stamp(_GRANT.lstat())
        self.devices = _devices()
        self.other = check
        self.revoked = False
        path = h1.owned_path(_OPENOCD)
        if path != _OPENOCD or h1.tool_digest(path, h1.file_stamp(path.stat())) != (
            self.approval.openocd_sha256
        ):
            raise PermissionError("untrusted_tool")
        self.tool = h1.file_stamp(path.stat())
        if not all(self.devices) or h1.read_owned(_GRANT, private_group=self.group) != self.raw:
            raise PermissionError("binding_changed")

    def check(self) -> None:
        if self.revoked:
            raise PermissionError("revoked")
        self.revoked = True
        if self.other:
            self.other()
        if (
            monotonic_ns() >= self.permit.until_ns
            or not self.start <= datetime.now(UTC) < self.end
            or h1.file_stamp(_GRANT.lstat()) != self.stamp
            or h1.file_stamp(_OPENOCD.lstat()) != self.tool
            or _devices() != self.devices
        ):
            raise PermissionError("revoked")
        self.revoked = False

    def current(self) -> TrialPermit | None:
        try:
            self.check()
            return self.permit
        except OSError:
            return None


def _prepare(
    guard: _Guard, profile: VersionRef | None, image: bytes | None
) -> tuple[ParsedScenario, Bench, bytes, str, VersionRef]:
    permit, approval = guard.permit, guard.approval
    release = Path(sys.prefix).resolve().parent
    pair = validate_pair(release, installed_manifest(True), pa1_brr136=True)
    expected = pair[permit.role]
    if image is None:
        image = expected
    digest = sha256(image).hexdigest()
    if image != expected or digest != approval.image_sha256:
        raise PermissionError("image_mismatch")
    ref = profile or VersionRef(id=permit.kit_id, version=1, sha256=PROFILE)
    if ref.sha256 != PROFILE or ref.version != 1:
        raise PermissionError("profile_mismatch")
    scenario = release / "uart_gpio_control_f411.yaml"
    board = release / "blackpill_basic.yaml"
    route = release / "blackpill-pa1-pi3.json"
    parsed = parse_scenario(h1.bound_file(scenario, _SCENARIO).decode())
    parsed.check_execution()
    hardware = h1.approved_profile(h1.bound_file(board, PROFILE))
    h1.bound_file(route, _MAP)
    mapping = read_map(route)
    h1.check_wiring(hardware, mapping)
    serial = h1.probe_identity(approval, mapping)
    guard.check()
    result = diagnose(scenario, board, route, verify_jlink=True, timeout=10)
    if (
        result.get("ok") is not True
        or result.get("snapshot_matches") is not True
        or result.get("jlink_verification") != "matched"
        or result.get("warnings") != []
        or result.get("problems") != []
        or result.get("host", {}).get("model") != "Raspberry Pi 3 Model B Rev 1.2"
    ):
        raise PermissionError("diagnosis_failed")
    inventory = Inventory.model_validate(result["inventory"])
    target = Target(permit.kit_id, permit.target_id, approval.uid_sha256, serial, True)
    clock, drivers = bind_inputs(
        hardware, mapping, inventory, authorize=lambda: guard.current() is not None
    )
    drivers[mapping.probe.instrument] = physical_programmer(
        target, release, STATE, authorize=guard.current
    )
    bench = Bench(clock, parsed.check_profile(hardware), drivers, parsed.requirements)
    guard.check()
    return parsed, bench, image, digest, ref


def ready_for_attempt(attempt: UUID) -> bool:
    """Passive readiness only. No SWD, GPIO request, UART open or request consumption."""
    try:
        with exclusive_session():
            require_isolation()
            guard = _Guard(attempt, None, moodle=True)
            if (STATE / "pa1-trial.pending").exists() or (
                STATE / ("pa1-trial.used-" + attempt.hex)
            ).exists():
                return False
            _prepare(guard, None, None)
            return True
    except (OSError, ValueError, RuntimeError):
        return False


def trial(
    request: UUID,
    *,
    profile: VersionRef | None = None,
    image: bytes | None = None,
    observer: ExecutionObserver | None = None,
    run_id: UUID | None = None,
) -> tuple[RunReport, Bundle]:
    remote = run_id is not None
    if remote:
        if (
            not run_id
            or not run_id.int
            or run_id == request
            or (profile is None or image is None or observer is None)
        ):
            raise PermissionError("incomplete_job")
    elif profile is not None or image is not None or observer is not None:
        raise PermissionError("local_only")
    with exclusive_session():
        require_isolation()
        guard = _Guard(request, observer.check if observer else None, moodle=remote)
        parsed, bench, firmware, digest, ref = _prepare(guard, profile, image)
        report = execute(parsed, bench, firmware, sha256=digest, observer=observer)
        if report.status != "completed":
            raise DriverError("bench", "execute", report.error or report.status)
        guard.check()
        return report, pack_physical_journal(report, run_id or request, ref)


def run_local(request: UUID) -> dict[str, object]:
    """Write a private journal exactly once. Never register or post the result."""
    directory = STATE / ("pa1-local-" + request.hex)
    directory.mkdir(mode=0o700)
    report, bundle = trial(request)
    for key, blob in [*bundle.objects.items(), ("manifest.json", bundle.manifest)]:
        with (directory / str(key)).open("xb") as stream:
            stream.write(blob)
            stream.flush()
            os.fsync(stream.fileno())
    readings = [step.reading for step in report.steps if step.reading is not None]
    return {
        "status": report.status,
        "request": str(request),
        "firmware_sha256": report.image_sha256,
        "manifest_sha256": sha256(bundle.manifest).hexdigest(),
        "tests": len(report.tests),
        "resets": report.resets,
        "commands": report.transmissions,
        "replies": sum(isinstance(r, Reception) and r.status == "received" for r in readings),
        "edges": sum(len(r.edges) for r in readings if isinstance(r, Trace)),
        "incomplete": sum(not r.quality.complete for r in readings),
        "warnings": sorted({item for r in readings for item in r.quality.warnings}),
    }
