"""S2 admission. Caller authenticates the LMS instance before entering this service."""

import json
from collections.abc import Callable
from hashlib import sha256
from io import BytesIO
from struct import unpack_from
from uuid import UUID, uuid4

from sqlalchemy import Connection, Engine, text

from crat_contracts.attempts import Attempt, AttemptStatus, Submission
from crat_contracts.hardware import HardwareRequirements
from crat_contracts.moodle import (
    AssignmentBinding,
    AttemptAddress,
    CourseAccess,
    LmsAttempt,
    MoodleSubmission,
)
from crat_scenario.hardware import get_platform

from .artifacts import BlobStore, artifact_transaction
from .content import Content
from .rest import ApiProblem

BLUEPILL = get_platform("stm32f103c8t6")


def image_error(image: bytes) -> str | None:
    """Static checks for the raw, little-endian image used in lab 1."""
    flash, ram = BLUEPILL.flash, BLUEPILL.sram
    if not 8 <= len(image) <= flash.size_bytes:
        return "Проверьте размер файла .bin и наличие таблицы векторов."
    stack, reset = unpack_from("<II", image)
    # Descending stack. An empty stack may point one past the last byte of SRAM.
    if not ram.start < stack <= ram.start + ram.size_bytes or stack % 4:
        return "Начальный указатель стека должен быть выровнен и указывать на ОЗУ."
    offset = (reset & ~1) - flash.start
    if reset % 2 == 0 or not 8 <= offset <= len(image) - 2:
        return "Проверьте адрес обработчика сброса в образе и признак Thumb."
    return None


def record_binding(
    db: Connection, instance: UUID, binding: AssignmentBinding, *, lab_id: UUID | None = None
) -> None:
    """Persist an authorized D2 decision. Previous bindings stay valid for delayed delivery."""
    content = Content(db)
    check = content.check_version(binding.check_version_id)
    version = content.version(check.hardware_requirements.id)
    requirements = HardwareRequirements.model_validate(version.document_jsonb)
    if requirements.target.platform != BLUEPILL.id:
        raise ValueError("Ожидается проверка для BluePill")
    db.execute(
        text("""
            INSERT INTO assignment_bindings
                (instance_id, binding_id, course_id, assignment_id, check_version_id, lab_id)
            VALUES (:instance, :id, :course_id, :assignment_id, :check_version_id, :lab)
        """),
        binding.model_dump() | {"instance": instance, "lab": lab_id},
    )


def record_firmware_access(
    db: Connection, instance: UUID, staff_id: UUID, access: CourseAccess, *, allowed: bool
) -> None:
    """Only D2 may record a fresh Moodle decision after resolving the teacher link to staff."""
    params = access.model_dump() | {"instance": instance, "staff": staff_id}
    if allowed:
        db.execute(
            text("""
                INSERT INTO moodle_firmware_access
                    (instance_id,staff_id,course_id,assignment_id,link_id)
                VALUES (:instance,:staff,:course_id,:assignment_id,:link_id)
                ON CONFLICT (instance_id,staff_id,course_id,assignment_id) DO UPDATE
                SET link_id=EXCLUDED.link_id, checked_at=clock_timestamp()
            """),
            params,
        )
    else:
        db.execute(
            text("""
                DELETE FROM moodle_firmware_access
                WHERE instance_id=:instance AND staff_id=:staff
                AND course_id=:course_id AND assignment_id=:assignment_id
            """),
            params,
        )


def load_attempt(db: Connection, attempt_id: UUID) -> Attempt:
    """Internal runner/grading snapshot. Never dereference a client-supplied object UUID."""
    row = (
        db.execute(
            text("""
            SELECT i.*, a.status, a.grade
            FROM submission_inputs i JOIN attempts a ON a.id=i.attempt_id
            WHERE a.id=:id
        """),
            {"id": attempt_id},
        )
        .mappings()
        .one()
    )
    metadata = MoodleSubmission.model_validate(row["metadata"])
    data = metadata.model_dump(exclude={"binding_id"})
    data["firmware"]["object_id"] = row["firmware_id"]
    return Attempt(
        schema_version="1.0",
        id=attempt_id,
        lms_instance_id=row["instance_id"],
        status=row["status"],
        grade=row["grade"],
        submission=Submission.model_validate(data),
    )


def _view(db: Connection, attempt_id: UUID, submission: MoodleSubmission) -> LmsAttempt:
    state = (
        db.execute(
            text("SELECT status, feedback, grade FROM attempts WHERE id=:id"),
            {"id": attempt_id},
        )
        .mappings()
        .one()
    )
    return LmsAttempt(
        schema_version="1.0",
        id=attempt_id,
        address=AttemptAddress.from_submission(submission),
        check_version_id=submission.check_version_id,
        status=state["status"],
        grade=state["grade"],
        feedback=state["feedback"],
    )


