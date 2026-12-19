"""The K3 journal index travels as a checksummed object of a K2 ResultManifest."""

import json
from dataclasses import dataclass
from hashlib import sha256
from typing import Any, Literal, Self
from uuid import UUID, uuid5

from pydantic import StrictBool, model_validator

from .attempts import VersionRef
from .common import Contract, Count, Sha256, Text
from .hardware import HardwareRequirements, UartMode, UartNeed
from .runs import InstrumentUse, RunHardware
from .scenario import BranchStep, CallStep, RepeatStep, Scenario, Step

READINGS = frozenset(
    (
        "gpio.read",
        "wait_event",
        "gpio.capture.stop",
        "uart.send",
        "uart.receive.wait",
        "uart.flush",
    )
)
PHASES = frozenset(("scenario.setup", "scenario.teardown", "test.setup", "test.teardown"))


def requires_phase_journal(scenario: Scenario) -> bool:
    """Resolve all possible phase readings, even if a branch is skipped on this run."""
    seen: set[str] = set()

    def reads(steps: tuple[Step, ...]) -> bool:
        for step in steps:
            if step.operation in READINGS:
                return True
            if isinstance(step, CallStep) and step.args.sequence not in seen:
                seen.add(step.args.sequence)
                if reads(scenario.sequences[step.args.sequence].steps):
                    return True
            if isinstance(step, RepeatStep) and reads(step.args.steps):
                return True
            if isinstance(step, BranchStep) and (
                reads(step.args.then) or reads(step.args.otherwise)
            ):
                return True
        return False

    return (
        reads(scenario.setup)
        or reads(scenario.teardown)
        or any(reads(test.setup) or reads(test.teardown) for test in scenario.tests)
    )


@dataclass(frozen=True)
class Bundle:
    manifest: bytes
    objects: dict[UUID, bytes]


def journal_id(run_id: UUID, *, phase_journal: bool = False) -> UUID:
    return uuid5(run_id, "crat/journal/v1.1" if phase_journal else "crat/journal/v1")


def require_journal_id(run_id: UUID, keys: set[UUID], *, phase_journal: bool) -> UUID:
    expected = journal_id(run_id, phase_journal=phase_journal)
    if expected not in keys or journal_id(run_id, phase_journal=not phase_journal) in keys:
        raise ValueError("Missing or unexpected journal version")
    return expected


