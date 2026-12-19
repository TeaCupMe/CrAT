"""Request and response bodies for the versioned REST surface."""

from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import AwareDatetime, Field, model_validator

from .attempts import (
    Attempt,
    CheckVersion,
    Grade,
    GradeRevision,
    VersionRef,
)
from .common import Artifact, Contract, Count, Document, PositiveCount, Sha256, Text
from .moodle import LmsAttempt as LmsAttempt
from .rest import ApiError as ApiError
from .rest import Page, Version, Versions
from .runs import Run, RunStatus


class VersionPage(Page[VersionRef]):
    """Page of published versions in descending publication order."""


class StaffAttempt(Document):
    attempt: Attempt
    check: CheckVersion
    runs: tuple[Run, ...]
    grades: tuple[GradeRevision, ...]

    @model_validator(mode="after")
    def same_attempt(self) -> Self:
        if self.check.id != self.attempt.submission.check_version_id:
            raise ValueError("Check version mismatch")
        for run in self.runs:
            if run.origin.type != "STUDENT" or run.origin.attempt_id != self.attempt.id:
                raise ValueError("Unrelated run")
        return self


class Registration(Document):
    token: Text = Field(repr=False, json_schema_extra={"writeOnly": True})
    runner_version: Text
    supported_schemas: Versions
    supported_protocols: Versions


PROTOCOL_HEADER = "X-Runner-Protocol"
LEASE_HEADER = "X-Lease-ID"
DIGEST_HEADER = "X-Content-SHA256"
FILE_KINDS = ("firmware", "scenario", "profile")


class RunnerTiming(Contract):
    poll_seconds: PositiveCount = 30
    heartbeat_seconds: PositiveCount = 15
    offline_seconds: PositiveCount = 60
    lease_seconds: PositiveCount = 60
    renewal_seconds: PositiveCount = 15
    progress_seconds: PositiveCount = 2

    @model_validator(mode="after")
    def valid_intervals(self) -> Self:
        if (
            self.heartbeat_seconds >= self.offline_seconds
            or self.renewal_seconds >= self.lease_seconds
        ):
            raise ValueError("Heartbeat and renewal must precede their deadlines")
        return self


class RunnerCredentials(Document):
    runner_id: UUID
    bench_id: UUID
    token: Text = Field(repr=False)
    protocol_version: Version
    profile: VersionRef
    timing: RunnerTiming


type BenchState = Literal["INITIALIZING", "SELF_TEST", "READY", "BUSY", "RECOVERING", "FAULTED"]


class InstrumentHealth(Contract):
    instrument: Text
    driver: Text
    driver_version: Text
    channels: tuple[Text, ...]
    status: Literal["AVAILABLE", "MISSING", "AMBIGUOUS", "FAILED"]


class Heartbeat(Document):
    runner_version: Text
    supported_schemas: Versions
    supported_protocols: Versions
    profile: VersionRef
    state: BenchState
    instruments: tuple[InstrumentHealth, ...]
    self_test: Literal["PENDING", "PASSED", "FAILED"]
    run_id: UUID | None = None

    @model_validator(mode="after")
    def coherent_state(self) -> Self:
        if (self.state == "BUSY") != (self.run_id is not None):
            raise ValueError("Only a busy bench reports a current run")
        if len({item.instrument for item in self.instruments}) != len(self.instruments):
            raise ValueError("Duplicate instrument")
        if self.state == "READY" and (
            self.self_test != "PASSED" or not any(i.status == "AVAILABLE" for i in self.instruments)
        ):
            raise ValueError(
                "A ready bench must have passed self-test and have available instruments"
            )
        return self


class MonitorInstrument(Contract):
    instrument: Text
    driver: Literal["jlink", "usb_uart", "rpi_gpio"]
    presence: Literal["DETECTED", "MISSING", "AMBIGUOUS", "INACCESSIBLE", "UNKNOWN"]


class MonitorHeartbeat(Document):
    runner_version: Text
    supported_schemas: Versions
    supported_protocols: Versions
    profile: VersionRef
    state: Literal["INITIALIZING"]
    self_test: Literal["PENDING"]
    instruments: tuple[MonitorInstrument, ...]

    @model_validator(mode="after")
    def unique_instruments(self) -> Self:
        if len({i.instrument for i in self.instruments}) != len(self.instruments):
            raise ValueError("Duplicate instrument")
        return self


class HeartbeatAck(Document):
    profile: VersionRef
    protocol_version: Version
    timing: RunnerTiming
    action: Literal["CONTINUE", "SELF_TEST", "RELOAD_PROFILE", "MAINTENANCE", "STOP"]


class Claim(Document):
    request_id: UUID
    available_instruments: Annotated[tuple[Text, ...], Field(min_length=1)]

    @model_validator(mode="after")
    def unique_instruments(self) -> Self:
        if len(set(self.available_instruments)) != len(self.available_instruments):
            raise ValueError("Duplicate instrument")
        return self


