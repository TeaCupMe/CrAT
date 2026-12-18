"""K4 contract tests use the same two submissions and grade revisions as the PHP probe."""

import json
import shutil
import subprocess
from collections.abc import Generator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from pydantic import ValidationError

from crat_contracts import moodle as m
from crat_contracts.attempts import GradeRevision, GradeScale
from crat_server.moodle_protocol import Delivery, MoodleProtocol
from crat_server.rest import ApiProblem

DATA = json.loads(
    (Path(__file__).resolve().parents[2] / "examples/contracts/moodle.json").read_bytes()
)
SITE = uuid4()
STAFF = uuid4()
NOW = datetime(2026, 12, 2, tzinfo=UTC)
CATALOG = m.CheckCatalog.model_validate(DATA["catalog"])
TARGET = dict(course_id="7", assignment_id="42", student_id="19")
CODE = m.TeacherCode(schema_version="1.0", teacher_id="12", code="short-lived")
FIRST = m.GradeAcknowledgement.model_validate(DATA["ack"])
OLD = GradeRevision.model_validate(DATA["attempts"][0]["grade"])


@contextmanager
def reject(code: str) -> Generator[None]:
    with pytest.raises(ApiProblem) as problem:
        yield
    assert problem.value.code == code


def access(instance: UUID, staff: UUID, request: m.CourseAccess) -> tuple[m.CheckOption, ...]:
    if staff != STAFF or request.course_id != "7":
        raise ApiProblem(403, "forbidden")
    return CATALOG.items


def connect(server: MoodleProtocol, instance: UUID = SITE) -> m.BindingRequest:
    server.issue(instance, STAFF, CODE.code, NOW + timedelta(seconds=30))
    link = server.link(instance, CODE, NOW)
    return m.BindingRequest(
        schema_version="1.0",
        teacher_id=link.teacher_id,
        link_id=link.id,
        course_id="7",
        assignment_id="42",
        request_id=uuid4(),
        previous_id=None,
        check_version_id=CATALOG.items[0].version.id,
    )


def pending(binding: m.AssignmentBinding, n: int) -> tuple[m.MoodleSubmission, bytes]:
    item = DATA["submissions"][n]
    meta = m.MoodleSubmission.model_validate({**item["metadata"], "binding_id": binding.id})
    return meta, bytes.fromhex(item["firmware_hex"])


def report(attempt: Delivery, revision: int) -> m.StudentReport:
    return m.StudentReport.model_validate(
        {**DATA["report"], "attempt_id": attempt.id, "revision": revision}
    )


@pytest.fixture
def delivery() -> Delivery:
    server = MoodleProtocol(access)
    first = server.bind(SITE, connect(server))
    view = server.submit(SITE, *pending(first, 0))
    item = server.lookup(SITE, view.id)
    item.approve(OLD, report(item, 1))
    return item


def test_get_lms_attempt_to_php_and_acknowledge_grade(delivery: Delivery) -> None:
    php = shutil.which("php")
    if not php:
        pytest.skip("PHP CLI is mandatory in contracts:verify")
    probe = Path(__file__).resolve().parents[2] / "integrations/moodle/probe/test_delivery.php"
    delivery.approve(FIRST.grade, report(delivery, 2))
    reply = subprocess.run(
        [php, str(probe), "--ack"],
        input=delivery.view().model_dump_json().encode(),
        stdout=subprocess.PIPE,
        check=True,
        timeout=15,
    )
    ack = m.GradeAcknowledgement.model_validate_json(reply.stdout)
    assert ack == FIRST
    state = delivery.acknowledge(ack)
    assert state.acknowledged_revision == 2
    assert delivery.acknowledge(ack) == state


def test_teacher_code_is_single_use_bound_and_expiring() -> None:
    server = MoodleProtocol(access)
    assert CODE.code not in repr(CODE)
    server.issue(SITE, STAFF, CODE.code, NOW)
    with reject("invalid_link_code"):
        server.link(SITE, CODE, NOW)
    server.issue(SITE, STAFF, CODE.code, NOW + timedelta(seconds=1))
    with reject("invalid_link_code"):
        server.link(uuid4(), CODE, NOW)
    server.link(SITE, CODE, NOW)
    with reject("invalid_link_code"):
        server.link(SITE, CODE, NOW)
    server.issue(SITE, uuid4(), "another", NOW + timedelta(seconds=1))
    with reject("link_conflict"):
        server.link(SITE, CODE.model_copy(update={"code": "another"}), NOW)


def test_revocation_and_concurrent_binding() -> None:
    server = MoodleProtocol(access)
    request = connect(server)
    assert server.catalog(SITE, request) == CATALOG
    with reject("forbidden"):
        server.bind(SITE, request.model_copy(update={"check_version_id": uuid4()}))
    bound = server.bind(SITE, request)
    assert server.bind(SITE, request) == bound
    with reject("request_conflict"):
        server.bind(
            SITE, request.model_copy(update={"check_version_id": CATALOG.items[1].version.id})
        )
    with reject("binding_conflict"):
        server.bind(SITE, request.model_copy(update={"request_id": uuid4()}))

    def revoked(instance: UUID, staff: UUID, access: m.CourseAccess) -> tuple[m.CheckOption, ...]:
        return ()

    server.permissions = revoked
    with reject("forbidden"):
        server.bind(SITE, request)


