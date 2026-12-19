"""Retention policy is evaluated under the same work lock as grading and K2 transitions."""

import os
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid5

from sqlalchemy import Connection, text

from crat_contracts import staff

from .attempts import load_attempt
from .recalculations import lock_grades
from .rest import ApiProblem
from .saved_source import saved_source


def _duration(name: str, default: int, limit: int) -> int:
    number = int(os.getenv(name, str(default)))
    if not 1 <= number <= limit:
        raise ValueError(f"{name} must be between 1 and {limit}")
    return number


def enabled() -> bool:
    return os.getenv("CRAT_RETENTION_ENABLED") == "1"


@dataclass(frozen=True)
class Policy:
    student_years: int
    test_days: int
    diagnostic_days: int

    @classmethod
    def configured(cls) -> "Policy":
        return cls(
            _duration("CRAT_STUDENT_RETENTION_YEARS", 1, 100),
            _duration("CRAT_TEST_RETENTION_DAYS", 90, 36500),
            _duration("CRAT_DIAGNOSTIC_RETENTION_DAYS", 30, 36500),
        )

    def anniversary(self, stamp: datetime) -> datetime:
        utc = stamp.astimezone(UTC)
        try:
            return utc.replace(year=utc.year + self.student_years)
        except ValueError:
            return utc.replace(year=utc.year + self.student_years, day=28)


@dataclass(frozen=True)
class Owner:
    id: UUID
    test: bool

    @property
    def table(self) -> str:
        return "test_requests" if self.test else "attempts"

    @property
    def reference(self) -> str:
        return "test_id" if self.test else "attempt_id"

    def lock(self, db: Connection, *, write: bool) -> None:
        mode = "UPDATE" if write else "SHARE"
        if not db.scalar(
            text(f"SELECT 1 FROM {self.table} WHERE id=:id FOR {mode}"), {"id": self.id}
        ):
            raise ApiProblem(404, "not_found")

    def advance(self, db: Connection) -> None:
        db.execute(
            text(f"""
            UPDATE {self.table} SET retention_revision=retention_revision+1 WHERE id=:id
        """),
            {"id": self.id},
        )


@dataclass(frozen=True)
class Material:
    item: staff.RetentionItem
    files: tuple[UUID, ...]
    manifest: UUID | None = None
    local: bool = False


@dataclass(frozen=True)
class Plan:
    view: staff.RetentionView
    materials: tuple[Material, ...]

    def due(self, stamp: datetime) -> list[Material]:
        return [
            m
            for m in self.materials
            if m.item.deleted_at is None
            and not m.item.reason_code
            and m.item.expires_at
            and m.item.expires_at <= stamp
        ]


def _student_status(
    db: Connection, key: UUID, status: str
) -> tuple[staff.RetentionReason | None, bool]:
    if status in ("QUEUED", "RUNNING", "EVALUATING"):
        return "in_progress", False
    if db.scalar(
        text("""
       SELECT 1 FROM lms_results r WHERE r.attempt_id=:id AND r.conflict_id IS NOT NULL
         AND NOT EXISTS(SELECT 1 FROM lms_results s WHERE s.resolution_id=r.conflict_id)
       UNION ALL SELECT 1 FROM submission_conflicts WHERE attempt_id=:id
       UNION ALL SELECT 1 FROM moodle_grade_approvals
         WHERE attempt_id=:id AND expires_at>clock_timestamp()
       LIMIT 1
    """),
        {"id": key},
    ):
        return "dispute", False
    state = lock_grades(db, (key,), write=False)[key]
    if state["manual"]:
        return "manual", False
    if db.scalar(
        text("""
        SELECT 1 FROM background_jobs j WHERE j.status IN ('PENDING','RUNNING','RETRY_WAIT')
        AND (j.request->'payload'->>'attempt_id'=CAST(:id AS text)
          OR EXISTS (SELECT FROM staff_recalculations r
              WHERE r.job_id=j.id AND :id=ANY(r.attempt_ids)))
        LIMIT 1
    """),
        {"id": key},
    ):
        return "recalculating", False
    if status != "COMPLETED":
        return "not_final", False
    try:
        saved_source(db, load_attempt(db, key))
    except (ValueError, KeyError, ApiProblem):
        return "unverified", False
    if not db.scalar(
        text("""
        SELECT 1 FROM attempts a JOIN lms_results l ON l.attempt_id=a.id
        AND l.revision=(a.grade->>'revision')::bigint
        WHERE a.id=:id AND l.grade=a.grade AND l.acknowledged_at IS NOT NULL
    """),
        {"id": key},
    ):
        return "delivery_pending", False
    return None, True