class Lease(Document):
    run_id: UUID
    lease_id: UUID
    server_time: AwareDatetime
    expires_at: AwareDatetime

    @model_validator(mode="after")
    def positive_interval(self) -> Self:
        if self.expires_at <= self.server_time:
            raise ValueError("Lease has no remaining time")
        return self

    def local_deadline_ns(self, sent_ns: int) -> int:
        """Conservative local bound, anchored to the start of this HTTP request."""
        delta = self.expires_at - self.server_time
        return (
            sent_ns + ((delta.days * 86400 + delta.seconds) * 1_000_000 + delta.microseconds) * 1000
        )


class Assignment(Document):
    request_id: UUID
    run: Run
    lease: Lease
    profile: VersionRef
    scenario: VersionRef
    firmware: Artifact

    @model_validator(mode="after")
    def matching_lease(self) -> Self:
        if self.lease.run_id != self.run.id:
            raise ValueError("Lease belongs to another run")
        if self.run.status != RunStatus.ASSIGNED or self.run.assigned_at > self.lease.server_time:
            raise ValueError("Invalid assignment status or time")
        if not self.firmware.size_bytes:
            raise ValueError("Empty firmware")
        return self


class LeaseRequest(Document):
    lease_id: UUID


class Renewal(LeaseRequest):
    request_id: UUID


type ActiveStage = Literal["ASSIGNED", "PREPARING", "FLASHING", "EXECUTING", "UPLOADING"]


class Progress(LeaseRequest):
    sequence: PositiveCount
    status: Literal["PREPARING", "FLASHING", "EXECUTING", "UPLOADING"]
    test: Text | None = None
    iteration: PositiveCount | None = None

    @model_validator(mode="after")
    def valid_location(self) -> Self:
        if self.test is not None and self.status != "EXECUTING":
            raise ValueError("Only executing runs have a current test")
        if self.iteration is not None and self.test is None:
            raise ValueError("Iteration requires test")
        return self


class RunFailure(LeaseRequest):
    stage: ActiveStage
    code: Literal[
        "DEVICE_UNAVAILABLE",
        "SELF_TEST_FAILED",
        "INVALID_FILE",
        "FLASH_FAILED",
        "EXECUTION_FAILED",
        "UPLOAD_FAILED",
        "WORKER_EXITED",
        "RUNNER_RESTARTED",
        "RECOVERY_FAILED",
    ]
    instrument: Text | None = None


class MissingParts(Contract):
    object_id: UUID
    indices: Annotated[tuple[Count, ...], Field(min_length=1)]

    @model_validator(mode="after")
    def ordered_indices(self) -> Self:
        if self.indices != tuple(sorted(set(self.indices))):
            raise ValueError("Missing indices must be unique and ascending")
        return self


class UploadPlan(Document):
    run_id: UUID
    manifest_sha256: Sha256
    block_size_bytes: PositiveCount
    missing: tuple[MissingParts, ...]

    @model_validator(mode="after")
    def unique_objects(self) -> Self:
        if len({item.object_id for item in self.missing}) != len(self.missing):
            raise ValueError("Duplicate object")
        return self


class Completion(LeaseRequest):
    manifest_sha256: Sha256


class Receipt(Document):
    run_id: UUID
    manifest_sha256: Sha256
    accepted_at: AwareDatetime


class RunSnapshot(Document):
    run: Run
    lease: Lease | None = None
    receipt: Receipt | None = None
    last_sequence: Count

    @model_validator(mode="after")
    def consistent_state(self) -> Self:
        terminal = self.run.status in (
            RunStatus.COMPLETED,
            RunStatus.EXPIRED,
            RunStatus.FAILED,
            RunStatus.CANCELLED,
        )
        if terminal != (self.lease is None) or (self.lease and self.lease.run_id != self.run.id):
            raise ValueError("An active run requires its own lease")
        if (self.run.status == RunStatus.COMPLETED) != (self.receipt is not None) or (
            self.receipt and self.receipt.run_id != self.run.id
        ):
            raise ValueError("Only completed runs carry a matching receipt")
        return self


class Reason(Document):
    reason: Text


class ManualGrade(Reason, Grade):
    expected_revision: Count


class Recalculation(Document):
    attempt_ids: Annotated[tuple[UUID, ...], Field(min_length=1)]
    rubric_version_id: UUID


class Confirmation(Document):
    evaluation_ids: Annotated[tuple[UUID, ...], Field(min_length=1)]


class Operation(Document):
    id: UUID
    status: Literal["PENDING", "RUNNING", "SUCCEEDED", "FAILED"]
    processed: Count
    total: Count
    errors: tuple[ApiError, ...] = ()

    @model_validator(mode="after")
    def valid_progress(self) -> Self:
        if self.processed > self.total:
            raise ValueError("Processed count exceeds total")
        return self
