"""Provision or authorize a single supervised PA1 run on a trusted console."""

import argparse
import json
import os
from hashlib import sha256
from pathlib import Path
from secrets import token_urlsafe
from uuid import UUID, uuid4

from sqlalchemy import Connection, text

from crat_contracts.staff import Login
from crat_scenario import parse_scenario

from . import pa1
from .content import Content, Version
from .database import database
from .documents import Kind
from .lms_catalog import issue_code, publish_check
from .runner_store import issue_invitation, revoke
from .sessions import create_user


def _audit(db: Connection, actor: UUID, action: str, target: UUID, reason: str) -> None:
    db.execute(
        text("""
        INSERT INTO staff_audit(actor_id,lab_id,action,object_id,reason)
        VALUES(:staff,:lab,:action,:id,:reason)
    """),
        {"staff": actor, "lab": pa1.LAB, "action": action, "id": target, "reason": reason},
    )


def provision(db: Connection, staff: UUID, examples: Path) -> UUID:
    db.execute(text("SELECT pg_advisory_xact_lock(152495604)"))
    params = {"staff": staff, "lab": pa1.LAB, "title": pa1.TITLE}
    if not db.scalar(
        text("SELECT can_create_laboratory FROM staff_users WHERE id=:staff FOR SHARE"), params
    ):
        raise ValueError("Требуется локальная учётная запись с правом создания лабораторий")
    existing = db.scalar(text("SELECT check_version_id FROM pa1_control"))
    if existing:
        if not pa1.authorized(db, staff) or not pa1.pinned(db, existing):
            raise ValueError("Проверьте права и опубликованные версии")
        return existing
    if not db.scalar(
        text("""
        INSERT INTO laboratories(id,name) VALUES(:lab,:title) ON CONFLICT DO NOTHING RETURNING id
    """),
        params,
    ):
        raise ValueError("UUID физической лаборатории занят")
    db.execute(
        text("""
        INSERT INTO lab_members(lab_id,staff_id,roles)
        VALUES (:lab,:staff,ARRAY['admin','engineer'])
    """),
        params,
    )
    content = Content(db)

    def publish(kind: Kind, source: str) -> Version:
        draft = content.create(kind, source)
        return content.publish(draft.item_id, expected_revision=1, comment=pa1.TITLE)

    def source(path: str, digest: str) -> str:
        value = (examples / path).read_text("utf8")
        if sha256(value.encode()).hexdigest() != digest:
            raise ValueError(f"Не совпадает SHA-256 файла {path}")
        return value

    profile = publish("hardware_profile", source("profiles/blackpill_basic.yaml", pa1.PROFILE))
    scenario = publish("scenario", source("scenarios/uart_gpio_control_f411.yaml", pa1.SCENARIO))
    rubric = publish("rubric", source("rubrics/pa1_functional.yaml", pa1.RUBRIC))
    requirements = publish(
        "hardware_requirements", parse_scenario(scenario.source_yaml).requirements.model_dump_json()
    )
    check = publish(
        "check",
        json.dumps(
            {
                "schema_version": "1.0",
                "kind": "check",
                "scenario_version_id": str(scenario.id),
                "rubric_version_id": str(rubric.id),
                "requirements_version_id": str(requirements.id),
                "analysis": [a.model_dump() for a in pa1.ALGORITHMS.values()],
            }
        ),
    )
    db.execute(
        text("""
        INSERT INTO pa1_control(check_version_id,profile_id) VALUES(:check,:profile)
    """),
        {"check": check.id, "profile": profile.id},
    )
    publish_check(db, pa1.LAB, check.id, pa1.TITLE, public_criteria=("responses", "transitions"))
    _audit(
        db,
        staff,
        "provisionPhysicalCheck",
        check.id,
        "Первичный допуск оператора PA1 и публикация в Moodle",
    )
    return check.id


def _secret(path: Path, value: str) -> None:
    with os.fdopen(
        os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w", encoding="ascii"
    ) as output:
        output.write(value)
        output.flush()
        os.fsync(output.fileno())


def teacher(db: Connection, actor: UUID, instance: UUID, output: Path) -> tuple[UUID, str]:
    """Create an isolated login. Never claim an existing account or reuse its Moodle link."""
    if not db.scalar(
        text("""
        SELECT 1 FROM lab_members m WHERE m.staff_id=:actor AND m.lab_id=:lab
          AND 'admin'=ANY(m.roles) AND EXISTS(SELECT FROM pa1_control)
          AND EXISTS(SELECT FROM lms_keys WHERE instance_id=:instance)
        FOR SHARE OF m
    """),
        {"actor": actor, "lab": pa1.LAB, "instance": instance},
    ):
        raise ValueError("Требуются администратор физической лаборатории и настроенная LMS")
    output.mkdir(mode=0o700)
    login = Login(
        schema_version="1.0", username="pa1-" + uuid4().hex[:16], password=token_urlsafe(32)
    )
    user = create_user(db, login, "Преподаватель демонстрации PA1")
    db.execute(
        text("""
        INSERT INTO lab_members(lab_id,staff_id,roles) VALUES(:lab,:staff,ARRAY['teacher'])
    """),
        {"lab": pa1.LAB, "staff": user},
    )
    _audit(db, actor, "createPhysicalTeacher", user, "Отдельный преподаватель демонстрации")
    _secret(output / "password", login.password)
    _secret(output / "code", issue_code(db, instance, user))
    return user, login.username


