"""K5. Staff projections exclude credentials, private firmware and raw runner records."""

from decimal import Decimal
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import AwareDatetime, Field, StrictBool, model_validator

from .api import InstrumentHealth, MonitorInstrument
from .attempts import AttemptStatus, AttemptSummary, Grade, GradeRevision, GradeScale, VersionRef
from .common import Amount, Artifact, Contract, Count, Document, PositiveCount, Sha256, Text
from .hardware import HardwareProfile
from .moodle import GradeAction
from .rest import Page
from .runs import RunStatus

type Role = Literal["teacher", "engineer", "admin"]
type Permission = Literal[
    "read_attempts",
    "grade",
    "manage_benches",
    "edit_scenarios",
    "edit_rubrics",
    "publish_checks",
    "test_run",
    "manage_members",
    "download_firmware",
    "read_logs",
]
type ContentKind = Literal[
    "scenario", "rubric", "check", "hardware_profile", "hardware_requirements"
]
type Visibility = Literal["PRIVATE", "LABORATORY", "GLOBAL"]
type ReportMode = Literal["minimal", "educational", "extended"]


class Login(Document):
    username: Text
    password: Text = Field(repr=False, json_schema_extra={"writeOnly": True})


class Identity(Contract):
    id: UUID
    name: Text
    can_create_laboratory: StrictBool


class StaffSession(Document):
    user: Identity | None
    csrf_token: Text = Field(repr=False)
    expires_at: AwareDatetime


class Laboratory(Document):
    id: UUID
    name: Text
    revision: PositiveCount
    roles: tuple[Role, ...]
    permissions: tuple[Permission, ...]


class LaboratoryPage(Page[Laboratory]):
    pass


class CreateLaboratory(Document):
    name: Text


class Revision(Document):
    expected_revision: PositiveCount


class RenameLaboratory(Revision):
    name: Text


class Member(Document):
    staff_id: UUID
    name: Text
    roles: tuple[Role, ...]
    revision: PositiveCount


class MemberPage(Page[Member]):
    pass


class SetRoles(Document):
    expected_revision: Count
    roles: tuple[Role, ...]
    reason: Text

    @model_validator(mode="after")
    def unique(self) -> Self:
        if len(set(self.roles)) != len(self.roles):
            raise ValueError("Duplicate role")
        return self


class CreateContent(Document):
    kind: ContentKind
    name: Text
    visibility: Visibility
    source_yaml: str


class ContentCard(Document):
    item_id: UUID
    kind: ContentKind
    name: Text
    visibility: Visibility
    revision: PositiveCount
    updated_at: AwareDatetime
    published: VersionRef | None
    editable: StrictBool


class ContentPage(Page[ContentCard]):
    pass


class ContentDraft(ContentCard):
    source_yaml: str


class SaveDraft(Revision):
    source_yaml: str


class Diagnostic(Contract):
    line: PositiveCount
    column: PositiveCount
    message: Text
    code: Text
    severity: Literal["error", "warning"]


class ValidationResult(Document):
    revision: PositiveCount
    diagnostics: tuple[Diagnostic, ...]
    compatible_benches: tuple[UUID, ...]


class PublishDraft(Revision):
    comment: str


class PublishedContent(Document):
    item_id: UUID
    kind: ContentKind
    reference: VersionRef
    source_yaml: Text
    published_at: AwareDatetime
    comment: str


class BenchConfig(Document):
    name: Text
    profile_version_id: UUID


class UpdateBench(BenchConfig, Revision):
    pass


class Bench(Document):
    id: UUID
    name: Text
    profile: VersionRef
    revision: PositiveCount
    state: Literal[
        "UNREGISTERED",
        "INITIALIZING",
        "SELF_TEST",
        "READY",
        "BUSY",
        "RECOVERING",
        "OFFLINE",
        "MAINTENANCE",
        "FAULTED",
    ]
    last_seen: AwareDatetime | None
    instruments: tuple[InstrumentHealth, ...]
    problem: Text | None = None


class BenchPage(Page[Bench]):
    pass


class FailureRecord(Contract):
    code: Text
    at: AwareDatetime