class Attempts:
    def __init__(
        self,
        engine: Engine,
        files: BlobStore,
        *,
        guard: Callable[[Connection, UUID], None] | None = None,
    ):
        self.guard = guard
        self.engine = engine
        self.files = files

    def read(
        self, instance: UUID, id: UUID, *, course_id: str, assignment_id: str, student_id: str
    ) -> LmsAttempt:
        with self.engine.begin() as db:
            if self.guard:
                self.guard(db, instance)
            metadata = db.scalar(
                text("""
                    SELECT metadata FROM submission_inputs
                    WHERE instance_id=:instance AND attempt_id=:id
                    AND assignment_id=:assignment AND student_id=:student
                    AND metadata->>'course_id'=:course
                """),
                {
                    "instance": instance,
                    "id": id,
                    "assignment": assignment_id,
                    "student": student_id,
                    "course": course_id,
                },
            )
            if metadata is None:
                raise ApiProblem(404, "not_found")
            return _view(db, id, MoodleSubmission.model_validate(metadata))

    def submit(self, instance: UUID, request: MoodleSubmission, firmware: bytes) -> LmsAttempt:
        file = request.firmware
        if max(len(firmware), file.size_bytes) > BLUEPILL.flash.size_bytes:
            raise ApiProblem(413, "payload_too_large")
        if (
            not firmware
            or len(firmware) != file.size_bytes
            or sha256(firmware).hexdigest() != file.sha256
        ):
            raise ApiProblem(422, "checksum_mismatch")

        key = {
            "instance": instance,
            "assignment": request.assignment_id,
            "student": request.student_id,
            "external": request.external_attempt_id,
        }
        with artifact_transaction(self.engine, self.files) as writer:
            db = writer.db
            if self.guard:
                self.guard(db, instance)
            # Serialize even the first delivery, before the receipt exists.
            db.execute(
                text("SELECT pg_advisory_xact_lock(hashtextextended(:scope, 0))"),
                {"scope": "submission:" + json.dumps(key, default=str)},
            )
            existing = (
                db.execute(
                    text("""
                    SELECT attempt_id, metadata FROM submission_inputs
                    WHERE instance_id=:instance AND assignment_id=:assignment
                    AND student_id=:student AND external_attempt_id=:external
                """),
                    key,
                )
                .mappings()
                .one_or_none()
            )
            if existing is None:
                if not db.scalar(
                    text("""
                        SELECT 1 FROM assignment_bindings
                        WHERE instance_id=:instance AND binding_id=:binding
                        AND assignment_id=:assignment AND course_id=:course
                        AND check_version_id=:version
                    """),
                    key
                    | {
                        "binding": request.binding_id,
                        "course": request.course_id,
                        "version": request.check_version_id,
                    },
                ):
                    raise ApiProblem(409, "binding_mismatch")

                reason = image_error(firmware)
                saved = writer.put(
                    BytesIO(firmware),
                    max_bytes=BLUEPILL.flash.size_bytes,
                    expected_size=file.size_bytes,
                    expected_sha256=file.sha256,
                )
                id = uuid4()
                db.execute(
                    text("""
                        INSERT INTO submission_inputs
                            (attempt_id, instance_id, binding_id, assignment_id, student_id,
                             external_attempt_id, submitted_at, metadata, firmware_id)
                        VALUES (:id, :instance, :binding, :assignment, :student, :external,
                                :submitted_at, CAST(:metadata AS jsonb), :object)
                    """),
                    key
                    | {
                        "id": id,
                        "binding": request.binding_id,
                        "submitted_at": request.submitted_at,
                        "metadata": request.model_dump_json(),
                        "object": saved.object_id,
                    },
                )
                db.execute(
                    text("""
                        INSERT INTO attempts(id, status, feedback) VALUES (:id, :status, :feedback)
                    """),
                    {
                        "id": id,
                        "feedback": reason,
                        "status": AttemptStatus.REJECTED if reason else AttemptStatus.QUEUED,
                    },
                )
                return _view(db, id, request)

            if MoodleSubmission.model_validate(existing["metadata"]) == request:
                return _view(db, existing["attempt_id"], request)
            db.execute(
                text("""
                    INSERT INTO submission_conflicts(attempt_id, metadata)
                    VALUES (:id, CAST(:metadata AS jsonb))
                """),
                {"id": existing["attempt_id"], "metadata": request.model_dump_json()},
            )
        # Raise after COMMIT so the caller cannot accidentally roll back the conflict.
        raise ApiProblem(409, "submission_conflict")