def plan(db: Connection, owner: Owner, policy: Policy) -> Plan:
    """Acquire the owner lock first; use fresh statements after each blocked transition."""
    params = {"id": owner.id}
    if owner.test:
        row = db.execute(
            text("""
            SELECT lab_id,protected,retention_revision,firmware_id,status,closed_at
            FROM test_requests WHERE id=:id
        """),
            params,
        ).one()
        expiry = (row.closed_at + timedelta(days=policy.test_days)) if row.closed_at else None
        reason: staff.RetentionReason | None = (
            None if row.status in ("SUCCEEDED", "FAILED") and expiry else "in_progress"
        )
        recalculate = False
    else:
        row = db.execute(
            text("""
            SELECT b.lab_id,a.protected,a.retention_revision,i.firmware_id,a.status,
                   i.instance_id,b.course_id
            FROM attempts a JOIN submission_inputs i ON i.attempt_id=a.id
            JOIN assignment_bindings b USING(instance_id,binding_id) WHERE a.id=:id
        """),
            params,
        ).one()
        ended = db.scalar(
            text("""
            SELECT ended_at FROM retention_courses WHERE lab_id=:lab AND instance_id=:instance
               AND course_id=:course FOR SHARE
        """),
            {"lab": row.lab_id, "instance": row.instance_id, "course": row.course_id},
        )
        expiry = policy.anniversary(ended) if ended else None
        reason, recalculate = _student_status(db, owner.id, row.status)
        if reason is None and not ended:
            reason = "no_course_end"
    runs = db.execute(
        text(f"""
        SELECT r.id,r.status,r.closed_at,m.artifact_id
        FROM runner_runs r LEFT JOIN runner_manifests m ON m.run_id=r.id
        WHERE r.{owner.reference}=:id ORDER BY r.number,r.id
    """),
        params,
    ).all()
    if any(r.status not in ("FAILED", "EXPIRED", "CANCELLED", "COMPLETED") for r in runs):
        reason, recalculate = "in_progress", False
    if row.protected:
        reason = "protected"
    removed = {
        (ev.kind, ev.run_id): ev
        for ev in db.execute(
            text(f"""
        SELECT kind,run_id,deleted_at,expires_at FROM retention_events WHERE {owner.reference}=:id
    """),
            params,
        )
    }
    materials: list[Material] = []

    def include(
        kind: staff.RetentionKind,
        run: UUID | None,
        files: tuple[UUID, ...],
        cutoff: datetime | None,
        held: staff.RetentionReason | None,
        *,
        manifest: UUID | None = None,
        local: bool = False,
    ) -> None:
        deleted = removed.get((kind, run))
        item = staff.RetentionItem(
            kind=kind,
            run_id=run,
            expires_at=deleted.expires_at if deleted else cutoff,
            deleted_at=deleted.deleted_at if deleted else None,
            reason_code=None if deleted else held,
        )
        materials.append(Material(item, files, manifest, local))

    include("firmware", None, (row.firmware_id,), expiry, reason)
    if not owner.test and db.scalar(
        text("SELECT 1 FROM virtual_runs WHERE attempt_id=:id"), params
    ):
        include("measurements", uuid5(owner.id, "virtual-run"), (), expiry, reason, local=True)
    for run in runs:
        if not run.artifact_id:
            continue
        files = (
            run.artifact_id,
            *db.scalars(
                text("""
            SELECT artifact_id FROM runner_parts WHERE run_id=:run ORDER BY artifact_id
        """),
                {"run": run.id},
            ),
        )
        if run.status in ("FAILED", "EXPIRED", "CANCELLED") and run.closed_at:
            # Only never-accepted diagnostic uploads get the short window.
            hold = reason
            if reason == "no_course_end" or (
                reason == "not_final" and row.status == "TECHNICAL_ERROR"
            ):
                hold = None
            include(
                "diagnostics",
                run.id,
                files,
                run.closed_at + timedelta(days=policy.diagnostic_days),
                hold,
                manifest=run.artifact_id,
            )
        else:
            include("measurements", run.id, files, expiry, reason, manifest=run.artifact_id)
    view = staff.RetentionView(
        schema_version="1.0",
        lab_id=row.lab_id,
        attempt_id=None if owner.test else owner.id,
        test_id=owner.id if owner.test else None,
        revision=row.retention_revision,
        protected=row.protected,
        can_protect=any(m.item.deleted_at is None for m in materials),
        can_recalculate=recalculate,
        enabled=enabled(),
        artifacts=tuple(m.item for m in materials),
    )
    return Plan(view, tuple(materials))
