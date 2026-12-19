"""Provision local Moodle in Compose. Secrets never appear on a command line."""

import argparse
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
from uuid import UUID

from sqlalchemy import Connection, text

from crat_scenario import parse_scenario

from . import lms_keys
from .content import Content, Version
from .database import database
from .documents import Kind

DEMO_LAB = UUID("15aee64c-147f-4bef-894b-fcfc58f9e3fa")
DEMO_TITLE = "CrAT · BlackPill (симуляция)"
NETWORK_LAB = UUID("b69b95a3-b196-47a4-a189-04714d45c5b0")
NETWORK_TITLE = "CrAT · BlackPill (сетевой раннер)"
NETWORK_CHECK = f"{NETWORK_TITLE} · PA1"
NETWORK_PROFILE = "BlackPill · STM32F411CEU6 · PA1 → BCM27"
TOKEN = Path("/var/lib/crat/exchange/token")


def enroll(db: Connection, instance: UUID, path: Path, *, rotate: bool = False) -> None:
    """Never revive a revoked token or silently replace a missing credential."""
    db.execute(text("SELECT pg_advisory_xact_lock(152495601)"))
    if not rotate:
        if path.exists():
            principal = lms_keys.verify(db, "lms", path.read_text("ascii").strip())
            if not principal or principal.id != instance:
                raise ValueError("Moodle credential revoked or mismatched. Check backups.")
            return
        if db.scalar(text("SELECT 1 FROM lms_keys WHERE instance_id=:id"), {"id": instance}):
            raise ValueError("Missing Moodle credential. Restore the volume or rotate explicitly.")
    token = lms_keys.issue(db, instance)
    with NamedTemporaryFile(dir=path.parent, delete=False) as out:
        pending = Path(out.name)
        try:
            out.write(token.encode("ascii"))
            out.flush()
            os.fsync(out.fileno())
            # Compose runs enrollment with gid 33, the Moodle service group.
            pending.chmod(0o440)
        except BaseException:
            out.close()
            pending.unlink(missing_ok=True)
            raise
    try:
        pending.replace(path)
    finally:
        pending.unlink(missing_ok=True)


def publish_demo(db: Connection, staff: UUID, examples: Path, *, network: bool = False) -> UUID:
    """Publish the teaching example once. Grant access only to the specified staff member."""
    from .lms_catalog import publish_check

    db.execute(text("SELECT pg_advisory_xact_lock(152495602)"))
    lab, title = (NETWORK_LAB, NETWORK_TITLE) if network else (DEMO_LAB, DEMO_TITLE)
    params = {"lab": lab, "name": title, "staff": staff}
    if not db.scalar(text("SELECT 1 FROM staff_users WHERE id=:staff"), params):
        raise ValueError("Unknown CrAT staff member")
    db.execute(
        text("INSERT INTO laboratories(id,name) VALUES (:lab,:name) ON CONFLICT DO NOTHING"),
        params,
    )
    if db.scalar(text("SELECT name FROM laboratories WHERE id=:lab"), params) != title:
        raise ValueError("Unexpected lab at the reserved demonstration UUID")
    added = db.scalar(
        text("""
        INSERT INTO lab_members(lab_id,staff_id,roles) VALUES(:lab,:staff,ARRAY['teacher'])
        ON CONFLICT DO NOTHING RETURNING staff_id
        """),
        params,
    )
    if added:
        db.execute(
            text("""
            INSERT INTO staff_audit(actor_id,lab_id,action,object_id,reason)
            VALUES (:staff,:lab,'demoTeacher',:staff,'Local demo provisioning')
            """),
            params,
        )
    if network:
        network_profile(db, examples, author=staff)
    # Keep existing PA5 bindings intact when provisioning an upgraded installation.
    check_title = NETWORK_CHECK if network else f"{DEMO_TITLE} · PA1"
    existing = db.scalar(
        text("SELECT check_version_id FROM lms_checks WHERE lab_id=:lab AND name=:name"),
        {"lab": lab, "name": check_title},
    )
    if existing:
        return UUID(str(existing))
    content = Content(db)

    def publish(kind: Kind, source: str) -> Version:
        draft = content.create(kind, source)
        return content.publish(draft.item_id, expected_revision=1, comment=title)

    source = (examples / "scenarios/uart_gpio_control_f411.yaml").read_text("utf8")
    scenario = publish("scenario", source)
    rubric = publish("rubric", (examples / "rubrics/uart_gpio_points.yaml").read_text("utf8"))
    requirements = publish(
        "hardware_requirements", parse_scenario(source).requirements.model_dump_json()
    )
    config = {
        "schema_version": "1.0",
        "kind": "check",
        "scenario_version_id": str(scenario.id),
        "rubric_version_id": str(rubric.id),
        "requirements_version_id": str(requirements.id),
        "analysis": [
            {"function": name, "version": "1.0.0"} for name in ("gpio_window", "uart_line")
        ],
    }
    check = publish("check", json.dumps(config))
    publish_check(db, lab, check.id, check_title, public_criteria=("initialization", "switching"))
    return check.id


