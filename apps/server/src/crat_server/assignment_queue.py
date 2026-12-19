"""S3 queue selection. The caller authenticates the bench and owns the transaction."""

from dataclasses import dataclass
from datetime import timedelta
from hashlib import sha256
from uuid import UUID

from sqlalchemy import Connection, text

from crat_contracts.api import Claim, Heartbeat, RunnerTiming
from crat_contracts.attempts import Attempt, VersionRef
from crat_contracts.bundle import requires_phase_journal
from crat_contracts.hardware import GpioLink, HardwareProfile, HardwareRequirements
from crat_contracts.scenario import Scenario
from crat_runner.demo import samples
from crat_scenario.hardware import HardwareError, check_hardware, validate_profile

from . import pa1
from .attempts import load_attempt
from .content import Content
from .instrument_health import Health
from .queue_policy import Offer, best_offer, priority_limit
from .rest import ApiProblem
from .runner_protocol import check_ready


def available_channels(
    hardware: HardwareProfile, heartbeat: Heartbeat, claim: Claim | None = None
) -> dict[str, tuple[str, ...]]:
    """Use the same resolved drivers for capacity reporting and actual assignments."""
    if heartbeat.state != "READY" or heartbeat.self_test != "PASSED":
        return {}
    return {
        i.instrument: i.channels
        for i in heartbeat.instruments
        if i.status == "AVAILABLE"
        and (claim is None or i.instrument in claim.available_instruments)
        and i.instrument in hardware.instruments
        and hardware.instruments[i.instrument].driver == i.driver
    }


@dataclass(frozen=True)
class Participant:
    offer: Offer
    hardware: HardwareProfile
    available: dict[str, tuple[str, ...]]
    protocol: str

    def fits(self, requirements: HardwareRequirements, needs_phases: bool) -> bool:
        if needs_phases and self.protocol != "1.1":
            return False
        try:
            bindings = check_hardware(self.hardware, requirements)
        except HardwareError:
            return False
        return all(b.channel in self.available.get(b.instrument, ()) for b in bindings)


def available_connections(hardware: HardwareProfile, available: dict[str, tuple[str, ...]]) -> int:
    """Count the same channels that check_hardware can actually bind."""
    return sum(
        (link.channel if isinstance(link, GpioLink) else endpoint)
        in available.get(link.instrument, ())
        for endpoint, links in hardware.connections.items()
        for link in links
    )


def _participant(
    bench: UUID,
    order: int,
    tags: frozenset[str],
    hardware: HardwareProfile,
    heartbeat: Heartbeat,
    claim: Claim,
    protocol: str,
) -> Participant:
    available = available_channels(hardware, heartbeat, claim)
    resources = available_connections(hardware, available)
    return Participant(Offer(bench, resources, tags, order), hardware, available, protocol)


def _waiting(db: Connection, lab: UUID, bench: UUID, platform: str) -> list[Participant]:
    rows = db.execute(
        text("""
        SELECT b.bench_id,b.queue_tags,b.heartbeat,b.faults,b.profile_id,b.protocol_version,
               p.document_jsonb,p.version_number,p.sha256,w.ticket,w.request
        FROM runner_waiters w JOIN runner_benches b USING(bench_id,runner_id,heartbeat_at)
        JOIN published_versions p ON p.id=b.profile_id
        WHERE b.lab_id=:lab AND b.bench_id<>:bench AND b.token_digest IS NOT NULL
          AND b.mode='virtual'
          AND NOT b.maintenance AND p.document_jsonb->'target'->>'platform'=:platform
          AND w.expires_at>clock_timestamp() AND w.heartbeat_at+:ttl>clock_timestamp()
          AND NOT EXISTS (SELECT FROM runner_claims c WHERE c.runner_id=w.runner_id
                          AND c.request_id=w.request_id)
          AND NOT EXISTS (SELECT FROM runner_runs r WHERE r.bench_id=b.bench_id
                 AND r.status IN ('ASSIGNED','PREPARING','FLASHING','EXECUTING','UPLOADING'))
          AND NOT EXISTS (SELECT FROM bench_operations o WHERE o.bench_id=b.bench_id
                          AND o.status IN ('PENDING','RUNNING') AND NOT (
                             o.action='self_test' AND o.status='PENDING'
                             AND b.priority_streak>=:quota))
    """),
        {
            "lab": lab,
            "bench": bench,
            "platform": platform,
            "ttl": timedelta(seconds=RunnerTiming().offline_seconds),
            "quota": priority_limit(),
        },
    )
    result: list[Participant] = []
    for row in rows:
        health = Heartbeat.model_validate(row.heartbeat)
        claim = Claim.model_validate(row.request)
        profile = VersionRef(id=row.profile_id, version=row.version_number, sha256=row.sha256)
        try:
            check_ready(health, profile, claim)
        except ApiProblem:
            continue
        result.append(
            _participant(
                row.bench_id,
                row.ticket,
                frozenset(row.queue_tags),
                HardwareProfile.model_validate(row.document_jsonb),
                Health.model_validate(row.faults).effective(health),
                claim,
                row.protocol_version,
            )
        )
    return result