def report_digest(data: dict[str, Any]) -> str:
    return sha256(json.dumps(data, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def uart_mode(requirements: HardwareRequirements, endpoint: str) -> UartMode:
    modes = [
        item.mode
        for item in requirements.requirements
        if isinstance(item, UartNeed) and item.interface == endpoint
    ]
    if len(modes) != 1:
        raise ValueError("Missing or ambiguous UART mode")
    return modes[0]


class JournalBinding(Contract):
    capability: Text
    endpoint: Text
    instrument: Text
    channel: Text


class JournalDevice(Contract):
    instrument: Text
    driver: Text
    version: Text
    capabilities: tuple[Text, ...]
    virtual: StrictBool


class JournalTest(Contract):
    id: Text
    iterations: Count
    status: Literal[
        "failed", "skipped", "completed", "skip_iteration", "skip_test", "abort_scenario"
    ]


class RecordRef(Contract):
    index: Count
    first_loss_ns: Count | None = None
    last_loss_ns: Count | None = None
    status: Literal["received", "timeout", "incomplete", "flushed"] | None = None
    deadline_ns: Count | None = None

    @model_validator(mode="after")
    def ordered_losses(self) -> Self:
        if (self.first_loss_ns is None) != (self.last_loss_ns is None) or (
            self.first_loss_ns is not None
            and self.last_loss_ns is not None
            and self.first_loss_ns > self.last_loss_ns
        ):
            raise ValueError("Invalid loss interval")
        if self.status is None and self.deadline_ns is not None:
            raise ValueError("Only reception has a deadline")
        return self


class _Step(Contract):
    test: Text | None
    iteration: Count
    phase: Text
    operation: Text
    path: Text
    start_ns: Count
    end_ns: Count
    status: Literal["completed", "skipped", "timeout", "interrupted", "failed"]
    measurement: Text | None
    endpoint: Text | None
    detail: str | None
    reading: RecordRef | None
    late: RecordRef | None

    @model_validator(mode="after")
    def coherent_step(self) -> Self:
        if self.end_ns < self.start_ns:
            raise ValueError("Invalid step interval")
        if self.late and (
            not self.reading
            or self.operation != "uart.receive.wait"
            or self.late.status != "flushed"
            or self.status != "timeout"
        ):
            raise ValueError("Unexpected late reception")
        if self.reading and (not self.endpoint or self.status == "skipped"):
            raise ValueError("Invalid reading location")
        if (
            self.status in ("completed", "timeout")
            and self.operation in READINGS
            and self.reading is None
        ):
            raise ValueError("Missing reading")
        return self


class JournalStep(_Step):
    @model_validator(mode="after")
    def legacy_location(self) -> Self:
        if self.reading and (not self.test or not self.iteration):
            raise ValueError("Invalid reading location")
        return self


class JournalStepV11(_Step):
    @model_validator(mode="after")
    def location(self) -> Self:
        if self.phase in ("scenario.setup", "scenario.teardown"):
            if self.test is not None or self.iteration:
                raise ValueError("Invalid scenario location")
        elif not self.test or self.test.startswith("@"):
            raise ValueError("Missing test or reserved name")
        elif self.phase == "test.setup":
            if self.iteration:
                raise ValueError("Test setup precedes the first iteration")
        elif self.phase != "test.teardown" and (
            self.phase not in ("before_each", "steps", "after_each") or not self.iteration
        ):
            raise ValueError("Invalid iteration location")
        return self


def record_address(step: _Step, position: int, late: bool) -> tuple[str, int, str]:
    if isinstance(step, JournalStepV11) and step.phase in PHASES:
        name = f"@phase/{position}" + ("/late" if late else "")
        return step.test or "@scenario", step.iteration or 1, name
    if not step.test or not step.iteration:
        raise ValueError("Invalid reading location")
    return step.test, step.iteration, record_name(step, position, late)


def record_name(step: _Step, position: int, late: bool) -> str:
    if late:
        return f"@late/{position}"
    return step.measurement or f"@reading/{position}"


class _Index[V: str, S: _Step](Contract):
    schema_version: V
    kind: Literal["journal_index"]
    run_id: UUID
    report_sha256: Sha256
    scenario: Text
    scenario_sha256: Sha256
    image_sha256: Sha256
    requirements: HardwareRequirements
    clock_id: Text
    bindings: tuple[JournalBinding, ...]
    devices: tuple[JournalDevice, ...]
    start_ns: Count
    end_ns: Count
    runner_version: Text
    status: Literal["completed", "aborted", "technical_error", "limit_exceeded"]
    error: str | None
    operations: Count
    resets: Count
    transmissions: Count
    tests: tuple[JournalTest, ...]
    steps: tuple[S, ...]

    @model_validator(mode="after")
    def coherent_index(self) -> Self:
        if self.end_ns < self.start_ns or any(
            s.start_ns < self.start_ns or s.end_ns > self.end_ns for s in self.steps
        ):
            raise ValueError("Invalid journal interval")
        expected = 0
        for step in self.steps:
            for ref in (step.reading, step.late):
                if ref:
                    if ref.index != expected:
                        raise ValueError("Out of order or duplicate measurement reference")
                    expected += 1
        devices = {d.instrument: d for d in self.devices}
        if len(devices) != len(self.devices) or any(
            b.instrument not in devices or b.capability not in devices[b.instrument].capabilities
            for b in self.bindings
        ):
            raise ValueError("Inconsistent device bindings")
        return self

    def hardware(self, profile: VersionRef) -> RunHardware:
        return RunHardware(
            profile=profile,
            runner_version=self.runner_version,
            instruments=tuple(
                InstrumentUse(
                    instrument=d.instrument,
                    driver=d.driver,
                    driver_version=d.version,
                    channels=tuple(
                        dict.fromkeys(
                            b.channel for b in self.bindings if b.instrument == d.instrument
                        )
                    ),
                )
                for d in self.devices
            ),
        )


class JournalIndex(_Index[Literal["1.0"], JournalStep]):
    pass


class JournalIndexV11(_Index[Literal["1.1"], JournalStepV11]):
    @model_validator(mode="after")
    def check_iterations(self) -> Self:
        tests = {test.id: test for test in self.tests}
        if len(tests) != len(self.tests) or any(name.startswith("@") for name in tests):
            raise ValueError("Invalid test identifiers")
        for step in self.steps:
            if step.test is None:
                continue
            test = tests.get(step.test)
            if (
                not test
                or test.status == "skipped"
                or step.iteration > test.iterations
                or step.phase == "test.teardown"
                and step.iteration != test.iterations
            ):
                raise ValueError("Invalid test or iteration")
        return self


type Journal = JournalIndex | JournalIndexV11
type IndexedStep = JournalStep | JournalStepV11


def read_journal(objects: dict[UUID, bytes], run_id: UUID, *, phase_journal: bool) -> Journal:
    key = require_journal_id(run_id, set(objects), phase_journal=phase_journal)
    model = JournalIndexV11 if phase_journal else JournalIndex
    return model.model_validate_json(objects[key])
