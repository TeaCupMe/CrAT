"""S3 queue selection. The caller authenticates the bench and owns the transaction."""

from uuid import UUID

from sqlalchemy import Connection, text

from crat_contracts.api import Claim, Heartbeat
from crat_contracts.attempts import Attempt, VersionRef
from crat_contracts.hardware import HardwareProfile, HardwareRequirements
from crat_scenario.hardware import HardwareError, check_hardware

from .attempts import load_attempt
from .content import Content
from .rest import ApiProblem
from .runner_protocol import check_ready


def select_attempt(
    db: Connection, lab_id: UUID, profile: VersionRef, heartbeat: Heartbeat, claim: Claim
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
    available = {
        i.instrument: i.channels
        for i in heartbeat.instruments
        if i.instrument in claim.available_instruments
        and i.instrument in hardware.instruments
        and hardware.instruments[i.instrument].driver == i.driver
    }

    # Resolve the original binding even for delayed submissions. Filter DUTs before
    # fetching requirements. An incompatible job must never block another bench.
    candidates = text("""
        SELECT a.id, r.document_jsonb
        FROM submission_inputs i
        JOIN attempts a ON a.id=i.attempt_id
        JOIN assignment_bindings b USING (instance_id,binding_id)
        JOIN published_versions c ON c.id=b.check_version_id
        JOIN published_versions r ON r.id=c.requirements_version_id
        WHERE a.status='QUEUED' AND b.lab_id=:lab
        AND r.document_jsonb->'target'->>'platform'=:platform
        ORDER BY i.submitted_at, i.registration, i.attempt_id
    """).execution_options(yield_per=32)
    params = {"lab": lab_id, "platform": hardware.target.platform}
    with db.execute(candidates, params) as rows:
        for attempt_id, requirements in rows:
            try:
                bindings = check_hardware(
                    hardware, HardwareRequirements.model_validate(requirements)
                )
            except HardwareError:
                continue
            if any(b.channel not in available.get(b.instrument, ()) for b in bindings):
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
