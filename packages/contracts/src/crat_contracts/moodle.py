"""Server-to-server Moodle contract. The authenticated principal supplies the LMS instance."""

from decimal import Decimal
from typing import Literal, Self
from uuid import UUID

from pydantic import Field, model_validator

from .attempts import (
    AttemptStatus,
    AttemptSummary,
    Grade,
    GradeRevision,
    GradeScale,
    Submission,
    VersionRef,
)
from .common import Amount, Contract, Count, Document, PositiveCount, Text


class TeacherCode(Document):
    teacher_id: Text
    code: Text = Field(repr=False, json_schema_extra={"writeOnly": True})


class TeacherLink(Document):
    id: UUID
    teacher_id: Text


class AssignmentKey(Contract):
    course_id: Text
    assignment_id: Text


class CourseAccess(AssignmentKey, Document):
    teacher_id: Text
    link_id: UUID


class AccessRevocation(Document):
    teacher_id: Text | None


class GradeApproval(Document):
    access: CourseAccess
    attempt_id: UUID
    conflict_id: UUID
    expected_revision: PositiveCount
    grade: Grade


type GradeAction = Literal["rescale_auto", "accept_moodle", "manual"]


class ResolutionApproval(GradeApproval):
    action: GradeAction


class AccessReceipt(Document):
    action: Literal["revoked", "approved"]


class CheckOption(Contract):
    laboratory_id: UUID
    laboratory: Text
    check_id: UUID
    name: Text
    version: VersionRef
    target: Text
    compatible: Count
    available: Count

    @model_validator(mode="after")
    def capacity(self) -> Self:
        if self.available > self.compatible:
            raise ValueError("Available count exceeds compatible benches")
        return self


class CheckCatalog(Document):
    items: tuple[CheckOption, ...]


class BindingRequest(CourseAccess):
    request_id: UUID
    previous_id: UUID | None
    check_version_id: UUID


class AssignmentBinding(AssignmentKey, Document):
    id: UUID
    check_version_id: UUID


class MoodleSubmission(Submission):
    binding_id: UUID


class AttemptAddress(AssignmentKey):
    student_id: Text
    external_attempt_id: Text
    attempt_number: Count

    @classmethod
    def from_submission(cls, submission: Submission) -> Self:
        return cls.model_validate(submission, from_attributes=True)


class LmsAttempt(AttemptSummary):
    address: AttemptAddress
    check_version_id: UUID
    feedback: Text | None = None
    current_test: Text | None = None
    iteration: PositiveCount | None = None
    resolution_id: UUID | None = None

    @model_validator(mode="after")
    def progress_and_grade(self) -> Self:
        if self.current_test is not None and self.status != AttemptStatus.RUNNING:
            raise ValueError("Only running attempts report progress")
        if self.iteration is not None and self.current_test is None:
            raise ValueError("Iteration without a visible test")
        if (self.grade is not None) != (self.status == AttemptStatus.COMPLETED):
            raise ValueError("A completed attempt has exactly one grade")
        if self.resolution_id and not self.grade:
            raise ValueError("A conflict decision requires a grade")
        return self


class PublicCriterion(Contract):
    name: Text
    earned: Amount
    maximum: Amount
    expected: Text | None = None
    actual: Text | None = None
    explanation: Text | None = None

    @model_validator(mode="after")
    def points(self) -> Self:
        if Decimal(self.earned) > Decimal(self.maximum):
            raise ValueError("Points exceed maximum")
        return self


class PublicDetail(Contract):
    name: Text
    kind: Literal["measurement", "chart", "timing"]
    value: Text


class StudentReport(Document):
    attempt_id: UUID
    revision: PositiveCount
    mode: Literal["minimal", "educational", "extended"] = "educational"
    criteria: tuple[PublicCriterion, ...] = ()
    details: tuple[PublicDetail, ...] = ()

    @model_validator(mode="after")
    def visibility(self) -> Self:
        if self.mode == "minimal" and self.criteria or self.mode != "extended" and self.details:
            raise ValueError("Report exceeds visibility mode")
        return self


class GradeAcknowledgement(Document):
    address: AttemptAddress
    grade: GradeRevision


class GradeConflict(GradeAcknowledgement):
    reason: Literal["manual_change", "scale_changed"]
    current_scale: GradeScale
    observed: Grade | None

    @model_validator(mode="after")
    def check_scale(self) -> Self:
        changed = Decimal(self.current_scale.maximum) != Decimal(self.grade.scale.maximum)
        if changed != (self.reason == "scale_changed"):
            raise ValueError("Wrong conflict reason for current scale")
        return self


class ConflictObservation(GradeConflict):
    previous_conflict_id: UUID


class DeliveryState(Document):
    attempt_id: UUID
    current_revision: PositiveCount
    acknowledged_revision: Count
    conflict_id: UUID | None = None

    @model_validator(mode="after")
    def ordered(self) -> Self:
        if self.acknowledged_revision > self.current_revision:
            raise ValueError("Acknowledgement ahead of the current grade")
        return self
