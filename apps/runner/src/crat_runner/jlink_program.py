"""Bounded PA1 programming protocol. The base class accepts only simulated transports."""

import re
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum, auto
from hashlib import sha256 as digest
from pathlib import Path
from time import monotonic_ns
from typing import Literal, Protocol, runtime_checkable
from uuid import UUID

from .f411_images import PAIR, validate_pair
from .instruments import DeviceInfo, DriverError
from .jlink_capture import PLATFORM, check_identity
from .pa1_h2 import installed_manifest

# RM0383 §3.3. This trial has one fixed window, independent of the upload limit.
ORIGIN = 0x08000000
SECTOR_BYTES = 16 * 1024
SECTORS = (0, 1, 2, 3)
WINDOW = len(SECTORS) * SECTOR_BYTES
END = ORIGIN + WINDOW
ERASED = b"\xff" * WINDOW


@dataclass(frozen=True, slots=True)
class TrialPermit:
    """One PA1 experiment. Neither H1 nor a boolean can stand in for this grant."""

    request_id: UUID
    kit_id: UUID
    target_id: UUID
    role: Literal["reference", "partial"]
    expected_options_sha256: str
    flash_start: int
    flash_end_exclusive: int
    until_ns: int


@dataclass(frozen=True, slots=True)
class Status:
    kit_id: UUID
    target_id: UUID
    idcode: bytes
    flash_kib: bytes
    options_sha256: str
    outside_sha256: str
    unprotected: bool
    bootloader_absent: bool
    halted: bool
    busy: bool
    errors: int


class Stage(StrEnum):
    NEW = auto()
    READY = auto()
    ERASING = auto()
    PROGRAMMING = auto()
    VERIFYING = auto()
    VERIFIED = auto()
    FAULTED = auto()
    CLOSED = auto()


class ProgramTransport(Protocol):
    """Cooperative deadline and revocation checks also apply within every long operation.

    Claim must be exclusive, reject a blocked target and consume an unused request.
    Before the first change, arm persists an incomplete-operation marker. A fault
    survives release. Only an independent recovery procedure can clear it.
    """

    @property
    def simulated(self) -> bool: ...
    def claim(self, permit: TrialPermit, check: Callable[[], None]) -> bool: ...
    def inspect(self, check: Callable[[], None]) -> Status: ...
    def arm(self, check: Callable[[], None]) -> bool: ...
    def erase_sector(self, number: int, check: Callable[[], None]) -> None: ...
    def read_window(self, check: Callable[[], None]) -> bytes: ...
    def program_origin(self, image: bytes, check: Callable[[], None]) -> None: ...
    def commit(self, check: Callable[[], None]) -> bool: ...
    def block(self) -> None: ...
    def release(self) -> None: ...


@runtime_checkable
class _Reset(Protocol):
    def reset_verified(self, run: bool, check: Callable[[], None]) -> None: ...


