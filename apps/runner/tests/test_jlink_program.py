"""No hardware or CLI. The probe model owns a byte array and an operation history."""

from collections.abc import Callable
from dataclasses import dataclass, field, replace
from hashlib import sha256
from pathlib import Path
from struct import pack
from typing import Any, cast
from uuid import UUID, uuid4

import pytest

from crat_runner import jlink_program as jp
from crat_runner.instruments import DriverError, Instrument, Programmer

type Check = Callable[[], None]
REFERENCE = pack("<II", 0x20020000, 0x08000009) + b"synthetic reference"
PARTIAL = pack("<II", 0x20020000, 0x08000009) + b"partial"
ORIGIN = 0x08000000
LIMIT = 65536
OPTIONS = "a" * 64


@dataclass
class MemoryProbe:
    kit: UUID = field(default_factory=uuid4)
    target: UUID = field(default_factory=uuid4)
    simulated: bool = True
    occupied: bool = False
    blocked: bool = False
    pending: bool = False
    used: set[UUID] = field(default_factory=set[UUID])
    image: bytearray = field(default_factory=lambda: bytearray(b"\x55" * 524288))
    changes: dict[str, Any] = field(default_factory=dict[str, Any])
    history: list[str] = field(default_factory=list[str])
    inject: Callable[[str], None] = lambda step: None
    arm_ok: bool = True
    commit_ok: bool = True

    def claim(self, permit: jp.TrialPermit, check: Check) -> bool:
        check()
        if self.occupied or self.blocked or self.pending or permit.request_id in self.used:
            return False
        self.occupied = True
        self.used.add(permit.request_id)
        return True

    def inspect(self, check: Check) -> jp.Status:
        check()
        assert self.occupied
        self.inject("inspect")
        return replace(
            jp.Status(
                self.kit,
                self.target,
                pack("<I", 0x10006431),
                pack("<H", 512),
                OPTIONS,
                sha256(self.image[LIMIT:]).hexdigest(),
                True,
                True,
                True,
                False,
                0,
            ),
            **self.changes,
        )

    def arm(self, check: Check) -> bool:
        check()
        self.pending = self.arm_ok
        self.inject("arm")
        return self.pending

    def erase_sector(self, number: int, check: Check) -> None:
        check()
        assert self.pending and self.occupied and 0 <= number <= 3
        self.history.append(f"erase{number}")
        self.image[number * 16384 : (number + 1) * 16384] = b"\xff" * 16384
        self.inject(self.history[-1])

    def read_window(self, check: Check) -> bytes:
        check()
        self.history.append("read")
        self.inject("read")
        return bytes(self.image[:LIMIT])

    def program_origin(self, image: bytes, check: Check) -> None:
        check()
        assert self.pending and self.occupied and image in (REFERENCE, PARTIAL)
        self.history.append("program")
        self.image[: len(image)] = image
        self.inject("program")

    def commit(self, check: Check) -> bool:
        check()
        assert self.pending
        self.inject("commit")
        self.pending = not self.commit_ok
        return self.commit_ok

    def block(self) -> None:
        self.blocked = True

    def release(self) -> None:
        self.occupied = False

    def external_recovery(self) -> None:
        assert not self.occupied
        self.image[:LIMIT] = b"\xff" * LIMIT
        self.pending = self.blocked = False
        self.changes.clear()


@dataclass
class Fixture:
    link: MemoryProbe
    permit: jp.TrialPermit
    build: Path
    now: int = 0
    revoked: bool = False

    def driver(self) -> jp.TrialProgrammer:
        return jp.TrialProgrammer(
            self.link,
            self.build,
            authorize=lambda: None if self.revoked else self.permit,
            clock=lambda: self.now,
        )


