"""Materialize a single run using fixed names. No paths cross the IPC boundary."""

from dataclasses import asdict, dataclass
from functools import cached_property
from hashlib import sha256
from pathlib import Path

from crat_contracts.api import Assignment
from crat_contracts.bundle import JournalBinding, requires_phase_journal
from crat_contracts.hardware import HardwareProfile
from crat_contracts.ipc import SOURCE_LIMIT, Prepare
from crat_scenario import ParsedScenario, parse_scenario
from crat_scenario.check_hardware import parse_document
from crat_scenario.hardware import get_platform
from crat_scenario.image import MAX_FIRMWARE_BYTES, image_error


def _check(data: bytes, size: int, digest: str) -> None:
    if len(data) != size or sha256(data).hexdigest() != digest:
        raise ValueError("Resource size or digest mismatch")


def _read(name: str, size: int) -> bytes:
    with Path(name).open("rb") as source:
        return source.read(size + 1)


@dataclass(frozen=True)
class RunFiles:
    scenario: bytes
    profile: bytes
    firmware: bytes

    @cached_property
    def lab(self) -> ParsedScenario:
        return parse_scenario(self.scenario.decode())

    def prepare(
        self, assignment: Assignment, max_result_bytes: int, *, protocol_version: str = "1.0"
    ) -> Prepare:
        if max(len(self.scenario), len(self.profile)) > SOURCE_LIMIT:
            raise ValueError("Input exceeds the local resource limit")
        _check(self.scenario, len(self.scenario), assignment.scenario.sha256)
        _check(self.profile, len(self.profile), assignment.profile.sha256)
        _check(self.firmware, assignment.firmware.size_bytes, assignment.firmware.sha256)
        lab = self.lab
        lab.check_execution()
        if protocol_version not in ("1.0", "1.1") or (
            requires_phase_journal(lab.model) and protocol_version != "1.1"
        ):
            raise ValueError("Incompatible runner protocol for scenario")
        profile = parse_document(self.profile.decode(), HardwareProfile)
        bindings = _bindings(lab, profile, assignment.profile.version, len(self.firmware))
        _check_image(lab, self.firmware)
        return Prepare(
            kind="prepare",
            scenario=assignment.scenario,
            scenario_bytes=len(self.scenario),
            profile=assignment.profile,
            profile_bytes=len(self.profile),
            firmware_sha256=assignment.firmware.sha256,
            firmware_bytes=len(self.firmware),
            bindings=bindings,
            max_result_bytes=max_result_bytes,
        )

    def write(self, directory: Path) -> None:
        (directory / "scenario.yaml").write_bytes(self.scenario)
        (directory / "profile.yaml").write_bytes(self.profile)
        (directory / "firmware.bin").write_bytes(self.firmware)


def _check_image(lab: ParsedScenario, firmware: bytes) -> None:
    reason = image_error(firmware, get_platform(lab.model.target.platform))
    if reason:
        raise ValueError(reason)


def _bindings(
    lab: ParsedScenario, profile: HardwareProfile, version: int, size: int
) -> tuple[JournalBinding, ...]:
    if profile.version != version or not 0 < size <= MAX_FIRMWARE_BYTES:
        raise ValueError("Wrong profile version or firmware size")
    return tuple(JournalBinding(**asdict(b)) for b in lab.check_profile(profile))


def load_resources(request: Prepare) -> tuple[ParsedScenario, HardwareProfile, bytes]:
    scenario = _read("scenario.yaml", request.scenario_bytes)
    profile_data = _read("profile.yaml", request.profile_bytes)
    _check(scenario, request.scenario_bytes, request.scenario.sha256)
    _check(profile_data, request.profile_bytes, request.profile.sha256)
    lab = parse_scenario(scenario.decode())
    lab.check_execution()
    profile = parse_document(profile_data.decode(), HardwareProfile)
    if _bindings(lab, profile, request.profile.version, request.firmware_bytes) != request.bindings:
        raise ValueError("Different instrument bindings")
    image = _read("firmware.bin", request.firmware_bytes)
    _check(image, request.firmware_bytes, request.firmware_sha256)
    _check_image(lab, image)
    return lab, profile, image