def bootstrap_network_admin(db: Connection, staff: UUID) -> None:
    """Give an existing console operator the first admin seat in the network lab."""
    params = {"lab": NETWORK_LAB, "staff": staff}
    title = db.scalar(text("SELECT name FROM laboratories WHERE id=:lab FOR UPDATE"), params)
    if title != NETWORK_TITLE:
        raise ValueError("Provision the reserved network lab first")
    if not db.scalar(
        text("SELECT can_create_laboratory FROM staff_users WHERE id=:staff FOR SHARE"), params
    ):
        raise ValueError("Expected an existing bootstrap account")
    admin = db.scalar(
        text("""
        SELECT staff_id FROM lab_members WHERE lab_id=:lab AND 'admin'=ANY(roles)
        ORDER BY (staff_id=:staff) DESC LIMIT 1
        """),
        params,
    )
    if admin == staff:
        return
    if admin:
        raise ValueError("Network lab already has an admin. Use member management.")
    db.execute(
        text("""
        INSERT INTO lab_members(lab_id,staff_id,roles) VALUES (:lab,:staff,ARRAY['admin'])
        ON CONFLICT (lab_id,staff_id) DO UPDATE
        SET roles=array_append(lab_members.roles,'admin'),revision=lab_members.revision+1
        """),
        params,
    )
    db.execute(
        text("""
        INSERT INTO staff_audit(actor_id,lab_id,action,object_id,reason)
        VALUES (:staff,:lab,'networkAdmin',:staff,'First network lab admin via console')
        """),
        params,
    )


def network_profile(db: Connection, examples: Path, *, author: UUID | None = None) -> UUID:
    """Return the lab's published PA1 card. Never expose unscoped or private content."""
    source = (examples / "profiles/blackpill_basic.yaml").read_text("utf8")
    db.execute(text("SELECT pg_advisory_xact_lock(152495603)"))
    existing = db.scalar(
        text("""
        SELECT p.id FROM published_versions p JOIN staff_content s USING(item_id)
        WHERE p.kind='hardware_profile' AND p.source_yaml=:source AND p.version_number=1
            AND s.visibility='LABORATORY' AND s.lab_id=:lab AND s.name=:name
            AND NOT EXISTS (SELECT FROM published_versions newer
                WHERE newer.item_id=p.item_id AND newer.version_number>p.version_number)
        ORDER BY p.published_at,p.id LIMIT 1
        """),
        {"source": source, "lab": NETWORK_LAB, "name": NETWORK_PROFILE},
    )
    if existing:
        return UUID(str(existing))
    if author is None:
        raise ValueError("Run crat_server.home_exchange network to publish the PA1 profile")
    content = Content(db)
    profile = content.create("hardware_profile", source)
    params = {"id": profile.item_id, "lab": NETWORK_LAB, "staff": author, "name": NETWORK_PROFILE}
    db.execute(
        text("""
        INSERT INTO staff_content(item_id,lab_id,author_id,name,visibility)
        VALUES(:id,:lab,:staff,:name,'LABORATORY')
        """),
        params,
    )
    db.execute(
        text("""
        INSERT INTO staff_audit(actor_id,lab_id,action,object_id,reason)
        VALUES (:staff,:lab,'networkProfile',:id,'Publish the PA1 lab profile via console')
        """),
        params,
    )
    return content.publish(profile.item_id, expected_revision=1, comment=NETWORK_TITLE).id


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(required=True, dest="command")
    actions.add_parser("enroll")
    actions.add_parser("rotate")
    actions.add_parser("demo").add_argument("staff", type=UUID)
    actions.add_parser("network").add_argument("staff", type=UUID)
    actions.add_parser("network-admin").add_argument("staff", type=UUID)
    args = parser.parse_args()
    instance = UUID(os.environ["CRAT_MOODLE_INSTANCE"])
    with database().begin() as db:
        if args.command in ("demo", "network"):
            network = args.command == "network"
            print("Check", publish_demo(db, args.staff, Path("examples"), network=network))
            if network:
                print("Lab", NETWORK_LAB)
                print("Profile", network_profile(db, Path("examples")))
        elif args.command == "network-admin":
            bootstrap_network_admin(db, args.staff)
            print("Network lab admin", args.staff)
        else:
            enroll(db, instance, TOKEN, rotate=args.command == "rotate")
    print("Moodle instance", instance)


if __name__ == "__main__":
    main()