@pytest.fixture
def rig(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Fixture:
    link = MemoryProbe()
    lines: list[str] = []
    for role, image in (("reference", REFERENCE), ("partial", PARTIAL)):
        filename = f"pa1-brr136-{role}.bin"
        (tmp_path / filename).write_bytes(image)
        lines.append(sha256(image).hexdigest() + "  " + filename)

    def manifest(trial: bool) -> bytes:
        assert trial is True
        return "\n".join(lines).encode()

    monkeypatch.setattr(jp, "installed_manifest", manifest)
    permit = jp.TrialPermit(
        uuid4(), link.kit, link.target, "reference", OPTIONS, ORIGIN, ORIGIN + LIMIT, 60_000_000_000
    )
    return Fixture(link, permit, tmp_path)


def flash(driver: Programmer, image: bytes = REFERENCE) -> None:
    driver.flash(image, address=ORIGIN, sha256=sha256(image).hexdigest())


def test_transitions_and_shorter_image(rig: Fixture) -> None:
    outside = rig.link.image[LIMIT:]
    for role, image in (("reference", REFERENCE), ("partial", PARTIAL)):
        rig.permit = replace(rig.permit, role=role, request_id=uuid4())
        driver = rig.driver()
        instrument: Instrument = driver
        assert instrument.info.virtual and instrument.discover()
        instrument.initialize()
        assert driver.stage is jp.Stage.READY
        assert driver.identify_target() == "stm32f411ceu6"
        flash(driver, image)
        assert rig.link.pending and driver.stage == jp.Stage.VERIFYING
        driver.verify(image, address=ORIGIN)
        assert not rig.link.pending and driver.stage == jp.Stage.VERIFIED
        assert rig.link.history[-8:] == [
            "erase0",
            "erase1",
            "erase2",
            "erase3",
            "read",
            "program",
            "read",
            "read",
        ]
        assert rig.link.image[:LIMIT] == image.ljust(LIMIT, b"\xff")
        assert rig.link.image[LIMIT:] == outside
        instrument.safe_state()
        instrument.close()
        assert driver.stage == jp.Stage.CLOSED
        with pytest.raises(DriverError, match="claim_denied"):
            rig.driver().initialize()


def test_no_physical_or_readonly_path(rig: Fixture) -> None:
    rig.link.simulated = False
    with pytest.raises(DriverError, match="physical_backend_disabled"):
        rig.driver()
    rig.link.simulated = True
    readonly = cast(Callable[[], jp.TrialPermit | None], lambda: True)
    driver = jp.TrialProgrammer(rig.link, rig.build, authorize=readonly)
    with pytest.raises(DriverError, match="trial_permit_required"):
        driver.initialize()
    assert not rig.link.used


@pytest.mark.parametrize(
    "change",
    [
        {"flash_start": ORIGIN + 1},
        {"flash_end_exclusive": ORIGIN + LIMIT - 1},
        {"flash_end_exclusive": ORIGIN + 524288},
        {"until_ns": 0},
        {"role": "selftest"},
        {"request_id": UUID(int=0)},
    ],
)
def test_permit_boundaries(rig: Fixture, change: dict[str, Any]) -> None:
    rig.permit = replace(rig.permit, **change)
    with pytest.raises(DriverError):
        rig.driver().initialize()
    assert not rig.link.used


@pytest.mark.parametrize(
    "change",
    [
        {"idcode": pack("<I", 0x410)},
        {"idcode": pack("<I", 0x20006431)},
        {"flash_kib": pack("<H", 256)},
        {"kit_id": uuid4()},
        {"target_id": uuid4()},
        {"unprotected": False},
        {"bootloader_absent": False},
        {"halted": False},
        {"busy": True},
        {"errors": 1},
        {"options_sha256": "b" * 64},
    ],
)
def test_reject_preconditions_before_first_effect(rig: Fixture, change: dict[str, Any]) -> None:
    rig.link.changes = change
    driver = rig.driver()
    with pytest.raises(DriverError):
        driver.initialize()
    assert rig.link.blocked and not rig.link.history
    driver.close()
    assert not rig.link.occupied


@pytest.mark.parametrize(
    "image,address,wrong_hash",
    [
        (PARTIAL, ORIGIN, False),
        (REFERENCE, ORIGIN + 4, False),
        (REFERENCE, 0x1FFFC000, False),
        (REFERENCE, ORIGIN, True),
        (bytes(65537), ORIGIN, False),
    ],
)
def test_only_selected_image_at_origin(
    rig: Fixture, image: bytes, address: int, wrong_hash: bool
) -> None:
    driver = rig.driver()
    driver.initialize()
    with pytest.raises(DriverError):
        driver.flash(
            image, address=address, sha256="f" * 64 if wrong_hash else sha256(image).hexdigest()
        )
    assert not rig.link.history


def test_no_manifest_next_to_user_image(rig: Fixture) -> None:
    (rig.build / "pa1-brr136-partial.bin").write_bytes(REFERENCE)
    (rig.build / "SHA256SUMS").write_text("not trusted")
    with pytest.raises(ValueError, match="unknown_partial"):
        rig.driver()
    assert not rig.link.used


@pytest.mark.parametrize(
    "fault",
    [
        "timeout",
        "expiry",
        "clock",
        "revoke",
        "cancel",
        "replace",
        "disconnect",
        "busy",
        "errors",
        "options",
        "outside",
        "tamper",
        "late",
    ],
)
def test_fault_stops_progress_and_blocks_next_session(rig: Fixture, fault: str) -> None:
    driver = rig.driver()

    def inject(op: str) -> None:
        if op == "erase0":
            if fault == "timeout":
                rig.now = 15_000_000_000
            if fault == "clock":
                rig.now = -1
            if fault == "expiry":
                rig.now = 100
            if fault == "revoke":
                rig.revoked = True
            if fault == "cancel":
                driver.cancel()
            if fault == "replace":
                rig.link.target = uuid4()
            if fault == "disconnect":
                raise OSError("PRIVATE")
            if fault == "busy":
                rig.link.changes["busy"] = True
            if fault == "errors":
                rig.link.changes["errors"] = 1
            if fault == "options":
                rig.link.changes["options_sha256"] = "f" * 64
            if fault == "outside":
                rig.link.image[LIMIT] ^= 1
        if op == "erase3" and fault == "tamper":
            rig.link.image[0] = 0
        if op == "program" and fault == "late":
            rig.now = 15_000_000_001

    if fault == "expiry":
        rig.permit = replace(rig.permit, until_ns=100)
    rig.link.inject = inject
    driver.initialize()
    with pytest.raises(DriverError) as exc:
        flash(driver)
    assert "PRIVATE" not in str(exc.value)
    assert rig.link.history[-1] == {"late": "program", "tamper": "read"}.get(fault, "erase0")
    assert rig.link.pending and rig.link.blocked and driver.stage == jp.Stage.FAULTED
    driver.close()
    rig.now = 0
    rig.revoked = False
    rig.permit = replace(rig.permit, request_id=uuid4())
    with pytest.raises(DriverError, match="claim_denied"):
        rig.driver().initialize()


@pytest.mark.parametrize("position", [0, len(REFERENCE) - 1, len(REFERENCE), LIMIT - 1])
def test_verify_again_and_recovery(rig: Fixture, position: int) -> None:
    driver = rig.driver()
    driver.initialize()
    flash(driver)
    rig.link.image[position] ^= 1
    with pytest.raises(DriverError, match="readback_mismatch"):
        driver.verify(REFERENCE, address=ORIGIN)
    driver.close()
    assert rig.link.pending and rig.link.blocked
    rig.link.external_recovery()
    rig.permit = replace(rig.permit, request_id=uuid4())
    fresh = rig.driver()
    fresh.initialize()
    flash(fresh)
    fresh.verify(REFERENCE, address=ORIGIN)
    fresh.close()


def test_exclusive_and_interrupted_work(rig: Fixture) -> None:
    first = rig.driver()
    first.initialize()
    with pytest.raises(DriverError, match="claim_denied"):
        rig.driver().initialize()
    flash(first)
    first.close()
    assert rig.link.pending and rig.link.blocked and not rig.link.occupied


def test_marker_is_mandatory(rig: Fixture) -> None:
    rig.link.arm_ok = False
    first = rig.driver()
    first.initialize()
    with pytest.raises(DriverError, match="arm_failed"):
        flash(first)
    first.close()
    assert not rig.link.history
    rig.link.external_recovery()
    rig.permit = replace(rig.permit, request_id=uuid4())
    rig.link.arm_ok = True
    rig.link.commit_ok = False
    second = rig.driver()
    second.initialize()
    flash(second)
    with pytest.raises(DriverError, match="commit_failed"):
        second.verify(REFERENCE, address=ORIGIN)
    assert rig.link.pending and rig.link.blocked
