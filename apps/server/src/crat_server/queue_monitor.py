"""Observe queue incidents once per scheduler tick. Never send coursework to staff feeds."""

import json
import os
from datetime import datetime, timedelta
from uuid import UUID

from sqlalchemy import Connection, Engine, text

from crat_runner.demo import DEMO_LAB_ID

from .instrument_health import Health
from .queue_view import QueueQuery, entries
from .runner_store import now


def _seconds(name: str, default: int) -> int:
    value = int(os.getenv(name, str(default)))
    if not 1 <= value <= 31_536_000:
        raise ValueError(f"{name} must be between 1 and 31536000 seconds")
    return value


def _observe(db: Connection, lab: UUID, stamp: datetime, wait: int) -> str:
    observations: list[dict[str, str]] = []

    def flag(code: str, target: UUID, instrument: str = "") -> None:
        observations.append({"code": code, "target_id": str(target), "instrument": instrument})

    for bench, raw in db.execute(
        text("""
        SELECT bench_id,faults FROM runner_benches WHERE lab_id=:lab AND token_digest IS NOT NULL
            AND mode='virtual' AND faults<>'{}'::jsonb
    """),
        {"lab": lab},
    ):
        health = Health.model_validate(raw)
        if health.bench.quarantined:
            flag("BENCH_FAULT", bench)
        for name, counter in health.instruments.items():
            if counter.quarantined:
                flag("INSTRUMENT_FAULT", bench, name)
    for item in entries(db, lab, QueueQuery(state="QUEUED"), monitor=True):
        if item.reason in ("NO_MATCH", "UNAVAILABLE"):
            flag("NO_CAPACITY", item.work_id)
        if stamp - item.since >= timedelta(seconds=wait):
            flag("LONG_WAIT", item.work_id)
    return json.dumps(observations)


def _refresh(db: Connection, lab: UUID, wait: int, absence: int) -> None:
    if not db.scalar(
        text("""
        SELECT pg_try_advisory_xact_lock(hashtextextended('queue-monitor:'||CAST(:lab AS text),0))
    """),
        {"lab": lab},
    ):
        return
    stamp = now(db)
    params = {
        "lab": lab,
        "stamp": stamp,
        "cutoff": stamp - timedelta(seconds=absence),
        "events": _observe(db, lab, stamp, wait),
    }
    db.execute(
        text("""
        WITH snapshot AS (
            SELECT * FROM jsonb_to_recordset(CAST(:events AS jsonb))
            AS record(code text,target_id uuid,instrument text)
        ), closed AS (
            DELETE FROM queue_incidents i WHERE i.lab_id=:lab AND NOT EXISTS(
                SELECT FROM snapshot s WHERE (s.code,s.target_id,s.instrument)
                                          =(i.code,i.target_id,i.instrument)
            ) RETURNING i.code,i.target_id,i.instrument
        ), resolved AS (
            UPDATE queue_notifications n SET resolved_at=:stamp FROM closed c
            WHERE n.lab_id=:lab AND n.resolved_at IS NULL
                AND (n.code,n.target_id,n.instrument)=(c.code,c.target_id,c.instrument)
        )
        INSERT INTO queue_incidents(lab_id,code,target_id,instrument,started_at)
        SELECT :lab,code,target_id,instrument,:stamp FROM snapshot ON CONFLICT DO NOTHING
    """),
        params,
    )
    db.execute(
        text("""
        INSERT INTO queue_notifications(id,lab_id,code,target_id,instrument,severity,created_at)
        SELECT gen_random_uuid(),i.lab_id,i.code,i.target_id,i.instrument,
               CASE WHEN i.code='BENCH_FAULT' THEN 'CRITICAL' ELSE 'WARNING' END,:stamp
        FROM queue_incidents i WHERE lab_id=:lab AND (code<>'NO_CAPACITY' OR started_at<=:cutoff)
        AND NOT EXISTS(
            SELECT FROM queue_notifications n WHERE n.lab_id=i.lab_id AND n.resolved_at IS NULL
                AND (n.code,n.target_id,n.instrument)=(i.code,i.target_id,i.instrument)
        ) ON CONFLICT DO NOTHING
    """),
        params,
    )


def observe(engine: Engine) -> None:
    wait = _seconds("CRAT_QUEUE_WAIT_SECONDS", 3600)
    absence = _seconds("CRAT_NO_CAPACITY_SECONDS", 1800)
    with engine.connect() as db:
        labs = list(
            db.scalars(
                text("""
            SELECT lab_id FROM runner_benches WHERE token_digest IS NOT NULL AND mode='virtual'
            UNION SELECT lab_id FROM queue_incidents
            UNION SELECT lab_id FROM test_requests WHERE status='PENDING'
            UNION SELECT lab_id FROM submission_inputs i JOIN attempts a ON a.id=i.attempt_id
                JOIN assignment_bindings b USING(instance_id,binding_id) WHERE a.status='QUEUED'
        """)
            )
        )
    for lab in labs:
        if lab != DEMO_LAB_ID:
            with engine.begin() as db:
                _refresh(db, lab, wait, absence)
