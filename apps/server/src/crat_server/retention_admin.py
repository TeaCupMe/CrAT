"""Local database operator commands. No immediate data deletion mode."""

import argparse
import json
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import Connection, text

from .authorization import Principal
from .database import database
from .rest import ApiProblem
from .retention import Owner, Policy, plan
from .runner_store import now
from .staff_access import audit, require
from .staff_retention import authorize


def course_end(
    db: Connection,
    actor: Principal,
    lab: UUID,
    instance: UUID,
    course: str,
    end: datetime | None,
    reason: str,
) -> None:
    require(db, actor, lab, "manage_members")
    if (
        not reason.strip()
        or len(reason) > 1024
        or "\0" in reason
        or (end and (end.utcoffset() is None or end > now(db)))
    ):
        raise ApiProblem(422, "validation_error")
    values = {"lab": lab, "instance": instance, "course": course, "end": end}
    if not db.scalar(
        text("""
        SELECT 1 FROM assignment_bindings WHERE lab_id=:lab AND instance_id=:instance
            AND course_id=:course LIMIT 1
    """),
        values,
    ):
        raise ApiProblem(404, "not_found")
    db.execute(
        text("""
        INSERT INTO retention_courses(lab_id,instance_id,course_id,ended_at)
        VALUES(:lab,:instance,:course,:end)
        ON CONFLICT(lab_id,instance_id,course_id) DO UPDATE SET ended_at=excluded.ended_at
    """),
        values,
    )
    audit(
        db,
        actor,
        lab,
        "setCourseEnd",
        instance,
        json.dumps(
            {
                "course": course,
                "ended_at": end.astimezone(UTC).isoformat() if end else None,
                "reason": reason,
            },
            ensure_ascii=False,
        ),
    )


def preview(db: Connection, actor: Principal, owner: Owner) -> str:
    authorize(db, actor, owner)
    owner.lock(db, write=False)
    authorize(db, actor, owner)
    decision = plan(db, owner, Policy.configured())
    return json.dumps(
        {
            "view": decision.view.model_dump(mode="json"),
            "due": [m.item.model_dump(mode="json") for m in decision.due(now(db))],
        },
        indent=2,
        ensure_ascii=False,
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    mark = commands.add_parser("course-end")
    mark.add_argument("lab", type=UUID)
    mark.add_argument("staff", type=UUID)
    mark.add_argument("instance", type=UUID)
    mark.add_argument("course")
    mark.add_argument("end", help="ISO 8601 timestamp with UTC offset or clear")
    mark.add_argument("--reason", required=True)
    check = commands.add_parser("preview")
    check.add_argument("staff", type=UUID)
    check.add_argument("kind", choices=("attempt", "test"))
    check.add_argument("id", type=UUID)
    args = parser.parse_args()
    actor = Principal("staff", args.staff)
    try:
        with database().begin() as db:
            if args.command == "course-end":
                end = None if args.end == "clear" else datetime.fromisoformat(args.end)
                course_end(db, actor, args.lab, args.instance, args.course, end, args.reason)
            else:
                print(preview(db, actor, Owner(args.id, args.kind == "test")))
    except ApiProblem as exc:
        parser.error(exc.code)
    except ValueError as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
