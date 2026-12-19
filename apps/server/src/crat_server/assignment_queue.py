"""S3 queue selection. The caller authenticates the bench and owns the transaction."""

from hashlib import sha256
from uuid import UUID

from sqlalchemy import Connection, text

from crat_contracts.api import Claim, Heartbeat
from crat_contracts.attempts import Attempt, VersionRef
from crat_contracts.bundle import requires_phase_journal
from crat_contracts.hardware import HardwareProfile, HardwareRequirements
from crat_contracts.scenario import Scenario
from crat_runner.demo import samples
from crat_scenario.hardware import HardwareError, check_hardware, validate_profile

from .attempts import load_attempt
from .content import Content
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


def select_attempt(
    db: Connection,
    lab_id: UUID,
    profile: VersionRef,
    heartbeat: Heartbeat,
    claim: Claim,
    *,
    virtual_queue: bool = False,
    protocol_version: str = "1.0",
) -> Attempt | None:
    """Lock one compatible FIFO candidate. Persist the run before committing this transaction."""
    check_ready(heartbeat, profile, claim)
    try:
        document = Content(db).version(profile.id)
    except KeyError:
        raise ApiProblem(409, "profile_mismatch") from None
    if document.kind != "hardware_profile" or document.reference() != profile:
        raise ApiProblem(409, "profile_mismatch")
    hardware = HardwareProfile.model_validate(document.document_jsonb)
    available = available_channels(hardware, heartbeat, claim)

    # Resolve the original binding even for delayed submissions. Filter DUTs before
    # fetching requirements. An incompatible job must never block another bench.
    candidates = text("""
        SELECT a.id, r.document_jsonb, c.scenario_version_id
        FROM submission_inputs i
        JOIN attempts a ON a.id=i.attempt_id
        JOIN assignment_bindings b USING (instance_id,binding_id)
        JOIN published_versions c ON c.id=b.check_version_id
        JOIN published_versions r ON r.id=c.requirements_version_id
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
        for attempt_id, requirements, scenario_id in rows:
            try:
                bindings = check_hardware(
                    hardware, HardwareRequirements.model_validate(requirements)
                )
            except HardwareError:
                continue
            if any(b.channel not in available.get(b.instrument, ()) for b in bindings):
                continue
            if protocol_version != "1.1":
                if scenario_id not in needs_phases:
                    scenario = Content(db).version(scenario_id)
                    needs_phases[scenario_id] = requires_phase_journal(
                        Scenario.model_validate(scenario.document_jsonb)
                    )
                if needs_phases[scenario_id]:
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
            if locked is not None:
                return load_attempt(db, locked)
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
