"""Exactly one origin per run. Lease credentials are never part of a Run."""

from enum import StrEnum
from typing import Annotated, Literal
from uuid import UUID

from pydantic import AwareDatetime, Field

from .attempts import VersionRef
from .common import Contract, Document, PositiveCount, Text


class RunStatus(StrEnum):
    ASSIGNED = "ASSIGNED"
    PREPARING = "PREPARING"
    FLASHING = "FLASHING"
    EXECUTING = "EXECUTING"
    UPLOADING = "UPLOADING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    EXPIRED = "EXPIRED"
    CANCELLED = "CANCELLED"


class StudentOrigin(Contract):
    type: Literal["STUDENT"]
    attempt_id: UUID


class TestOrigin(Contract):
    type: Literal["TEST"]
    request_id: UUID


class DiagnosticOrigin(Contract):
    type: Literal["DIAGNOSTIC"]
    procedure_id: UUID


class Run(Document):
    id: UUID
    number: PositiveCount
    origin: Annotated[StudentOrigin | TestOrigin | DiagnosticOrigin, Field(discriminator="type")]
    bench_id: UUID
    status: RunStatus
    assigned_at: AwareDatetime


class InstrumentUse(Contract):
    instrument: Text
    driver: Text
    driver_version: Text
    firmware_version: Text | None = None
    channels: tuple[Text, ...]


class RunHardware(Contract):
    profile: VersionRef
    runner_version: Text
    instruments: Annotated[tuple[InstrumentUse, ...], Field(min_length=1)]
