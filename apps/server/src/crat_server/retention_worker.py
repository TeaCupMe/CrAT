"""K6 commits removal metadata before any physical disposal of UUID-addressed files."""

import json
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import Connection, Engine, text

from crat_contracts.common import Artifact
from crat_contracts.jobs import JobSnapshot
from crat_contracts.measurements import ResultManifest

from .analysis.journal import Journal
from .artifacts import Artifacts, BlobStore, IntegrityError
from .jobs import Jobs
from .retention import Material, Owner, Policy, enabled, plan
from .runner_store import now


@dataclass(frozen=True)
class Removal:
    owner: Owner
    material: Material
    descriptors: str | None

    def record(self, db: Connection, job: UUID, stamp: datetime) -> None:
        item = self.material.item
        event = uuid4()
        db.execute(
            text(f"""
            INSERT INTO retention_events(id,job_id,{self.owner.reference},run_id,kind,
                                         expires_at,deleted_at,descriptors)
            VALUES(:event,:job,:id,:run,:kind,:expiry,:stamp,CAST(:description AS jsonb))
        """),
            {
                "event": event,
                "job": job,
                "id": self.owner.id,
                "run": item.run_id,
                "kind": item.kind,
                "expiry": item.expires_at,
                "stamp": stamp,
                "description": self.descriptors,
            },
        )
        if self.material.local:
            db.execute(
                text("UPDATE virtual_runs SET journal=NULL WHERE attempt_id=:id"),
                {"id": self.owner.id},
            )
        if self.material.files:
            changed = db.execute(
                text("""
                WITH marked AS (
                    UPDATE artifacts SET deleted_at=:stamp WHERE deleted_at IS NULL
                    AND object_id=ANY(CAST(:ids AS uuid[])) RETURNING object_id
                )
                INSERT INTO retention_files(object_id,event_id)
                    SELECT object_id,:event FROM marked
                RETURNING object_id
            """),
                {"stamp": stamp, "event": event, "ids": list(self.material.files)},
            ).all()
            if len(changed) != len(self.material.files):
                raise ValueError("Changed artifact set")


def _descriptors(store: Artifacts, owner: Owner, material: Material) -> str | None:
    if material.local:
        raw = store.db.execute(
            text("""
            SELECT journal FROM virtual_runs WHERE attempt_id=:id FOR UPDATE
        """),
            {"id": owner.id},
        ).scalar_one()
        journal = Journal.model_validate(raw)
        return json.dumps(
            [
                {
                    "step": s.path,
                    "test": s.test,
                    "iteration": s.iteration,
                    "endpoint": s.endpoint,
                    "measurement": s.measurement,
                    "operation": s.operation,
                    "record": {
                        k: r.get(k) for k in ("source", "quality", "clock_id", "start_ns", "end_ns")
                    },
                }
                for s in journal.steps
                for r in (s.reading, s.late)
                if r
            ]
        )
    if material.manifest is None:
        return None
    with store.verified(material.manifest) as source:
        manifest = ResultManifest.model_validate_json(source.read())
    if manifest.run_id != material.item.run_id:
        raise ValueError("Unrelated manifest")
    # Descriptors and object digests survive. Raw values and initial samples do not.
    data = manifest.model_dump(mode="json")
    for sample in data["measurements"]:
        sample.pop("value", None)
        sample.pop("initial_levels", None)
    return json.dumps(data)


def _exclusive(db: Connection, ids: list[UUID]) -> bool:
    if not ids:
        return True
    # No disposal if a blob has an unexpected second reference or a concurrent reader.
    params = {"ids": ids}
    locked = db.execute(
        text("""
        SELECT object_id FROM artifacts WHERE object_id=ANY(CAST(:ids AS uuid[]))
        AND deleted_at IS NULL ORDER BY object_id FOR UPDATE SKIP LOCKED
    """),
        params,
    ).all()
    if len(locked) != len(ids):
        return False
    count = db.scalar(
        text("""
        SELECT count(*) FROM (
           SELECT firmware_id AS id FROM submission_inputs
           UNION ALL SELECT firmware_id FROM test_requests
           UNION ALL SELECT artifact_id FROM runner_parts
           UNION ALL SELECT artifact_id FROM runner_manifests
        ) AS refs WHERE id=ANY(CAST(:ids AS uuid[]))
    """),
        params,
    )
    return count == len(ids)