class TrialProgrammer:
    """One attempt per object. Transport accepts neither paths nor command strings."""

    info = DeviceInfo("probe", "virtual.jlink_pa1", "1", frozenset({"flash"}), True)

    def __init__(
        self,
        transport: ProgramTransport,
        build: Path,
        *,
        authorize: Callable[[], TrialPermit | None],
        timeout_seconds: int = 15,
        clock: Callable[[], int] = monotonic_ns,
    ):
        if transport.simulated is not self.info.virtual:
            raise DriverError("probe", "admission", "physical_backend_disabled")
        limit = 60 if self.info.virtual else 120
        if type(timeout_seconds) is not int or not 1 <= timeout_seconds <= limit:
            raise ValueError("Invalid trial timeout")
        self._pair = validate_pair(build, installed_manifest(True), pa1_brr136=True)
        self._port = transport
        self._authorize = authorize
        self._clock = clock
        self._timeout = timeout_seconds * 1_000_000_000
        self._running = False
        self._failed = False
        self._stage = Stage.NEW
        self._owned = False
        self._tick = 0
        self._deadline = 0
        self._permit: TrialPermit | None = None
        self._initial: Status | None = None
        self._expected = b""

    @property
    def stage(self) -> Stage:
        return Stage.FAULTED if self._failed else self._stage

    def discover(self) -> bool:
        return self._port.simulated is self.info.virtual and self.stage not in (
            Stage.CLOSED,
            Stage.FAULTED,
        )

    def _error(self, reason: str) -> DriverError:
        return DriverError("probe", self.stage, reason)

    def _block(self) -> None:
        if self.stage in (Stage.CLOSED, Stage.FAULTED):
            return
        self._failed = True
        if self._owned:
            try:
                self._port.block()
            except Exception:
                raise self._error("blocking_failed") from None

    def _run[T](self, op: Callable[[], T]) -> T:
        try:
            return op()
        except BaseException as exc:
            error = self._error("transport_failure")
            self._block()
            if isinstance(exc, DriverError) or not isinstance(exc, Exception):
                raise
            raise error from None

    def _time(self) -> int:
        tick = self._clock()
        if type(tick) is not int or tick < self._tick:
            raise self._error("clock_failure")
        self._tick = tick
        return tick

    def _check(self) -> None:
        if not self.discover():
            raise self._error("unavailable")
        if self._time() >= self._deadline:
            raise self._error("timeout")
        current = self._authorize()
        if type(current) is not TrialPermit or self._permit != current:
            raise self._error("revoked")
        if self._time() >= min(self._deadline, current.until_ns):
            raise self._error("timeout")

    def _inspect(self) -> Status:
        self._check()
        status = self._port.inspect(self._check)
        self._check()
        permit = self._permit
        if (
            type(status) is not Status
            or permit is None
            or (
                status.kit_id != permit.kit_id
                or status.target_id != permit.target_id
                or type(status.idcode) is not bytes
                or type(status.flash_kib) is not bytes
                or status.idcode != b"\x31\x64\x00\x10"
            )
        ):
            raise self._error("wrong_target")
        try:
            check_identity(status.idcode, status.flash_kib)
        except ValueError:
            raise self._error("wrong_target") from None
        if (
            status.unprotected is not True
            or status.bootloader_absent is not True
            or status.halted is not True
            or status.busy is not False
            or type(status.errors) is not int
            or status.errors != 0
            or status.options_sha256 != permit.expected_options_sha256
            or not re.fullmatch("[a-f0-9]{64}", status.outside_sha256)
            or (self._initial is not None and self._initial != status)
        ):
            raise self._error("unsafe_target")
        return status

    def initialize(self) -> None:
        self._run(self._initialize)

    def _initialize(self) -> None:
        if self.stage != Stage.NEW or not self.discover():
            raise self._error("invalid_state")
        self._deadline = self._time() + self._timeout
        permit = self._authorize()
        if type(permit) is not TrialPermit or (
            type(permit.role) is not str
            or permit.role not in PAIR
            or not all(
                type(i) is UUID and i.int
                for i in (permit.request_id, permit.kit_id, permit.target_id)
            )
            or type(permit.until_ns) is not int
            or type(permit.flash_start) is not int
            or type(permit.flash_end_exclusive) is not int
            or (permit.flash_start, permit.flash_end_exclusive) != (ORIGIN, END)
            or not re.fullmatch("[a-f0-9]{64}", permit.expected_options_sha256)
        ):
            raise self._error("trial_permit_required")
        self._permit = permit
        self._expected = self._pair[permit.role]
        self._check()
        if self._port.claim(permit, self._check) is not True:
            raise self._error("claim_denied")
        self._owned = True
        self._initial = self._inspect()
        self._stage = Stage.READY

    def _require(self, stage: Stage) -> None:
        if self.stage != stage or not self._owned:
            raise self._error("invalid_state")

    def diagnose(self) -> None:
        self.identify_target()

    def identify_target(self) -> str:
        def identify() -> str:
            if not self._owned or self.stage not in (Stage.READY, Stage.VERIFIED):
                raise self._error("invalid_state")
            self._inspect()
            return PLATFORM.id

        return self._run(identify)

    def _match(self, image: bytes, address: int) -> None:
        if (
            type(address) is not int
            or address != ORIGIN
            or type(image) is not bytes
            or image != self._expected
        ):
            raise self._error("unexpected_image")

    def _compare(self, expected: bytes) -> None:
        self._inspect()
        data = self._port.read_window(self._check)
        self._inspect()
        if type(data) is not bytes or data != expected:
            raise self._error("readback_mismatch")

    def flash(self, image: bytes, *, address: int, sha256: str) -> None:
        def program() -> None:
            self._require(Stage.READY)
            self._match(image, address)
            if type(sha256) is not str or sha256 != digest(self._expected).hexdigest():
                raise self._error("digest_mismatch")
            self._inspect()
            if self._port.arm(self._check) is not True:
                raise self._error("arm_failed")
            self._check()
            self._stage = Stage.ERASING
            for number in SECTORS:
                self._inspect()
                self._port.erase_sector(number, self._check)
            self._compare(ERASED)
            self._stage = Stage.PROGRAMMING
            self._inspect()
            self._port.program_origin(self._expected, self._check)
            self._check()
            self._stage = Stage.VERIFYING
            self._compare(self._expected.ljust(WINDOW, b"\xff"))

        self._run(program)

    def verify(self, image: bytes, *, address: int) -> None:
        def verify_again() -> None:
            self._require(Stage.VERIFYING)
            self._match(image, address)
            self._compare(self._expected.ljust(WINDOW, b"\xff"))
            if self._port.commit(self._check) is not True:
                raise self._error("commit_failed")
            self._inspect()
            self._stage = Stage.VERIFIED

        self._run(verify_again)

    def _reset(self, run: bool) -> None:
        self._require(Stage.VERIFIED)
        if not isinstance(self._port, _Reset):
            raise self._error("reset_unavailable")
        # Programming has its own deadline. The grant's expiry still bounds the
        # entire session, including the last transition to the halted state.
        self._deadline = self._time() + self._timeout
        self._check()
        self._port.reset_verified(run, self._check)
        self._running = run
        self._check()

    def reset_run(self) -> None:
        self._run(lambda: self._reset(True))

    def reset_halt(self) -> None:
        self._run(lambda: self._reset(False))

    def cancel(self) -> None:
        self._block()

    def safe_state(self) -> None:
        if self.stage == Stage.VERIFIED and self._running:
            self.reset_halt()
        if self.stage in (Stage.READY, Stage.VERIFIED):
            self.diagnose()
        elif self.stage not in (Stage.NEW, Stage.CLOSED):
            self._block()
            raise self._error("recovery_required")

    def close(self) -> None:
        if self._owned:
            try:
                if self.stage == Stage.VERIFIED and self._running:
                    self.reset_halt()
                if self.stage not in (Stage.READY, Stage.VERIFIED):
                    self._block()
            finally:
                try:
                    self._run(self._port.release)
                finally:
                    self._owned = False
        if self.stage != Stage.FAULTED:
            self._stage = Stage.CLOSED
