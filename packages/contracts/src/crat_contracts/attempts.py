"""Published assessment inputs, LMS submissions and attempt state."""

from decimal import Decimal
from enum import StrEnum
from typing import Self
from uuid import UUID

from pydantic import AwareDatetime, model_validator

from .common import Amount, Artifact, Contract, Count, Document, PositiveCount, Sha256, Text


class VersionRef(Contract):
    id: UUID
    version: PositiveCount
    sha256: Sha256


class AnalysisVersion(Contract):
    function: Text
    version: Text


class CheckVersion(Document):
    id: UUID
    version: PositiveCount
    sha256: Sha256
    published_at: AwareDatetime
    scenario: VersionRef
    rubric: VersionRef
    hardware_requirements: VersionRef
    analysis: tuple[AnalysisVersion, ...]

    @model_validator(mode="after")
    def unique_algorithms(self) -> Self:
        if len({item.function for item in self.analysis}) != len(self.analysis):
            raise ValueError("Duplicate analysis function")
        return self


class AttemptStatus(StrEnum):
    RECEIVED = "RECEIVED"
    VALIDATING = "VALIDATING"
    QUEUED = "QUEUED"
    RUNNING = "RUNNING"
    EVALUATING = "EVALUATING"
    COMPLETED = "COMPLETED"
    REJECTED = "REJECTED"
    TECHNICAL_ERROR = "TECHNICAL_ERROR"
    INCONCLUSIVE = "INCONCLUSIVE"
    CONFIGURATION_ERROR = "CONFIGURATION_ERROR"


class GradeScale(Contract):
    maximum: Amount

    @model_validator(mode="after")
    def positive_maximum(self) -> Self:
        if Decimal(self.maximum) <= 0:
            raise ValueError("The grade maximum must be positive")
        return self


class Grade(Contract):
    value: Amount
    scale: GradeScale

    @model_validator(mode="after")
    def within_scale(self) -> Self:
        if Decimal(self.value) > Decimal(self.scale.maximum):
            raise ValueError("Grade exceeds scale")
        return self


class GradeRevision(Grade):
    revision: PositiveCount


class Submission(Document):
    """Metadata submitted by Moodle. The LMS instance comes from authentication."""

    course_id: Text
    assignment_id: Text
    student_id: Text
    external_attempt_id: Text
    attempt_number: Count
    submitted_at: AwareDatetime
    check_version_id: UUID
    scale: GradeScale
    firmware: Artifact


class AttemptSummary(Document):
    id: UUID
    status: AttemptStatus
    grade: GradeRevision | None = None

    @model_validator(mode="after")
    def grade_only_after_completion(self) -> Self:
        if self.grade is not None and self.status != AttemptStatus.COMPLETED:
            raise ValueError("Only completed attempts can have a grade")
        return self


class Attempt(AttemptSummary):
    lms_instance_id: UUID
    submission: Submission