def _prepare(db: Connection, files: BlobStore, policy: Policy) -> list[Removal]:
    removals: list[Removal] = []
    for trial in (False, True):
        table = "test_requests" if trial else "attempts"
        states = "('SUCCEEDED','FAILED')" if trial else "('COMPLETED','TECHNICAL_ERROR')"
        keys = db.scalars(
            text(f"""
            SELECT id FROM {table} WHERE NOT protected AND status IN {states}
            ORDER BY retention_checked_at,id LIMIT 25 FOR UPDATE SKIP LOCKED
        """)
        ).all()
        if keys:
            db.execute(
                text(f"""
                UPDATE {table} SET retention_checked_at=clock_timestamp()
                WHERE id=ANY(CAST(:ids AS uuid[]))
            """),
                {"ids": list(keys)},
            )
        for key in keys:
            owner = Owner(key, trial)
            try:
                due = plan(db, owner, policy).due(now(db))
            except (ValueError, KeyError, OverflowError):
                # Includes legacy, unscoped bindings and invalid saved data.
                continue
            if not due or not _exclusive(db, [blob for m in due for blob in m.files]):
                continue
            try:
                store = Artifacts(db, files)
                prepared = [Removal(owner, m, _descriptors(store, owner, m)) for m in due]
            except (OSError, ValueError, KeyError):
                # A missing or corrupt manifest is not proof that a file expired.
                continue
            removals.extend(prepared)
    return removals


def _commit(db: Connection, job: JobSnapshot, removals: list[Removal]) -> None:
    stamp = now(db)
    for action in removals:
        action.record(db, job.id, stamp)
    for owner in {action.owner for action in removals}:
        owner.advance(db)


def dispose(engine: Engine, files: BlobStore) -> None:
    """Only committed removal records grant permission. An interrupted unlink can be retried."""
    if not enabled():
        return
    with engine.begin() as db:
        rows = (
            db.execute(
                text("""
            SELECT a.object_id,a.size_bytes,a.sha256 FROM retention_files p
            JOIN artifacts a USING(object_id)
            WHERE p.disposed_at IS NULL AND p.retry_at<=clock_timestamp()
              AND a.deleted_at IS NOT NULL
            ORDER BY p.retry_at,p.object_id LIMIT 100 FOR UPDATE OF p SKIP LOCKED
        """)
            )
            .mappings()
            .all()
        )
        for row in rows:
            artifact = Artifact.model_validate(row)
            params = {"id": artifact.object_id}
            try:
                # Verify UUID and content even if an operator replaced a file on disk.
                with files.verified(artifact):
                    pass
                files.discard(artifact.object_id)
            except FileNotFoundError:
                # The previous attempt may have unlinked it before its transaction committed.
                pass
            except (OSError, IntegrityError):
                db.execute(
                    text("""
                    UPDATE retention_files SET failures=failures+1,
                      retry_at=clock_timestamp()+interval '5 minutes' WHERE object_id=:id
                """),
                    params,
                )
                continue
            db.execute(
                text("""
                UPDATE retention_files SET disposed_at=clock_timestamp() WHERE object_id=:id
            """),
                params,
            )


def schedule(db: Connection) -> None:
    if enabled():
        Jobs(db).schedule("cleanup", every_seconds=300)


def process_one(engine: Engine, files: BlobStore) -> JobSnapshot | None:
    if not enabled():
        return None
    policy = Policy.configured()
    with engine.begin() as db:
        job = Jobs(db).claim(uuid4(), kind="cleanup", seconds=180)
    if not job or not job.token:
        return None
    with engine.begin() as db:
        actions = _prepare(db, files, policy)
        result = Jobs(db).complete(
            job.id, job.token, lambda conn, lease: _commit(conn, lease, actions)
        )
    # No filesystem writes before successful COMMIT, even after an unknown COMMIT outcome.
    dispose(engine, files)
    return result