def select_attempt(
    db: Connection,
    lab_id: UUID,
    profile: VersionRef,
    heartbeat: Heartbeat,
    claim: Claim,
    *,
    virtual_queue: bool = False,
    protocol_version: str = "1.0",
    bench_id: UUID | None = None,
    tags: frozenset[str] = frozenset(),
    ticket: int | None = None,
) -> Attempt | None:
    """Lock one compatible FIFO candidate. Persist the run before committing this transaction."""
    if lab_id == pa1.LAB:
        return None
    check_ready(heartbeat, profile, claim)
    try:
        document = Content(db).version(profile.id)
    except KeyError:
        raise ApiProblem(409, "profile_mismatch") from None
    if document.kind != "hardware_profile" or document.reference() != profile:
        raise ApiProblem(409, "profile_mismatch")
    hardware = HardwareProfile.model_validate(document.document_jsonb)
    if bench_id:
        faults = db.scalar(
            text("SELECT faults FROM runner_benches WHERE bench_id=:id"), {"id": bench_id}
        )
        if faults:
            heartbeat = Health.model_validate(faults).effective(heartbeat)
    own = _participant(
        bench_id or UUID(int=0), ticket or 0, tags, hardware, heartbeat, claim, protocol_version
    )
    peers = _waiting(db, lab_id, own.offer.bench, hardware.target.platform) if ticket else []

    # Resolve the original binding even for delayed submissions. Filter DUTs before
    # fetching requirements. An incompatible job must never block another bench.
    candidates = text("""
        SELECT a.id,r.document_jsonb,c.scenario_version_id,coalesce(t.queue_tags,'{}'),
               (SELECT bench_id FROM runner_runs WHERE attempt_id=a.id
                AND status IN ('FAILED','EXPIRED') ORDER BY number DESC LIMIT 1)
        FROM submission_inputs i
        JOIN attempts a ON a.id=i.attempt_id
        JOIN assignment_bindings b USING (instance_id,binding_id)
        JOIN published_versions c ON c.id=b.check_version_id
        JOIN published_versions r ON r.id=c.requirements_version_id
        LEFT JOIN lms_checks t ON t.check_version_id=c.id AND t.lab_id=b.lab_id
        WHERE a.status='QUEUED' AND b.lab_id=:lab AND a.available_at<=clock_timestamp()
        AND r.document_jsonb->'target'->>'platform'=:platform
        AND (NOT :virtual OR i.metadata->'firmware'->>'sha256'=ANY(CAST(:digests AS text[])))
        ORDER BY i.submitted_at, i.registration, i.attempt_id
    """).execution_options(yield_per=32)
    digests = (
        [sha256(data).hexdigest() for data in samples(validate_profile(hardware)).values()]
        if virtual_queue
        else []
    )
    params = {
        "lab": lab_id,
        "platform": hardware.target.platform,
        "digests": digests,
        "virtual": virtual_queue,
    }
    needs_phases: dict[UUID, bool] = {}
    with db.execute(candidates, params) as rows:
        for attempt_id, requirements, scenario_id, required, previous in rows:
            if scenario_id not in needs_phases:
                scenario = Content(db).version(scenario_id)
                needs_phases[scenario_id] = requires_phase_journal(
                    Scenario.model_validate(scenario.document_jsonb)
                )
            needs = HardwareRequirements.model_validate(requirements)
            winner = best_offer(
                [p.offer for p in (own, *peers) if p.fits(needs, needs_phases[scenario_id])],
                frozenset(required),
                previous,
            )
            if winner is None:
                continue
            if virtual_queue and not _first_pending(db, attempt_id):
                continue
            # A concurrent selection may have reserved this attempt during matching.
            locked = db.scalar(
                text("""
                    SELECT id FROM attempts WHERE id=:id AND status='QUEUED'
                    FOR UPDATE SKIP LOCKED
                """),
                {"id": attempt_id},
            )
            if locked is None:
                continue
            if winner == own.offer:
                return load_attempt(db, locked)
            # A peer has first choice for this earlier job. Do not reserve for it:
            # only its authenticated transaction can grant the lease. Do not count
            # that same peer again when selecting a later compatible job for us.
            peers = [p for p in peers if p.offer != winner]
    return None


def _first_pending(db: Connection, attempt_id: UUID) -> bool:
    # Keep the student/assignment guard through COMMIT. Recheck the queue in a
    # fresh statement after taking it, including submissions delivered out of order.
    params = {"id": attempt_id}
    if not db.scalar(
        text("""
        SELECT pg_try_advisory_xact_lock(hashtextextended(
            jsonb_build_array('runner',instance_id,assignment_id,student_id)::text,0))
        FROM submission_inputs WHERE attempt_id=:id
    """),
        params,
    ):
        return False
    return not db.scalar(
        text("""
        SELECT 1 FROM submission_inputs i
        JOIN submission_inputs other USING(instance_id,assignment_id,student_id)
        JOIN attempts a ON a.id=other.attempt_id
        WHERE i.attempt_id=:id AND other.attempt_id<>i.attempt_id AND (
            a.status IN ('RUNNING','EVALUATING') OR (
              a.status='QUEUED' AND
              (other.submitted_at,other.registration,other.attempt_id)
              < (i.submitted_at,i.registration,i.attempt_id)
            )
        ) LIMIT 1
    """),
        params,
    )