class FailureCounter(Contract):
    failures: Count
    quarantined: StrictBool
    last_failure: FailureRecord | None


class InstrumentCounter(FailureCounter):
    instrument: Text


type QueueState = Literal["QUEUED", "ACTIVE", "HISTORY"]
type Severity = Literal["WARNING", "CRITICAL"]


class QueueEntry(Contract):
    id: UUID
    origin: Literal["STUDENT", "TEST"]
    state: QueueState
    work_id: UUID
    binding_id: UUID | None
    bench_id: UUID | None
    run_status: RunStatus | None
    since: AwareDatetime
    compatible: Count | None
    available: Count | None
    reason: (
        Literal["NO_MATCH", "UNAVAILABLE", "READY", "PREVIOUS", "BACKOFF", "VIRTUAL_ONLY"] | None
    )


class QueuePage(Page[QueueEntry]):
    observed_at: AwareDatetime
    binding_ids: tuple[UUID, ...]


class StaffNotification(Document):
    id: UUID
    severity: Severity
    code: Literal["BENCH_FAULT", "INSTRUMENT_FAULT", "NO_CAPACITY", "LONG_WAIT"]
    bench_id: UUID | None
    instrument: Text | None
    work_id: UUID | None
    created_at: AwareDatetime
    read_at: AwareDatetime | None
    resolved_at: AwareDatetime | None


class NotificationPage(Page[StaffNotification]):
    unread_count: Count


class BenchMonitor(Document):
    bench_id: UUID
    name: Text
    profile: VersionRef
    revision: PositiveCount
    state: Literal["UNREGISTERED", "OFFLINE", "MAINTENANCE"]
    registered: StrictBool
    invitation_pending: StrictBool
    online: StrictBool
    last_seen: AwareDatetime | None
    instruments: tuple[MonitorInstrument, ...]


class BenchMonitorPage(Page[BenchMonitor]):
    pass


class BenchProfile(Document):
    bench_id: UUID
    reference: VersionRef
    profile: HardwareProfile
    drain_run_id: UUID | None


class BenchDrain(Revision):
    run_id: UUID
    reason: Annotated[Text, Field(max_length=1024)]


class BenchHealth(Document):
    bench_id: UUID
    failure_limit: PositiveCount
    failures: Count
    quarantined: StrictBool
    last_failure: FailureRecord | None
    instruments: tuple[InstrumentCounter, ...]


class RunBudget(Document):
    attempt_id: UUID
    flash_count: Count
    automatic_limit: PositiveCount
    assignment_losses: Count
    assignment_limit: PositiveCount
    extra_granted: StrictBool
    extra_consumed: StrictBool
    extra_assignment_losses: Count | None
    can_request_extra: StrictBool
    reason_code: Literal["already_granted", "invalid_status", "not_virtual"] | None


class BenchCommand(Revision):
    action: Literal["self_test", "maintenance", "recover", "resume"]
    reason: Text


class MoodleIntegration(Document):
    id: UUID
    name: Text
    linked: StrictBool


class IntegrationPage(Page[MoodleIntegration]):
    pass


class LinkCode(Document):
    code: Text = Field(repr=False)
    expires_at: AwareDatetime


class RegistrationToken(Document):
    token: Text = Field(repr=False)
    expires_at: AwareDatetime


class TestLaunch(Document):
    bench_id: UUID | None = None
    profile_version_id: UUID | None = None
    rubric_version_id: UUID | None = None
    firmware: Artifact
    scenario_version_id: UUID | None = None
    draft_item_id: UUID | None = None
    draft_revision: PositiveCount | None = None

    @model_validator(mode="after")
    def select_one(self) -> Self:
        if (self.bench_id is None) == (self.profile_version_id is None):
            raise ValueError("Select a bench or a hardware profile version")
        if (self.draft_item_id is None) != (self.draft_revision is None) or (
            self.scenario_version_id is None
        ) == (self.draft_item_id is None):
            raise ValueError("Select one version or one exact draft revision")
        if not self.firmware.size_bytes:
            raise ValueError("Empty firmware")
        return self


