"""Local console provisioning for Moodle. Never print or persist the bearer on the API."""

import argparse
import os
import secrets
from hashlib import sha256
from pathlib import Path
from uuid import UUID

from sqlalchemy import Connection, text

from crat_contracts.rest import Audience

from .authorization import Principal
from .database import database


def issue(db: Connection, instance: UUID) -> str:
    token = secrets.token_urlsafe(32)
    db.execute(
        text("""
        INSERT INTO lms_keys(instance_id,digest) VALUES (:instance,:digest)
        ON CONFLICT (instance_id) DO UPDATE SET digest=EXCLUDED.digest,issued_at=clock_timestamp()
    """),
        {"instance": instance, "digest": sha256(token.encode()).digest()},
    )
    return token


def revoke(db: Connection, instance: UUID) -> None:
    db.execute(text("DELETE FROM lms_keys WHERE instance_id=:id"), {"id": instance})


def verify(db: Connection, audience: Audience, token: str) -> Principal | None:
    if audience != "lms":
        return None
    instance = db.scalar(
        text("SELECT instance_id FROM lms_keys WHERE digest=:digest FOR SHARE"),
        {"digest": sha256(token.encode()).digest()},
    )
    return Principal("lms", instance) if instance else None


def main() -> None:
    parser = argparse.ArgumentParser(description="Токены экземпляров Moodle")
    commands = parser.add_subparsers(required=True, dest="action")
    add = commands.add_parser("issue")
    add.add_argument("instance", type=UUID)
    add.add_argument("output", type=Path)
    commands.add_parser("revoke").add_argument("instance", type=UUID)
    args = parser.parse_args()
    with database().begin() as db:
        if args.action == "revoke":
            revoke(db, args.instance)
        else:
            token = issue(db, args.instance)
            # A failure to create a fresh secret file rolls back rotation of the old key.
            fd = os.open(args.output, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            with os.fdopen(fd, "w", encoding="ascii") as file:
                file.write(token)
                file.flush()
                os.fsync(file.fileno())


if __name__ == "__main__":
    main()
