"""K7. Versioned local messages. No server credentials, lease IDs or caller-defined paths."""

from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import Field, model_validator

from .attempts import VersionRef
from .bundle import JournalBinding
from .common import Contract, Document, PositiveCount, Sha256, Text

FRAME_LIMIT = 64 * 1024
SOURCE_LIMIT = 1024 * 1024
type SourceSize = Annotated[int, Field(strict=True, gt=0, le=SOURCE_LIMIT)]
type StopReason = Literal["cancelled", "lease_expired", "timeout", "flash_denied", "protocol_error"]


class Prepare(Contract):
    kind: Literal["prepare"]
    scenario: VersionRef
    scenario_bytes: SourceSize
    profile: VersionRef
    profile_bytes: SourceSize
    firmware_sha256: Sha256
    firmware_bytes: PositiveCount
    bindings: Annotated[tuple[JournalBinding, ...], Field(min_length=1)]
    max_result_bytes: PositiveCount

    @model_validator(mode="after")
    def unique(self) -> Self:
        if len(set(self.bindings)) != len(self.bindings):
            raise ValueError("Duplicate hardware binding")
        return self


class Permit(Contract):
    kind: Literal["flash", "continue"]
    reply_to: PositiveCount
    deadline_ns: Annotated[int, Field(strict=True, gt=0, le=2**63 - 1)]


class Cancel(Contract):
    kind: Literal["cancel"]
    reason: StopReason


class WorkerCommand(Document):
    run_id: UUID
    command: Annotated[Prepare | Permit | Cancel, Field(discriminator="kind")]


class Stage(Contract):
    kind: Literal["prepared", "executing"]


class Iteration(Contract):
    kind: Literal["iteration"]
    test: Text
    iteration: PositiveCount


class Finished(Contract):
    kind: Literal["finished"]
    manifest_bytes: PositiveCount
    manifest_sha256: Sha256


class Failed(Contract):
    kind: Literal["failed"]
    code: Literal["invalid_resource", "protocol_error", "execution_failed", "result_limit"]


class Cancelled(Contract):
    kind: Literal["cancelled"]
    reason: StopReason


class WorkerEvent(Document):
    run_id: UUID
    sequence: PositiveCount
    event: Annotated[Stage | Iteration | Finished | Failed | Cancelled, Field(discriminator="kind")]


def encode(message: WorkerCommand | WorkerEvent) -> bytes:
    data = message.model_dump_json().encode("utf-8") + b"\n"
    if len(data) > FRAME_LIMIT:
        raise ValueError("IPC frame too large")
    return data


def decode[T: (WorkerCommand, WorkerEvent)](model: type[T], data: bytes) -> T:
    if len(data) > FRAME_LIMIT or not data.endswith(b"\n") or b"\n" in data[:-1]:
        raise ValueError("Invalid IPC frame")
    return model.model_validate_json(data, strict=True)