class MeasurementMetric(Contract):
    id: Text
    quantity: Text
    unit: Text | None
    value: str | StrictBool | None
    uncertainty_ns: Count | None
    status: Literal["ok", "timeout", "skipped", "uncertain", "technical_error"]


class MeasurementLimit(Contract):
    criterion_id: Text | None
    metric_id: Text
    quantity: Text
    origin_ns: Count
    min_ns: Count | None
    max_ns: Count | None
    min_inclusive: StrictBool
    max_inclusive: StrictBool


class MeasurementFragment(Contract):
    id: UUID
    test: Text
    iteration: Count
    measurement: Text
    start_ns: Count
    end_ns: Count
    clock: Text
    channels: tuple[Text, ...]
    criteria_ids: tuple[Text, ...]
    metrics: tuple[MeasurementMetric, ...]
    limits: tuple[MeasurementLimit, ...]


type RetentionReason = Literal[
    "protected",
    "in_progress",
    "manual",
    "dispute",
    "delivery_pending",
    "recalculating",
    "no_course_end",
    "not_final",
    "unverified",
]
type RetentionKind = Literal["firmware", "measurements", "diagnostics"]


class RetentionItem(Contract):
    kind: RetentionKind
    run_id: UUID | None
    expires_at: AwareDatetime | None
    deleted_at: AwareDatetime | None
    reason_code: RetentionReason | None


class RetentionView(Document):
    lab_id: UUID
    attempt_id: UUID | None
    test_id: UUID | None
    revision: PositiveCount
    protected: StrictBool
    can_protect: StrictBool
    can_recalculate: StrictBool
    enabled: StrictBool
    artifacts: tuple[RetentionItem, ...]


class RetentionChange(Revision):
    protected: StrictBool
    reason: Annotated[Text, Field(max_length=1024)]


class EvidenceRun(Contract):
    run_id: UUID
    mode: Literal["demo", "virtual", "physical"]
    profile: VersionRef | None
    runner_version: Text | None
    manifest_sha256: Sha256 | None
    accepted_at: AwareDatetime | None


class AttemptEvidence(Document):
    attempt_id: UUID
    run_id: UUID | None
    evaluation_id: UUID | None
    runs: tuple[EvidenceRun, ...]


class MeasurementIndex(Document):
    attempt_id: UUID | None
    test_id: UUID | None
    run_id: UUID
    evaluation_id: UUID | None
    scenario_sha256: Sha256
    available: StrictBool
    reason: Text | None
    fragments: tuple[MeasurementFragment, ...]


class MeasurementEdge(Contract):
    at_ns: Count
    value: StrictBool


class MeasurementChannel(Contract):
    name: Text
    initial: StrictBool
    edges: tuple[MeasurementEdge, ...]


class MeasurementUart(Contract):
    at_ns: Count
    direction: Literal["tx", "rx"]
    hex: Annotated[str, Field(pattern=r"^([a-f0-9]{2})+$")]


class MeasurementPage(Document):
    attempt_id: UUID | None
    test_id: UUID | None
    run_id: UUID
    fragment_id: UUID
    clock: Text
    start_ns: Count
    end_ns: Count
    channels: tuple[MeasurementChannel, ...]
    uart: tuple[MeasurementUart, ...]
    next_cursor: Text | None


class AssignmentCard(Document):
    id: UUID
    name: Text
    course: Text
    check: VersionRef
    report_mode: ReportMode
    revision: PositiveCount


class AssignmentPage(Page[AssignmentCard]):
    pass


class ReportPolicy(Revision):
    mode: ReportMode
    visible_criteria: tuple[Text, ...]
    visible_details: tuple[Text, ...]

    @model_validator(mode="after")
    def visibility(self) -> Self:
        if (
            self.mode == "minimal"
            and self.visible_criteria
            or self.mode != "extended"
            and self.visible_details
        ):
            raise ValueError("Policy exceeds report mode")
        return self


class ReportCriterion(Contract):
    id: Text
    name: Text


class ReportTiming(Contract):
    id: Text
    name: Text
    criterion_ids: tuple[Text, ...]


class AssignmentReportPolicy(Document):
    effective_from: AwareDatetime | None
    policy: ReportPolicy
    criteria: tuple[ReportCriterion, ...]
    details: tuple[ReportTiming, ...]


