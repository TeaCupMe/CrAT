"""Trusted deployment helpers and authenticated Moodle configuration commands."""

import argparse
import os
from hashlib import sha256
from pathlib import Path
from secrets import token_urlsafe
from uuid import UUID, uuid4

from sqlalchemy import Connection, text

from crat_contracts import moodle as m
from crat_contracts.attempts import VersionRef
from crat_contracts.bundle import requires_phase_journal
from crat_contracts.hardware import HardwareRequirements
from crat_contracts.scenario import Scenario

from . import pa1
from .attempts import record_binding, record_firmware_access
from .content import Content
from .database import database
from .rest import ApiProblem
from .runner_store import Capacity


def require_linked_teacher(db: Connection, staff: UUID, lab: UUID) -> None:
    """Catalog exposure is lab-wide. Assignment capabilities stay with the Moodle plugin."""
    if not db.scalar(
        text("""
        SELECT 1 FROM lab_members m
        JOIN lms_teacher_links t ON t.staff_id=m.staff_id
        JOIN lms_keys k ON k.instance_id=t.instance_id
        WHERE m.lab_id=:lab AND m.staff_id=:staff AND 'teacher'=ANY(m.roles)
          AND (CAST(:instance AS text) IS NULL OR CAST(t.instance_id AS text)=:instance)
        ORDER BY t.instance_id LIMIT 1 FOR SHARE OF m,t,k
    """),
        {"lab": lab, "staff": staff, "instance": os.getenv("CRAT_MOODLE_INSTANCE")},
    ):
        raise ApiProblem(403, "forbidden")


def publish_check(
    db: Connection,
    lab_id: UUID,
    check_version_id: UUID,
    name: str,
    *,
    public_criteria: tuple[str, ...] = (),
) -> None:
    """Expose one immutable version with an explicit allowlist of public criteria."""
    if lab_id == pa1.LAB and not pa1.pinned(db, check_version_id):
        raise ApiProblem(403, "forbidden")
    content = Content(db)
    check = content.check_version(check_version_id)
    rubric = content.version(check.rubric.id).document_jsonb
    allowed = {c["id"] for c in rubric["criteria"]}
    if not name.strip() or not allowed.issuperset(public_criteria):
        raise ValueError("Invalid check name or unknown public criterion")
    params = {
        "id": check.id,
        "lab": lab_id,
        "name": name,
        "mode": "educational" if public_criteria else "minimal",
        "criteria": list(public_criteria),
    }
    inserted = db.scalar(
        text("""
        INSERT INTO lms_checks(check_version_id,lab_id,name,report_mode,public_criteria)
        VALUES(:id,:lab,:name,:mode,:criteria)
        ON CONFLICT (check_version_id) DO NOTHING RETURNING check_version_id
    """),
        params,
    )
    if inserted is None and not db.scalar(
        text("""
        SELECT 1 FROM lms_checks WHERE check_version_id=:id AND lab_id=:lab AND name=:name
        AND report_mode=:mode AND public_criteria=CAST(:criteria AS text[])
    """),
        params,
    ):
        raise ApiProblem(409, "conflict")


def issue_code(db: Connection, instance: UUID, staff_id: UUID) -> str:
    code = token_urlsafe(32)
    db.execute(
        text("""
        INSERT INTO lms_link_codes(instance_id,staff_id,digest,expires_at)
        VALUES(:instance,:staff,:digest,clock_timestamp()+interval '10 minutes')
        ON CONFLICT(instance_id,staff_id) DO UPDATE
        SET digest=EXCLUDED.digest, expires_at=EXCLUDED.expires_at
    """),
        {"instance": instance, "staff": staff_id, "digest": sha256(code.encode()).digest()},
    )
    return code


def _ids(*values: str) -> None:
    if any("\x00" in value or len(value.encode()) > 512 for value in values):
        raise ApiProblem(422, "validation_error")


def link_teacher(db: Connection, instance: UUID, request: m.TeacherCode) -> m.TeacherLink:
    _ids(request.teacher_id)
    staff = db.scalar(
        text("""
        DELETE FROM lms_link_codes WHERE instance_id=:instance AND digest=:digest
        AND expires_at>clock_timestamp() RETURNING staff_id
    """),
        {"instance": instance, "digest": sha256(request.code.encode()).digest()},
    )
    if staff is None:
        raise ApiProblem(401, "invalid_link_code")
    params = {"instance": instance, "staff": staff, "teacher": request.teacher_id}
    db.execute(
        text("""
        INSERT INTO lms_teacher_links(id,instance_id,teacher_id,staff_id)
        VALUES(:id,:instance,:teacher,:staff) ON CONFLICT DO NOTHING
    """),
        params | {"id": uuid4()},
    )
    link = db.scalar(
        text("""
        SELECT id FROM lms_teacher_links
        WHERE instance_id=:instance AND teacher_id=:teacher AND staff_id=:staff
    """),
        params,
    )
    if not link:
        raise ApiProblem(409, "link_conflict")
    return m.TeacherLink(schema_version="1.0", id=link, teacher_id=request.teacher_id)


