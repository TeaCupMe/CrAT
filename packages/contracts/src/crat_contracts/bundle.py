"""The K3 journal index travels as a checksummed object of a K2 ResultManifest."""

import json
from dataclasses import dataclass
from hashlib import sha256
from typing import Any, Literal, Self
from uuid import UUID, uuid5

from pydantic import StrictBool, model_validator

from .attempts import VersionRef
from .common import Contract, Count, Document, Sha256, Text
from .hardware import HardwareRequirements, UartMode, UartNeed
from .runs import InstrumentUse, RunHardware


@dataclass(frozen=True)
class Bundle:
    manifest: bytes
    objects: dict[UUID, bytes]


def journal_id(run_id: UUID) -> UUID:
    return uuid5(run_id, "crat/journal/v1")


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


class JournalStep(Contract):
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
        if self.reading and (
            not self.endpoint or not self.test or not self.iteration or self.status == "skipped"
        ):
            raise ValueError("Invalid reading location")
        if (
            self.status in ("completed", "timeout")
            and self.operation
            in (
                "gpio.read",
                "wait_event",
                "gpio.capture.stop",
                "uart.send",
                "uart.receive.wait",
                "uart.flush",
            )
            and self.reading is None
        ):
            raise ValueError("Missing reading")
        return self


def record_name(step: JournalStep, position: int, late: bool) -> str:
    if late:
        return f"@late/{position}"
    return step.measurement or f"@reading/{position}"


class JournalIndex(Document):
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
    steps: tuple[JournalStep, ...]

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