def test_two_offline_submissions_and_out_of_order_acknowledgements() -> None:
    server = MoodleProtocol(access)
    req = connect(server)
    first = server.bind(SITE, req)
    old = pending(first, 0)
    second = server.bind(
        SITE,
        req.model_copy(
            update={
                "request_id": uuid4(),
                "previous_id": first.id,
                "check_version_id": CATALOG.items[1].version.id,
            }
        ),
    )
    new = pending(second, 1)
    assert server.bind(SITE, req) == first and server.active[SITE, "42"] == second.id
    a = server.submit(SITE, *old)
    assert server.submit(SITE, *old) == a and a.grade is None
    b = server.submit(SITE, *new)
    assert a.id != b.id and len(server.attempts) == 2
    assert (a.check_version_id, b.check_version_id) == (
        first.check_version_id,
        second.check_version_id,
    )
    x, y = server.lookup(SITE, a.id), server.lookup(SITE, b.id)
    assert x.firmware == old[1] != new[1] == y.firmware
    assert x.submission.submitted_at < y.submission.submitted_at
    assert [x.address.attempt_number, y.address.attempt_number] == [0, 1]
    with reject("not_found"):
        server.report(SITE, a.id, **TARGET)
    x.approve(OLD, report(x, 1))
    y.approve(GradeRevision.model_validate(DATA["attempts"][1]["grade"]), report(y, 1))
    x.approve(FIRST.grade, report(x, 2))
    ack = x.acknowledge(FIRST)
    assert x.acknowledge(FIRST) == ack and ack.acknowledged_revision == 2
    assert x.acknowledge(FIRST.model_copy(update={"grade": OLD})) == ack
    assert server.submit(SITE, *old).grade == FIRST.grade and len(server.attempts) == 2
    assert server.report(SITE, a.id, **TARGET).revision == 2
    with reject("not_found"):
        server.report(SITE, a.id, **(TARGET | {"student_id": "20"}))
    assert y.view().grade and y.approvals[-1].grade.value == "95.00"
    assert y.acknowledged == 0
    with reject("not_found"):
        y.acknowledge(FIRST)
    with reject("revision_conflict"):
        x.acknowledge(FIRST.model_copy(update={"grade": OLD.model_copy(update={"value": "84.00"})}))


def test_scope_and_firmware_integrity() -> None:
    server = MoodleProtocol(access)
    binding = server.bind(SITE, connect(server))
    meta, raw = pending(binding, 0)
    other = uuid4()
    with reject("checksum_mismatch"):
        server.submit(SITE, meta, raw[:-1] + b"x")
    with reject("binding_mismatch"):
        server.submit(other, meta, raw)
    assert not server.attempts
    attempt = server.submit(SITE, meta, raw)
    second = server.bind(other, connect(server, other))
    assert server.submit(other, *pending(second, 0)).id != attempt.id
    with reject("not_found"):
        server.read(other, attempt.id, **TARGET)
    with reject("not_found"):
        server.report(SITE, attempt.id, **(TARGET | {"student_id": "20"}))
    for change in (
        {"scale": {"maximum": "5"}},
        {"attempt_number": 4},
        {"course_id": "11"},
        {"submitted_at": NOW},
        {"check_version_id": uuid4()},
    ):
        modified = m.MoodleSubmission.model_validate({**meta.model_dump(), **change})
        with reject("submission_conflict"):
            server.submit(SITE, modified, raw)
    assert len(server.conflicts) == 5 and server.lookup(SITE, attempt.id).submission == meta
    with pytest.raises(ValidationError):
        m.MoodleSubmission.model_validate({**meta.model_dump(), "lms_instance_id": str(other)})


def test_manual_change_blocks_publication_until_resolution(delivery: Delivery) -> None:
    delivery.approve(FIRST.grade, report(delivery, 2))
    conflict = m.GradeConflict.model_validate(DATA["conflict"])
    state = delivery.conflict(conflict)
    assert state.conflict_id and delivery.conflict(conflict) == state
    with reject("delivery_blocked"):
        delivery.acknowledge(FIRST)
    grade = FIRST.grade.model_copy(update={"revision": 3, "value": "77.00"})
    with reject("delivery_blocked"):
        delivery.approve(grade, report(delivery, 3))
    delivery.approve(grade, report(delivery, 3), resolution_id=state.conflict_id)
    assert delivery.view().resolution_id == state.conflict_id
    assert (
        delivery.acknowledge(FIRST.model_copy(update={"grade": grade})).acknowledged_revision == 3
    )
    with reject("revision_conflict"):
        delivery.conflict(conflict)
    assert len(delivery.conflicts) == 1 and delivery.blocked is None


def test_scale_change_requires_approval_and_preserves_original(delivery: Delivery) -> None:
    scale = GradeScale(maximum="5")
    conflict = m.GradeConflict(
        schema_version="1.0",
        address=delivery.address,
        grade=OLD,
        reason="scale_changed",
        current_scale=scale,
        observed=None,
    )
    state = delivery.conflict(conflict)
    with reject("scale_mismatch"):
        delivery.approve(FIRST.grade, report(delivery, 2), resolution_id=state.conflict_id)
    new = GradeRevision(revision=2, value="4.25", scale=scale)
    delivery.approve(new, report(delivery, 2), resolution_id=state.conflict_id)
    assert delivery.submission.scale.maximum == "100" and delivery.view().grade == new


def test_visibility_and_ungraded_statuses() -> None:
    report = DATA["report"]
    for change in (
        {"mode": "minimal"},
        {"diagnostic_log": "secret"},
        {"details": [{"kind": "chart", "name": "raw", "value": "hidden"}]},
    ):
        with pytest.raises(ValidationError):
            m.StudentReport.model_validate({**report, **change})
    for status in ("TECHNICAL_ERROR", "INCONCLUSIVE", "CONFIGURATION_ERROR", "REJECTED"):
        view = {**DATA["corrected"], "status": status}
        with pytest.raises(ValidationError):
            m.LmsAttempt.model_validate(view)
        assert m.LmsAttempt.model_validate({**view, "grade": None}).grade is None
