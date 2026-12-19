"""K6 queue operations. Each call uses the caller's short PostgreSQL transaction."""

from collections.abc import Callable
from datetime import datetime, timedelta
from uuid import UUID, uuid4

from sqlalchemy import Connection, text

from crat_contracts.api import RunSnapshot
from crat_contracts.attempts import Attempt, AttemptStatus
from crat_contracts.jobs import (
    RETRYABLE,
    JobError,
    JobRequest,
    JobSnapshot,
    Maintenance,
    PeriodicKind,
    PrimaryEvaluation,
)
from crat_contracts.runs import RunStatus

from .grading import ENGINE_VERSION


class JobConflict(Exception):
    """A logical action already has different inputs or cannot be restarted."""


class LeaseLost(Exception):
    """The worker must discard its result."""


type Effect = Callable[[Connection, JobSnapshot], None]


def primary_request(snapshot: RunSnapshot, attempt: Attempt) -> JobRequest:
    """Build from the persisted acceptance and submission, never from the current rubric."""
    run = snapshot.run
    if (
        run.status != RunStatus.COMPLETED
        or not snapshot.receipt
        or run.origin.type != "STUDENT"
        or run.origin.attempt_id != attempt.id
        or attempt.status != AttemptStatus.EVALUATING
    ):
        raise ValueError("Expected a completed student run for this evaluating attempt")
    return JobRequest(
        schema_version="1.0",
        payload=PrimaryEvaluation(
            kind="evaluate",
            receipt=snapshot.receipt,
            attempt_id=attempt.id,
            check_version_id=attempt.submission.check_version_id,
            engine_version=ENGINE_VERSION,
        ),
    )


def _duration(seconds: int) -> timedelta:
    if seconds <= 0:
        raise ValueError("Duration must be positive")
    return timedelta(seconds=seconds)