def invite(db: Connection, staff: UUID, attempt: UUID, reason: str) -> tuple[UUID, str]:
    if (
        not reason.strip()
        or "\x00" in reason
        or len(reason) > 1024
        or not pa1.authorized(db, staff)
    ):
        raise ValueError("Требуются основание и права инженера в физической лаборатории")
    db.execute(text("SELECT pg_advisory_xact_lock(152495604)"))
    pa1.expire_permits(db)
    if db.scalar(
        text("""
        SELECT 1 FROM pa1_permits p JOIN runner_benches b USING(bench_id)
        WHERE p.attempt_id=:attempt OR (p.expires_at>clock_timestamp()
            AND (b.invite_digest IS NOT NULL OR b.token_digest IS NOT NULL)
            AND NOT EXISTS (SELECT FROM runner_runs r WHERE r.bench_id=p.bench_id
                             AND r.status IN ('COMPLETED','EXPIRED','FAILED','CANCELLED')))
        OR EXISTS (SELECT FROM runner_runs r WHERE r.mode='physical'
            AND r.status IN ('ASSIGNED','PREPARING','FLASHING','EXECUTING','UPLOADING'))
    """),
        {"attempt": attempt},
    ):
        raise ValueError("Допуск уже выдан или стенд занят")
    profile = db.scalar(
        text("""
        SELECT c.profile_id FROM pa1_control c JOIN assignment_bindings a USING(check_version_id)
        JOIN submission_inputs i USING(instance_id,binding_id) JOIN attempts t ON t.id=i.attempt_id
        WHERE t.id=:attempt AND t.status='QUEUED' AND a.lab_id=:lab
          AND i.metadata->'firmware'->>'sha256'=:digest
          AND NOT EXISTS(SELECT FROM submission_conflicts WHERE attempt_id=t.id)
        FOR UPDATE OF t
    """),
        {"attempt": attempt, "lab": pa1.LAB, "digest": pa1.IMAGE},
    )
    if not profile:
        raise ValueError("Нужна ожидающая контрольная сдача PA1 из Moodle")
    bench = uuid4()
    token = issue_invitation(db, bench, pa1.LAB, profile, mode="physical")
    db.execute(
        text("""
        INSERT INTO pa1_permits(attempt_id,bench_id,actor_id,issued_at,expires_at)
        VALUES (:attempt,:bench,:staff,statement_timestamp(),
                statement_timestamp()+interval '15 minutes')
    """),
        {"attempt": attempt, "bench": bench, "staff": staff},
    )
    pa1.require_permit(db, bench)
    _audit(db, staff, "permitPhysicalRun", attempt, reason)
    return bench, token


def cancel(db: Connection, staff: UUID, bench: UUID, reason: str) -> None:
    if (
        not reason.strip()
        or "\x00" in reason
        or len(reason) > 1024
        or not pa1.authorized(db, staff)
    ):
        raise ValueError("Проверьте права и основание")
    attempt = db.scalar(
        text("SELECT attempt_id FROM pa1_permits WHERE bench_id=:bench"), {"bench": bench}
    )
    if not attempt:
        raise ValueError("Неизвестный допуск")
    revoke(db, bench)
    db.execute(
        text("""
        UPDATE attempts SET status='TECHNICAL_ERROR',feedback='Разовый допуск отозван.'
        WHERE id=:id AND status='QUEUED'
    """),
        {"id": attempt},
    )
    _audit(db, staff, "revokePhysicalRun", attempt, reason)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("provision").add_argument("staff", type=UUID)
    new_teacher = commands.add_parser("teacher")
    new_teacher.add_argument("staff", type=UUID)
    new_teacher.add_argument("output", type=Path)
    grant = commands.add_parser("invite")
    grant.add_argument("staff", type=UUID)
    grant.add_argument("attempt", type=UUID)
    grant.add_argument("output", type=Path)
    grant.add_argument("--reason", required=True)
    stop = commands.add_parser("revoke")
    stop.add_argument("staff", type=UUID)
    stop.add_argument("bench", type=UUID)
    stop.add_argument("--reason", required=True)
    args = parser.parse_args()
    try:
        with database().begin() as db:
            if args.command == "provision":
                print("Lab", pa1.LAB, "Check", provision(db, args.staff, Path("examples")))
            elif args.command == "teacher":
                user, username = teacher(
                    db, args.staff, UUID(os.environ["CRAT_MOODLE_INSTANCE"]), args.output
                )
                print("Teacher", user, "Login", username)
            elif args.command == "invite":
                bench, token = invite(db, args.staff, args.attempt, args.reason)
                _secret(args.output, token)
                print(
                    "Bench",
                    bench,
                    "Profile SHA256",
                    pa1.PROFILE,
                    "Permit expires",
                    db.scalar(
                        text("SELECT expires_at FROM pa1_permits WHERE bench_id=:id"), {"id": bench}
                    ),
                )
            else:
                cancel(db, args.staff, args.bench, args.reason)
    except (ValueError, OSError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
