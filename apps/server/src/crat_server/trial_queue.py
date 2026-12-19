"""Staff TEST queue. One request maps to one run, never a student attempt."""

import json
from dataclasses import dataclass
from hashlib import sha256
from uuid import UUID

from sqlalchemy import Connection, text

from crat_contracts import api
from crat_contracts.attempts import VersionRef
from crat_contracts.common import Artifact
from crat_contracts.hardware import HardwareProfile

from .assignment_queue import available_channels
from .content import Content
from .rest import ApiProblem


@dataclass(frozen=True)
class Trial:
    id: UUID
    scenario: VersionRef
    firmware: Artifact


def scenario_source(db: Connection, assignment: api.Assignment) -> str:
    if assignment.run.origin.type != "TEST":
        return Content(db).version(assignment.scenario.id).source_yaml
    source = db.execute(
        text("SELECT source_yaml FROM test_requests WHERE id=:id"),
        {"id": assignment.run.id},
    ).scalar_one()
    if sha256(source.encode()).hexdigest() != assignment.scenario.sha256:
        raise ApiProblem(503, "unavailable")
    return source


def select_trial(
    db: Connection,
    lab: UUID,
    bench: UUID,
    profile: VersionRef,
    heartbeat: api.Heartbeat,
    claim: api.Claim,
    protocol: str,
) -> Trial | None:
    hardware = HardwareProfile.model_validate(Content(db).version(profile.id).document_jsonb)
    channels = available_channels(hardware, heartbeat, claim)
    if not channels:
        return None
    # Every current lab role has test_run. Lock membership through COMMIT so
    # revocation serializes with the grant. A profile target is an exact version.
    row = db.execute(
        text("""
        SELECT t.id,t.scenario_ref,a.object_id,a.sha256,a.size_bytes
        FROM test_requests t JOIN artifacts a ON a.object_id=t.firmware_id
        JOIN lab_members m ON m.staff_id=t.actor_id AND m.lab_id=t.lab_id
        WHERE t.lab_id=:lab AND t.status='PENDING' AND t.profile_id=:profile
          AND (t.bench_id IS NULL OR t.bench_id=:bench)
          AND (NOT t.phase_journal OR :protocol='1.1')
          AND cardinality(m.roles)>0 AND a.deleted_at IS NULL
          AND t.channels <@ CAST(:channels AS jsonb)
        ORDER BY t.ticket LIMIT 1 FOR UPDATE OF t SKIP LOCKED FOR SHARE OF m
    """),
        {
            "lab": lab,
            "bench": bench,
            "profile": profile.id,
            "protocol": protocol,
            "channels": json.dumps(channels),
        },
    ).one_or_none()
    if not row:
        return None
    return Trial(
        row.id,
        VersionRef.model_validate(row.scenario_ref),
        Artifact(object_id=row.object_id, sha256=row.sha256, size_bytes=row.size_bytes),
    )


def expire_pending(db: Connection) -> None:
    """Do not silently retarget a request when its bench disappears or changes profile."""
    db.execute(
        text("""
        UPDATE test_requests SET status='FAILED' WHERE id IN (
            SELECT t.id FROM test_requests t WHERE t.status='PENDING' AND (
                NOT EXISTS (
                    SELECT 1 FROM lab_members m WHERE m.lab_id=t.lab_id
                      AND m.staff_id=t.actor_id AND cardinality(m.roles)>0
                ) OR NOT EXISTS (
                    SELECT 1 FROM runner_benches b WHERE b.lab_id=t.lab_id AND b.mode='virtual'
                      AND b.token_digest IS NOT NULL AND b.profile_id=t.profile_id
                      AND (t.bench_id IS NULL OR t.bench_id=b.bench_id)
                      AND (NOT t.phase_journal OR b.protocol_version='1.1')
                )
            ) ORDER BY t.ticket LIMIT 100 FOR UPDATE OF t SKIP LOCKED
        )
    """)
    )
