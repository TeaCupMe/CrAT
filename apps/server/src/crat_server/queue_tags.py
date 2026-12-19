"""Operator console for live routing. Only a local database operator can invoke it."""

import argparse
import re
from uuid import UUID

from sqlalchemy import Connection, text

from .authorization import Principal
from .database import database
from .home_exchange import DEMO_LAB
from .rest import ApiProblem
from .staff_access import audit, require


def configure(
    db: Connection, actor: Principal, lab: UUID, kind: str, target: UUID, tags: tuple[str, ...]
) -> None:
    if (
        len(tags) > 32
        or len(tags) != len(set(tags))
        or any(not re.fullmatch(r"[a-z][a-z0-9_.-]{0,31}", tag) for tag in tags)
    ):
        raise ApiProblem(422, "validation_error")
    if lab == DEMO_LAB:
        raise ApiProblem(403, "forbidden")
    values = {"lab": lab, "id": target, "tags": sorted(tags)}
    if kind == "bench":
        require(db, actor, lab, "manage_benches")
        updated = db.scalar(
            text("""
            UPDATE runner_benches SET queue_tags=:tags,revision=revision+1
            WHERE lab_id=:lab AND bench_id=:id AND mode='virtual' RETURNING 1
        """),
            values,
        )
    elif kind == "check":
        require(db, actor, lab, "publish_checks")
        updated = db.scalar(
            text("""
            UPDATE lms_checks SET queue_tags=:tags
            WHERE lab_id=:lab AND check_version_id=:id RETURNING 1
        """),
            values,
        )
    else:
        raise ApiProblem(422, "validation_error")
    if not updated:
        raise ApiProblem(404, "not_found")
    audit(
        db, actor, lab, "configureQueueTags", target, kind + " " + (",".join(sorted(tags)) or "-")
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Заменить метки выбора виртуального стенда")
    parser.add_argument("staff_id", type=UUID)
    parser.add_argument("lab_id", type=UUID)
    parser.add_argument("kind", choices=("bench", "check"))
    parser.add_argument("target_id", type=UUID)
    parser.add_argument("tags", nargs="*")
    args = parser.parse_args()
    try:
        with database().begin() as db:
            configure(
                db,
                Principal("staff", args.staff_id),
                args.lab_id,
                args.kind,
                args.target_id,
                tuple(args.tags),
            )
    except ApiProblem as exc:
        parser.error(exc.code)


if __name__ == "__main__":
    main()
