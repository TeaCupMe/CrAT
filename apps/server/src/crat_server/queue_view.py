"""Read-only technical queue projection. Selection and leases remain exclusively in K2."""

from collections.abc import Iterator
from dataclasses import dataclass
from functools import cache
from hashlib import sha256
from uuid import UUID

from sqlalchemy import Connection, RowMapping, text

from crat_contracts import staff
from crat_contracts.bundle import requires_phase_journal
from crat_contracts.hardware import HardwareRequirements
from crat_contracts.rest import PageQuery
from crat_contracts.scenario import Scenario
from crat_runner.demo import DEMO_LAB_ID, samples
from crat_scenario.hardware import get_platform

from . import pa1
from .pagination import Position
from .runner_store import ACTIVE, TIMING, Capacity


class QueueQuery(PageQuery):
    state: staff.QueueState | None = None
    work_id: UUID | None = None
    binding_id: UUID | None = None
    bench_id: UUID | None = None


# No Moodle identities, details of private TEST scenarios or credentials in the projection.
# A single snapshot for pending + assigned excludes a duplicate work item across a claim.
QUEUE = f"""
WITH pending AS (
    SELECT a.id,a.id AS work_id,i.binding_id,NULL::uuid AS bench_id,
           'STUDENT' AS origin,'QUEUED' AS state,NULL::text AS run_status,a.queued_at AS since,
           b.check_version_id,i.metadata->'firmware'->>'sha256' AS digest,
           a.available_at>statement_timestamp() AS backoff,
           EXISTS(
               SELECT 1 FROM submission_inputs old JOIN attempts prev ON prev.id=old.attempt_id
               WHERE (old.instance_id,old.assignment_id,old.student_id)
                   = (i.instance_id,i.assignment_id,i.student_id)
                 AND (prev.status IN ('RUNNING','EVALUATING') OR (
                     prev.status='QUEUED' AND (old.submitted_at,old.registration,old.attempt_id)
                         < (i.submitted_at,i.registration,i.attempt_id)
                 ))
           ) AS previous, NULL::uuid AS profile_id,NULL::jsonb AS channels,false AS phases
    FROM attempts a JOIN submission_inputs i ON i.attempt_id=a.id
    JOIN assignment_bindings b USING(instance_id,binding_id)
    WHERE :waiting AND a.status='QUEUED' AND b.lab_id=:lab
    UNION ALL
    SELECT t.id,t.id,NULL,t.bench_id,'TEST','QUEUED',NULL,t.created_at,NULL,NULL,
           false,false,t.profile_id,t.channels,t.phase_journal
    FROM test_requests t WHERE :waiting AND t.status='PENDING' AND t.lab_id=:lab
), assigned AS (
    SELECT r.id,coalesce(r.attempt_id,r.test_id),i.binding_id,r.bench_id,
           CASE WHEN r.test_id IS NULL THEN 'STUDENT' ELSE 'TEST' END,
           CASE WHEN r.{ACTIVE} THEN 'ACTIVE' ELSE 'HISTORY' END,
           r.status,CAST(r.assignment->'run'->>'assigned_at' AS timestamptz),
           NULL::uuid,NULL,false,false,NULL::uuid,NULL::jsonb,false
    FROM runner_runs r JOIN runner_benches b USING(bench_id)
    LEFT JOIN submission_inputs i ON i.attempt_id=r.attempt_id
    WHERE b.lab_id=:lab AND
      ((:active AND r.{ACTIVE}) OR (:history AND NOT (r.{ACTIVE})))
      AND (CAST(:bench AS uuid) IS NULL OR r.bench_id=:bench)
), combined AS (SELECT * FROM pending UNION ALL SELECT * FROM assigned)
SELECT * FROM combined
WHERE (CAST(:work AS uuid) IS NULL OR work_id=:work)
  AND (CAST(:binding AS uuid) IS NULL OR binding_id=:binding)
  AND (CAST(:since AS timestamptz) IS NULL OR (since,id)<(:since,:cursor_id))
ORDER BY since DESC,id DESC LIMIT :size
"""


@dataclass(frozen=True)
class Match:
    compatible: set[UUID]
    available: int
    digests: set[str] | None = None


