"""Internal PostgreSQL messages shared by API, Worker and Scheduler (K6)."""

from datetime import UTC
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import AwareDatetime, Field, model_validator

from .api import Receipt
from .common import Contract, Count, Document, PositiveCount, Text


class PrimaryEvaluation(Contract):
    kind: Literal["evaluate"]
    receipt: Receipt
    attempt_id: UUID
    check_version_id: UUID
    engine_version: Text

    @property
    def key(self) -> str:
        # Even another manifest or a newer engine must not fork this evaluation.
        return f"{self.kind}:{self.receipt.run_id}"


class GradeDelivery(Contract):
    kind: Literal["deliver_grade"]
    attempt_id: UUID
    revision: PositiveCount

    @property
    def key(self) -> str:
        return f"{self.kind}:{self.attempt_id}:{self.revision}"


class StaffOperation(Contract):
    kind: Literal["preview", "confirm", "export"]
    operation_id: UUID

    @property
    def key(self) -> str:
        return f"{self.kind}:{self.operation_id}"


type PeriodicKind = Literal["expire_runs", "cleanup"]


class Maintenance(Contract):
    kind: PeriodicKind
    slot: AwareDatetime

    @property
    def key(self) -> str:
        return f"{self.kind}:{self.slot.astimezone(UTC).isoformat()}"


class JobRequest(Document):
    payload: Annotated[
        PrimaryEvaluation | GradeDelivery | StaffOperation | Maintenance,
        Field(discriminator="kind"),
    ]


type JobStatus = Literal["PENDING", "RUNNING", "RETRY_WAIT", "SUCCEEDED", "FAILED"]
type JobError = Literal[
    "lease_expired",
    "storage_unavailable",
    "service_unavailable",
    "worker_error",
    "invalid_configuration",
    "invalid_input",
    "revision_conflict",
    "forbidden",
]


RETRYABLE: frozenset[JobError] = frozenset(
    {"lease_expired", "storage_unavailable", "service_unavailable", "worker_error"}
)


class JobSnapshot(Document):
    id: UUID
    request: JobRequest
    job_key: Text
    status: JobStatus
    generation: PositiveCount
    tries: Count
    max_tries: Annotated[int, Field(strict=True, ge=1, le=20)]
    available_at: AwareDatetime
    worker_id: UUID | None
    token: UUID | None = Field(repr=False)
    expires_at: AwareDatetime | None
    last_error: JobError | None

    @model_validator(mode="after")
    def consistent(self) -> Self:
        if self.job_key != self.request.payload.key:
            raise ValueError("Job key differs from immutable input")
        for value in (self.worker_id, self.token, self.expires_at):
            if (self.status == "RUNNING") != (value is not None):
                raise ValueError("Only running jobs have an owner, token and deadline")
        if self.tries > self.max_tries or (self.tries == 0) != (self.status == "PENDING"):
            raise ValueError("Invalid number of processing attempts")
        if self.status == "RETRY_WAIT" and self.tries == self.max_tries:
            raise ValueError("Retry budget exhausted")
        if self.status in ("RETRY_WAIT", "FAILED") and not self.last_error:
            raise ValueError("Missing failure code")
        if (
            self.status in ("RETRY_WAIT", "RUNNING")
            and self.last_error
            and self.last_error not in RETRYABLE
        ):
            raise ValueError("A permanent error cannot be retried automatically")
        if self.status in ("PENDING", "SUCCEEDED") and self.last_error:
            raise ValueError("Unexpected failure code")
        return self
