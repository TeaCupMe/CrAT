"""Executable K4 contract. In-memory identities, immutable deliveries and revision receipts."""

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from hashlib import sha256
from uuid import UUID, uuid4

from crat_contracts import moodle as m
from crat_contracts.attempts import AttemptStatus, GradeRevision

from .rest import ApiProblem

type Key = tuple[UUID, str, str, str]
type Permissions = Callable[[UUID, UUID, m.CourseAccess], tuple[m.CheckOption, ...]]


@dataclass(frozen=True)
class Approval:
    grade: GradeRevision
    report: m.StudentReport
    feedback: str | None
    resolution_id: UUID | None


@dataclass
class Delivery:
    instance: UUID
    id: UUID
    submission: m.MoodleSubmission
    firmware: bytes = field(repr=False)
    approvals: list[Approval] = field(default_factory=list[Approval])
    acknowledged: int = 0
    blocked: UUID | None = None
    conflicts: dict[UUID, m.GradeConflict] = field(default_factory=dict[UUID, m.GradeConflict])

    @property
    def address(self) -> m.AttemptAddress:
        return m.AttemptAddress.from_submission(self.submission)

    def view(self) -> m.LmsAttempt:
        current = self.approvals[-1] if self.approvals else None
        return m.LmsAttempt(
            schema_version="1.0",
            id=self.id,
            address=self.address,
            check_version_id=self.submission.check_version_id,
            status=AttemptStatus.COMPLETED if current else AttemptStatus.RECEIVED,
            grade=current.grade if current else None,
            feedback=current.feedback if current else None,
            resolution_id=current.resolution_id if current else None,
        )

    def approve(
        self,
        grade: GradeRevision,
        report: m.StudentReport,
        feedback: str | None = None,
        *,
        resolution_id: UUID | None = None,
    ) -> None:
        """Internal handoff of a staff-authorized decision, never a Moodle write endpoint."""
        if (
            grade.revision != len(self.approvals) + 1
            or report.revision != grade.revision
            or report.attempt_id != self.id
        ):
            raise ApiProblem(409, "revision_conflict")
        if resolution_id != self.blocked:
            raise ApiProblem(409, "delivery_blocked")
        scale = self.submission.scale if not self.approvals else self.approvals[-1].grade.scale
        if self.blocked:
            scale = self.conflicts[self.blocked].current_scale
        if Decimal(grade.scale.maximum) != Decimal(scale.maximum):
            raise ApiProblem(409, "scale_mismatch")
        self.approvals.append(Approval(grade, report, feedback, resolution_id))
        self.blocked = None

    def state(self) -> m.DeliveryState:
        return m.DeliveryState(
            schema_version="1.0",
            attempt_id=self.id,
            current_revision=len(self.approvals),
            acknowledged_revision=self.acknowledged,
            conflict_id=self.blocked,
        )

    def _check(self, request: m.GradeAcknowledgement) -> None:
        if request.address != self.address:
            raise ApiProblem(404, "not_found")
        rev = request.grade.revision
        if rev > len(self.approvals) or request.grade != self.approvals[rev - 1].grade:
            raise ApiProblem(409, "revision_conflict")

    def acknowledge(self, request: m.GradeAcknowledgement) -> m.DeliveryState:
        self._check(request)
        if request.grade.revision > self.acknowledged:
            if self.blocked:
                raise ApiProblem(409, "delivery_blocked")
            self.acknowledged = request.grade.revision
        return self.state()

    def conflict(self, request: m.GradeConflict) -> m.DeliveryState:
        self._check(request)
        if self.blocked and self.conflicts[self.blocked] == request:
            return self.state()
        if request.grade.revision != len(self.approvals) or request in self.conflicts.values():
            raise ApiProblem(409, "revision_conflict")
        self.blocked = uuid4()
        self.conflicts[self.blocked] = request
        return self.state()