def catalog(db: Connection, instance: UUID, access: m.CourseAccess) -> m.CheckCatalog:
    # The authenticated plugin verifies the Moodle capability on this assignment.
    # CrAT checks the exact link and current membership even for binding replays.
    _ids(access.teacher_id, access.course_id, access.assignment_id)
    staff = db.scalar(
        text("""
        SELECT staff_id FROM lms_teacher_links WHERE instance_id=:instance
        AND id=:link AND teacher_id=:teacher FOR SHARE
    """),
        {"instance": instance, "link": access.link_id, "teacher": access.teacher_id},
    )
    if staff is None:
        raise ApiProblem(403, "forbidden")
    record_firmware_access(db, instance, staff, access, allowed=True)
    rows = (
        db.execute(
            text("""
        SELECT c.lab_id,c.queue_tags,l.name AS laboratory,c.name,p.item_id,p.id,
               p.version_number,p.sha256,
               r.document_jsonb AS requirements, s.document_jsonb AS scenario
        FROM lms_checks c JOIN laboratories l ON l.id=c.lab_id
        JOIN lab_members m ON m.lab_id=c.lab_id
        JOIN published_versions p ON p.id=c.check_version_id
        JOIN published_versions r ON r.id=p.requirements_version_id
        JOIN published_versions s ON s.id=p.scenario_version_id
        WHERE m.staff_id=:staff AND 'teacher'=ANY(m.roles)
        ORDER BY c.lab_id,c.name,p.item_id,p.version_number DESC FOR SHARE OF m,c
    """),
            {"staff": staff},
        )
        .mappings()
        .all()
    )
    capacity = Capacity(db, {row["lab_id"] for row in rows})
    items: list[m.CheckOption] = []
    for row in rows:
        requirements = HardwareRequirements.model_validate(row["requirements"])
        compatible, available = capacity.counts(
            row["lab_id"],
            requirements,
            phase_journal=requires_phase_journal(Scenario.model_validate(row["scenario"])),
            required_tags=frozenset(row["queue_tags"]),
        )
        items.append(
            m.CheckOption(
                laboratory_id=row["lab_id"],
                laboratory=row["laboratory"],
                check_id=row["item_id"],
                name=row["name"],
                version=VersionRef(
                    id=row["id"], version=row["version_number"], sha256=row["sha256"]
                ),
                target=requirements.target.platform,
                compatible=compatible,
                available=available,
            )
        )
    return m.CheckCatalog(schema_version="1.0", items=tuple(items))


def bind(db: Connection, instance: UUID, request: m.BindingRequest) -> m.AssignmentBinding:
    # A single integration-scoped configuration lock also protects the first
    # assignment and a request UUID racing on two different assignments.
    db.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:key,0))"),
        {"key": "moodle-config:" + str(instance)},
    )
    options = catalog(db, instance, request).items
    lab = next((o.laboratory_id for o in options if o.version.id == request.check_version_id), None)
    if lab is None:
        raise ApiProblem(403, "forbidden")
    params = {
        "instance": instance,
        "request_id": request.request_id,
        "assignment": request.assignment_id,
    }
    receipt = (
        db.execute(
            text("""
        SELECT request,binding_id FROM lms_binding_requests
        WHERE instance_id=:instance AND request_id=:request_id
    """),
            params,
        )
        .mappings()
        .one_or_none()
    )
    if receipt:
        if m.BindingRequest.model_validate(receipt["request"]) != request:
            raise ApiProblem(409, "request_conflict")
        binding_id = receipt["binding_id"]
    else:
        current = (
            db.execute(
                text("""
            SELECT binding_id,course_id FROM lms_current_bindings
            JOIN assignment_bindings USING(instance_id,binding_id)
            WHERE instance_id=:instance AND lms_current_bindings.assignment_id=:assignment
        """),
                params,
            )
            .mappings()
            .one_or_none()
        )
        if (current["binding_id"] if current else None) != request.previous_id or (
            current and current["course_id"] != request.course_id
        ):
            raise ApiProblem(409, "binding_conflict")
        binding_id = uuid4()
    binding = m.AssignmentBinding(
        schema_version="1.0",
        id=binding_id,
        course_id=request.course_id,
        assignment_id=request.assignment_id,
        check_version_id=request.check_version_id,
    )
    if not receipt:
        record_binding(db, instance, binding, lab_id=lab)
        db.execute(
            text("""
            INSERT INTO lms_binding_requests(instance_id,request_id,request,binding_id)
            VALUES (:instance,:request_id,CAST(:request AS jsonb),:binding)
        """),
            params | {"request": request.model_dump_json(), "binding": binding.id},
        )
        db.execute(
            text("""
            INSERT INTO lms_current_bindings(instance_id,assignment_id,binding_id)
            VALUES(:instance,:assignment,:binding)
            ON CONFLICT(instance_id,assignment_id) DO UPDATE SET binding_id=EXCLUDED.binding_id
        """),
            params | {"binding": binding.id},
        )
    return binding


def main() -> None:
    parser = argparse.ArgumentParser(description="Код связи преподавателя с Moodle")
    parser.add_argument("instance", type=UUID)
    parser.add_argument("staff", type=UUID)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    with database().begin() as db:
        code = issue_code(db, args.instance, args.staff)
        fd = os.open(args.output, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(fd, "w", encoding="ascii") as out:
            out.write(code)
            out.flush()
            os.fsync(out.fileno())


if __name__ == "__main__":
    main()