def _waiting(row: RowMapping, match: Match, bench: UUID | None) -> staff.QueueEntry | None:
    if bench and bench not in match.compatible:
        return None
    if match.digests is not None and row["digest"] not in match.digests:
        reason = "VIRTUAL_ONLY"
    elif row["previous"]:
        reason = "PREVIOUS"
    elif row["backoff"]:
        reason = "BACKOFF"
    elif not match.compatible:
        reason = "NO_MATCH"
    elif match.available == 0:
        reason = "UNAVAILABLE"
    else:
        reason = "READY"
    return staff.QueueEntry(
        id=row["id"],
        work_id=row["work_id"],
        binding_id=row["binding_id"],
        bench_id=row["bench_id"],
        origin=row["origin"],
        state="QUEUED",
        run_status=None,
        since=row["since"],
        compatible=len(match.compatible),
        available=match.available,
        reason=reason,
    )


def entries(
    db: Connection,
    lab: UUID,
    query: QueueQuery,
    point: Position | None = None,
    *,
    monitor: bool = False,
) -> Iterator[staff.QueueEntry]:
    if lab == DEMO_LAB_ID:
        return
    waiting = query.state in (None, "QUEUED")
    capacity = Capacity(db, {lab} if waiting else set())

    @cache
    def student(check: UUID) -> Match:
        row = db.execute(
            text("""
            SELECT r.document_jsonb,s.document_jsonb,coalesce(t.queue_tags,'{}')
            FROM published_versions c JOIN published_versions r ON r.id=c.requirements_version_id
            JOIN published_versions s ON s.id=c.scenario_version_id
            LEFT JOIN lms_checks t ON t.lab_id=:lab AND t.check_version_id=c.id
            WHERE c.id=:check
        """),
            {"lab": lab, "check": check},
        ).one()
        requirements = HardwareRequirements.model_validate(row[0])
        compatible, available = capacity.match(
            lab,
            requirements,
            phase_journal=requires_phase_journal(Scenario.model_validate(row[1])),
            required_tags=frozenset(row[2]),
        )
        platform = get_platform(requirements.target.platform)
        return Match(
            compatible,
            available,
            {sha256(image).hexdigest() for image in samples(platform).values()},
        )

    params = {
        "lab": lab,
        "work": query.work_id,
        "binding": query.binding_id,
        "bench": query.bench_id,
        "waiting": waiting,
        "active": query.state in (None, "ACTIVE"),
        "history": query.state == "HISTORY" or (not query.state and query.work_id is not None),
        "since": point.created_at if point else None,
        "cursor_id": point.id if point else None,
        "size": None if monitor or query.bench_id and waiting else query.limit + 1,
    }
    with db.execute(text(QUEUE).execution_options(yield_per=100), params) as result:
        for row in result.mappings():
            if row["state"] != "QUEUED":
                yield staff.QueueEntry(
                    id=row["id"],
                    work_id=row["work_id"],
                    binding_id=row["binding_id"],
                    bench_id=row["bench_id"],
                    origin=row["origin"],
                    state=row["state"],
                    run_status=row["run_status"],
                    since=row["since"],
                    compatible=None,
                    available=None,
                    reason=None,
                )
                continue
            if lab == pa1.LAB:
                # The reserved bench never counts toward shared capacity and a
                # permit for a different submission cannot make this work ready.
                permit = db.execute(
                    text("""
                    SELECT b.bench_id,b.heartbeat,b.heartbeat_at>=clock_timestamp()
                       - make_interval(secs=>:ttl) AS fresh
                    FROM pa1_permits p JOIN runner_benches b USING(bench_id)
                    WHERE p.attempt_id=:id AND p.expires_at>clock_timestamp()
                       AND b.mode='physical' AND b.token_digest IS NOT NULL
                """),
                    {"id": row["work_id"], "ttl": TIMING.offline_seconds},
                ).one_or_none()
                ready = bool(
                    permit
                    and permit.fresh
                    and permit.heartbeat
                    and permit.heartbeat["state"] == "READY"
                    and permit.heartbeat["self_test"] == "PASSED"
                )
                match = Match({permit.bench_id} if permit else set(), int(ready))
            elif row["origin"] == "TEST":
                match = Match(
                    *capacity.trial(
                        lab, row["profile_id"], row["bench_id"], row["channels"], row["phases"]
                    )
                )
            else:
                match = student(row["check_version_id"])
            entry = _waiting(row, match, query.bench_id)
            if entry is not None:
                yield entry