class MoodleProtocol:
    """Methods receive the trusted instance UUID from K1, never from a request body."""

    def __init__(self, permissions: Permissions):
        self.permissions = permissions
        self.codes: dict[bytes, tuple[UUID, UUID, datetime]] = {}
        self.links: dict[tuple[UUID, str], tuple[m.TeacherLink, UUID]] = {}
        self.bindings: dict[tuple[UUID, UUID], m.AssignmentBinding] = {}
        self.active: dict[tuple[UUID, str], UUID] = {}
        self.requests: dict[tuple[UUID, UUID], tuple[m.BindingRequest, m.AssignmentBinding]] = {}
        self.keys: dict[Key, UUID] = {}
        self.attempts: dict[UUID, Delivery] = {}
        self.conflicts: list[tuple[Key, m.MoodleSubmission]] = []

    def issue(self, instance: UUID, staff: UUID, code: str, expires: datetime) -> None:
        self.codes[sha256(code.encode()).digest()] = (instance, staff, expires)

    def link(self, instance: UUID, request: m.TeacherCode, now: datetime) -> m.TeacherLink:
        digest = sha256(request.code.encode()).digest()
        issued = self.codes.get(digest)
        if not issued or issued[0] != instance or now >= issued[2]:
            raise ApiProblem(401, "invalid_link_code")
        key = (instance, request.teacher_id)
        existing = self.links.get(key)
        if existing and existing[1] != issued[1]:
            raise ApiProblem(409, "link_conflict")
        del self.codes[digest]
        if existing:
            return existing[0]
        link = m.TeacherLink(schema_version="1.0", id=uuid4(), teacher_id=request.teacher_id)
        self.links[key] = (link, issued[1])
        return link

    def catalog(self, instance: UUID, access: m.CourseAccess) -> m.CheckCatalog:
        link = self.links.get((instance, access.teacher_id))
        if not link or link[0].id != access.link_id:
            raise ApiProblem(403, "forbidden")
        return m.CheckCatalog(
            schema_version="1.0", items=self.permissions(instance, link[1], access)
        )

    def bind(self, instance: UUID, request: m.BindingRequest) -> m.AssignmentBinding:
        options = self.catalog(instance, request).items
        if not any(item.version.id == request.check_version_id for item in options):
            raise ApiProblem(403, "forbidden")
        key = (instance, request.request_id)
        previous = self.requests.get(key)
        if previous:
            if previous[0] != request:
                raise ApiProblem(409, "request_conflict")
            return previous[1]
        target = instance, request.assignment_id
        current = self.active.get(target)
        if current != request.previous_id or (
            current and self.bindings[instance, current].course_id != request.course_id
        ):
            raise ApiProblem(409, "binding_conflict")
        result = m.AssignmentBinding(
            schema_version="1.0",
            id=uuid4(),
            course_id=request.course_id,
            assignment_id=request.assignment_id,
            check_version_id=request.check_version_id,
        )
        self.requests[key] = (request, result)
        self.bindings[instance, result.id] = result
        self.active[target] = result.id
        return result

    def submit(self, instance: UUID, request: m.MoodleSubmission, firmware: bytes) -> m.LmsAttempt:
        file = request.firmware
        if (
            not firmware
            or file.size_bytes != len(firmware)
            or file.sha256 != sha256(firmware).hexdigest()
        ):
            raise ApiProblem(422, "checksum_mismatch")
        key = instance, request.assignment_id, request.student_id, request.external_attempt_id
        if key in self.keys:
            original = self.attempts[self.keys[key]]
            if original.submission != request:
                self.conflicts.append((key, request))
                raise ApiProblem(409, "submission_conflict")
            return original.view()
        binding = self.bindings.get((instance, request.binding_id))
        if (
            not binding
            or binding.course_id != request.course_id
            or binding.assignment_id != request.assignment_id
            or binding.check_version_id != request.check_version_id
        ):
            raise ApiProblem(409, "binding_mismatch")
        attempt = Delivery(instance, uuid4(), request, firmware)
        self.attempts[attempt.id] = attempt
        self.keys[key] = attempt.id
        return attempt.view()

    def lookup(self, instance: UUID, id: UUID) -> Delivery:
        attempt = self.attempts.get(id)
        if not attempt or attempt.instance != instance:
            raise ApiProblem(404, "not_found")
        return attempt

    def read(
        self, instance: UUID, id: UUID, *, course_id: str, assignment_id: str, student_id: str
    ) -> m.LmsAttempt:
        attempt = self.lookup(instance, id)
        address = attempt.address
        if (course_id, assignment_id, student_id) != (
            address.course_id,
            address.assignment_id,
            address.student_id,
        ):
            raise ApiProblem(404, "not_found")
        return attempt.view()

    def report(
        self, instance: UUID, id: UUID, *, course_id: str, assignment_id: str, student_id: str
    ) -> m.StudentReport:
        attempt = self.read(
            instance, id, course_id=course_id, assignment_id=assignment_id, student_id=student_id
        )
        if not attempt.grade:
            raise ApiProblem(404, "not_found")
        return self.attempts[id].approvals[-1].report
