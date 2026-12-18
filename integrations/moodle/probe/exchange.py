"""CLI-only CrAT peer. No credentials, HTTP listener or persistent writes."""

import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

from crat_contracts import moodle as m
from crat_contracts.attempts import GradeRevision
from crat_server.moodle_protocol import MoodleProtocol

example = json.loads(
    (Path(__file__).resolve().parents[3] / "examples/contracts/moodle.json").read_bytes()
)
catalog = m.CheckCatalog.model_validate(example["catalog"])
server = MoodleProtocol(lambda site, staff, access: catalog.items)
site = uuid4()
now = datetime.now(UTC)
server.issue(site, uuid4(), "test", now + timedelta(minutes=5))
previous = None
for line in sys.stdin:
    msg = json.loads(line)
    match msg["action"]:
        case "bind":
            if previous is None:
                link = server.link(
                    site,
                    m.TeacherCode(schema_version="1.0", teacher_id=msg["teacher_id"], code="test"),
                    now,
                )
            result = server.bind(
                site,
                m.BindingRequest(
                    schema_version="1.0",
                    link_id=link.id,
                    teacher_id=msg["teacher_id"],
                    course_id=msg["course_id"],
                    assignment_id=msg["assignment_id"],
                    previous_id=previous,
                    request_id=uuid4(),
                    check_version_id=UUID(msg["check_version_id"]),
                ),
            )
            previous = result.id
        case "submit":
            meta = m.MoodleSubmission.model_validate(msg["metadata"])
            result = server.submit(site, meta, bytes.fromhex(msg["firmware_hex"]))
        case "approve":
            attempt = server.lookup(site, UUID(msg["id"]))
            grade = GradeRevision.model_validate(msg["grade"])
            attempt.approve(
                grade,
                m.StudentReport(
                    schema_version="1.0", attempt_id=attempt.id, revision=grade.revision
                ),
            )
            result = attempt.view()
        case "ack":
            result = server.lookup(site, UUID(msg["id"])).acknowledge(
                m.GradeAcknowledgement.model_validate(msg["body"])
            )
        case _:
            raise ValueError("Unknown probe action")
    print(result.model_dump_json(), flush=True)