class AttemptRow(AttemptSummary):
    assignment_id: UUID
    student: Text
    group: Text
    attempt_number: Count
    submitted_at: AwareDatetime
    check_version_id: UUID
    bench_name: Text | None = None
    current_test: Text | None = None
    problem: Text | None = None

    @model_validator(mode="after")
    def result(self) -> Self:
        if (self.status == AttemptStatus.COMPLETED) != (self.grade is not None):
            raise ValueError("A completed attempt requires one grade")
        if self.current_test and self.status != AttemptStatus.RUNNING:
            raise ValueError("Progress outside a run")
        return self


class AttemptPage(Page[AttemptRow]):
    pass


class CriterionScore(Contract):
    id: Text
    name: Text
    earned: Amount
    maximum: Amount
    explanation: Text
    visible: StrictBool

    @model_validator(mode="after")
    def points(self) -> Self:
        if Decimal(self.earned) > Decimal(self.maximum):
            raise ValueError("Score exceeds maximum")
        return self


class TestScore(Document):
    test_id: UUID
    rubric: VersionRef | None
    engine_version: Text
    status: Literal[
        "NO_RUBRIC", "COMPLETED", "INCONCLUSIVE", "TECHNICAL_ERROR", "CONFIGURATION_ERROR"
    ]
    grade: Grade | None
    criteria: tuple[CriterionScore, ...]

    @model_validator(mode="after")
    def preview_only(self) -> Self:
        if (self.status == "NO_RUBRIC") != (self.rubric is None):
            raise ValueError("Inconsistent test rubric")
        if (self.status == "COMPLETED") != (self.grade is not None):
            raise ValueError("Only a successful calculation has a grade")
        if (self.status == "COMPLETED") != bool(self.criteria):
            raise ValueError("Only a successful calculation has criteria")
        if any(c.visible for c in self.criteria):
            raise ValueError("Test results cannot be published to students")
        if len({c.id for c in self.criteria}) != len(self.criteria):
            raise ValueError("Duplicate criterion")
        return self


class StaffReport(Document):
    attempt_id: UUID
    evaluation_id: UUID
    run_id: UUID
    grade: GradeRevision
    criteria: tuple[CriterionScore, ...]
    feedback: Text
    delivery: Literal["pending", "confirmed", "blocked"]

    @model_validator(mode="after")
    def unique(self) -> Self:
        if len({c.id for c in self.criteria}) != len(self.criteria):
            raise ValueError("Duplicate criterion")
        return self


class GradeConflictView(Document):
    conflict_id: UUID
    reason: Literal["manual_change", "scale_changed"]
    disputed_grade: GradeRevision
    current_grade: GradeRevision
    observed: Grade | None
    current_scale: GradeScale
    automatic_proposal: Grade | None
    approved_grade: Grade | None
    approved_action: GradeAction | None
    approval_expires_at: AwareDatetime | None


class GradeResolution(Document):
    conflict_id: UUID
    expected_revision: PositiveCount
    action: GradeAction
    grade: Grade
    reason: Annotated[Text, Field(max_length=1000)]


class PreviewRow(Contract):
    attempt_id: UUID
    expected_revision: Count
    previous: Grade | None
    proposed: Grade | None
    evaluation_id: UUID | None
    excluded: Literal["insufficient_data", "manual_override"] | None

    @model_validator(mode="after")
    def consistent(self) -> Self:
        if (self.excluded is None) != (self.proposed is not None) or (self.proposed is None) != (
            self.evaluation_id is None
        ):
            raise ValueError("Only eligible rows can be confirmed")
        return self


class RecalculationPreview(Document):
    operation_id: UUID
    rows: Annotated[tuple[PreviewRow, ...], Field(min_length=1)]

    @model_validator(mode="after")
    def unique(self) -> Self:
        ids = [row.evaluation_id for row in self.rows if row.evaluation_id]
        if len(ids) != len(set(ids)) or len({r.attempt_id for r in self.rows}) != len(self.rows):
            raise ValueError("Duplicate evaluation or attempt")
        return self