class Jobs:
    def __init__(self, db: Connection):
        if not db.in_transaction():
            raise RuntimeError("Job operations require an open transaction")
        self.db = db

    def _one(self, statement: str, **values: object) -> JobSnapshot | None:
        row = self.db.execute(text(statement), values).mappings().one_or_none()
        if row is None:
            return None
        return JobSnapshot.model_validate({"schema_version": "1.0", **row})

    def get(self, job_id: UUID) -> JobSnapshot:
        job = self._one("SELECT * FROM background_jobs WHERE id=:id", id=job_id)
        if not job:
            raise KeyError(job_id)
        return job

    def enqueue(self, request: JobRequest, *, max_tries: int = 3) -> JobSnapshot:
        key = request.payload.key
        job = self._one(
            """
            INSERT INTO background_jobs (id,job_key,request,max_tries)
            VALUES (:id,:key,CAST(:request AS jsonb),:limit)
            ON CONFLICT (job_key) DO NOTHING RETURNING *
        """,
            id=uuid4(),
            key=key,
            request=request.model_dump_json(),
            limit=max_tries,
        )
        if job:
            return job
        previous = self._one("SELECT * FROM background_jobs WHERE job_key=:key", key=key)
        if not previous or previous.request != request:
            raise JobConflict(key)
        return previous

    def schedule(self, kind: PeriodicKind, *, every_seconds: int) -> JobSnapshot:
        """One sweep per UTC slot. After downtime a sweep covers all overdue records."""
        slot: datetime = self.db.execute(
            text("""
            SELECT date_bin(:period,clock_timestamp(),TIMESTAMPTZ '1970-01-01 00:00:00+00')
        """),
            {"period": _duration(every_seconds)},
        ).scalar_one()
        return self.enqueue(
            JobRequest(schema_version="1.0", payload=Maintenance(kind=kind, slot=slot))
        )

    def claim(
        self, worker_id: UUID, *, seconds: int = 60, kind: str | None = None
    ) -> JobSnapshot | None:
        return self._one(
            """
            WITH ready AS (
                SELECT id FROM background_jobs
                WHERE status IN ('PENDING','RETRY_WAIT') AND available_at <= statement_timestamp()
                AND (CAST(:kind AS text) IS NULL OR request->'payload'->>'kind'=:kind)
                ORDER BY available_at,id LIMIT 1 FOR UPDATE SKIP LOCKED
            )
            UPDATE background_jobs AS j SET status='RUNNING', tries=tries+1,
                worker_id=:worker, token=:token, expires_at=clock_timestamp()+:duration
            FROM ready WHERE j.id=ready.id RETURNING j.*
        """,
            worker=worker_id,
            kind=kind,
            token=uuid4(),
            duration=_duration(seconds),
        )

    def _lock(self, job_id: UUID, token: UUID) -> JobSnapshot:
        # Read the DB clock *after* waiting for the row, not at transaction start.
        job = self._one(
            """
            SELECT * FROM background_jobs WHERE id=:id AND token=:token FOR UPDATE
        """,
            id=job_id,
            token=token,
        )
        if (
            not job
            or not job.expires_at
            or job.expires_at <= self.db.scalar(text("SELECT clock_timestamp()"))
        ):
            raise LeaseLost(job_id)
        return job

    def renew(self, job_id: UUID, token: UUID, *, seconds: int = 60) -> JobSnapshot:
        self._lock(job_id, token)
        job = self._one(
            """
            UPDATE background_jobs SET expires_at=greatest(expires_at,clock_timestamp()+:duration)
            WHERE id=:id AND expires_at>clock_timestamp() RETURNING *
        """,
            id=job_id,
            duration=_duration(seconds),
        )
        if not job:
            raise LeaseLost(job_id)
        return job

    def complete(self, job_id: UUID, token: UUID, apply: Effect) -> JobSnapshot:
        """Commit local effects and follow-up work together. No external calls inside apply."""
        with self.db.begin_nested():
            current = self._lock(job_id, token)
            apply(self.db, current)
            job = self._one(
                """
                UPDATE background_jobs SET status='SUCCEEDED', last_error=NULL,
                    worker_id=NULL, token=NULL, expires_at=NULL
                WHERE id=:id AND token=:token AND expires_at>clock_timestamp() RETURNING *
            """,
                id=job_id,
                token=token,
            )
            if not job:
                raise LeaseLost(job_id)
            return job

    def _failure(self, job: JobSnapshot, error: JobError, on_terminal: Effect) -> JobSnapshot:
        retry = error in RETRYABLE and job.tries < job.max_tries
        delay = min(300, 5 * 2 ** (job.tries - 1)) if retry else 0
        result = self._one(
            """
            UPDATE background_jobs SET status=:status, last_error=:error,
                worker_id=NULL, token=NULL, expires_at=NULL, available_at=clock_timestamp()+:delay
            WHERE id=:id AND token=:token RETURNING *
        """,
            id=job.id,
            token=job.token,
            status="RETRY_WAIT" if retry else "FAILED",
            error=error,
            delay=timedelta(seconds=delay),
        )
        if not result:
            raise LeaseLost(job.id)
        if not retry:
            on_terminal(self.db, result)
        return result

    def fail(self, job_id: UUID, token: UUID, error: JobError, on_terminal: Effect) -> JobSnapshot:
        with self.db.begin_nested():
            return self._failure(self._lock(job_id, token), error, on_terminal)

    def recover_one(self, on_terminal: Effect, *, kind: str | None = None) -> JobSnapshot | None:
        """Scheduler handles a lost worker even when it held the last allowed try."""
        with self.db.begin_nested():
            expired = self._one(
                """
                SELECT * FROM background_jobs
                WHERE status='RUNNING' AND expires_at<=statement_timestamp()
                AND (CAST(:kind AS text) IS NULL OR request->'payload'->>'kind'=:kind)
                ORDER BY expires_at,id LIMIT 1 FOR UPDATE SKIP LOCKED
            """,
                kind=kind,
            )
            return self._failure(expired, "lease_expired", on_terminal) if expired else None

    def restart(self, job_id: UUID, generation: int, on_restart: Effect) -> JobSnapshot:
        """Authorized administrative command. Keep the original input and logical key."""
        with self.db.begin_nested():
            result = self._one(
                """
                UPDATE background_jobs SET status='PENDING', tries=0, generation=generation+1,
                    last_error=NULL, available_at=clock_timestamp()
                WHERE id=:id AND generation=:generation AND status='FAILED' RETURNING *
            """,
                id=job_id,
                generation=generation,
            )
            if not result:
                raise JobConflict(str(job_id))
            on_restart(self.db, result)
            return result
