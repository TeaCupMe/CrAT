"""Dedicated, single-use hardware control for the reviewed PA1 reference only."""

from uuid import UUID

from sqlalchemy import Connection, text

from crat_contracts.attempts import AnalysisVersion, Attempt

from .content import Content
from .rest import ApiProblem

LAB = UUID("b225b74f-fa25-4c34-8b3d-55ba8e5f5c18")
TITLE = "CrAT · BlackPill PA1 · физический контроль BRR136"
IMAGE = "469193978cdb9c75dac067731577f15ce8eda3737651ab69ddf1eaf188791d16"
SIZE = 972
SCENARIO = "7ee06bd04a24ecb953ebf564ed343305fe5f5bc60bbe10a1db02f62449e2c8e2"
PROFILE = "550a88a0a02ba2be5d9e724c57622b10e21c113f9e69d29db4463c9b5f2236b6"
RUBRIC = "3fb85baa090af7d14f52cc86b24dc092443ae25651de819874d72d1fff708e41"
ALGORITHMS = {
    key: AnalysisVersion(function=key, version="1.0.0-pa1.1")
    for key in ("gpio_window", "uart_line")
}
DRIVERS = {"probe": "linux.openocd_jlink", "serial": "linux.cp210x", "host_gpio": "linux.gpio_v2"}


def pinned(db: Connection, check_id: UUID, profile_id: UUID | None = None) -> bool:
    config = db.execute(
        text("""
        SELECT profile_id FROM pa1_control WHERE check_version_id=:check
    """),
        {"check": check_id},
    ).one_or_none()
    if not config or (profile_id is not None and config.profile_id != profile_id):
        return False
    content = Content(db)
    check = content.check_version(check_id)
    return (
        check.scenario.sha256 == SCENARIO
        and check.rubric.sha256 == RUBRIC
        and check.analysis == tuple(ALGORITHMS.values())
        and content.version(config.profile_id).reference().sha256 == PROFILE
    )


def authorized(db: Connection, staff: UUID) -> bool:
    return bool(
        db.scalar(
            text("""
        SELECT 1 FROM lab_members WHERE lab_id=:lab AND staff_id=:staff
          AND roles && ARRAY['admin','engineer'] FOR SHARE
    """),
            {"lab": LAB, "staff": staff},
        )
    )


def require_permit(db: Connection, bench: UUID, *, running: bool = False) -> Attempt:
    from .attempts import load_attempt

    row = db.execute(
        text("""
        SELECT p.attempt_id,p.actor_id,b.profile_id,a.check_version_id
        FROM pa1_permits p JOIN runner_benches b USING(bench_id)
        JOIN submission_inputs i USING(attempt_id)
        JOIN assignment_bindings a USING(instance_id,binding_id)
        JOIN attempts t ON t.id=i.attempt_id
        WHERE p.bench_id=:bench AND b.mode='physical' AND b.lab_id=:lab AND a.lab_id=:lab
          AND p.expires_at>clock_timestamp() AND t.status=:status
          AND NOT EXISTS (SELECT FROM submission_conflicts WHERE attempt_id=p.attempt_id)
        FOR UPDATE OF t
    """),
        {"bench": bench, "lab": LAB, "status": "RUNNING" if running else "QUEUED"},
    ).one_or_none()
    if not row or not authorized(db, row.actor_id):
        raise ApiProblem(403, "forbidden")
    attempt = load_attempt(db, row.attempt_id)
    data = attempt.submission
    if (
        not pinned(db, row.check_version_id, row.profile_id)
        or data.check_version_id != row.check_version_id
        or data.firmware.sha256 != IMAGE
        or data.firmware.size_bytes != SIZE
    ):
        raise ApiProblem(403, "forbidden")
    return attempt


def expire_permits(db: Connection) -> None:
    # Only untouched assignments. An ongoing run is still governed by its lease.
    db.execute(
        text("""
        UPDATE attempts a SET status='TECHNICAL_ERROR',
            feedback='Истёк срок разового допуска к физическому стенду.'
        FROM pa1_permits p WHERE p.attempt_id=a.id AND a.status='QUEUED'
          AND p.expires_at<=clock_timestamp()
    """)
    )
