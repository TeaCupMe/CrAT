"""Local K3 spool. A missing receipt, a hold or a live claim always prevents eviction."""

import json
import sqlite3
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from shutil import disk_usage
from tempfile import gettempdir
from time import time_ns
from typing import Literal
from uuid import UUID

from crat_contracts import api, ipc
from crat_contracts.bundle import Bundle
from crat_contracts.measurements import ResultManifest
from crat_scenario.image import MAX_FIRMWARE_BYTES

MIB = 1024 * 1024
MAX_RESULT = 16 * MIB
type Pressure = Literal["normal", "warning", "critical"]


@dataclass(frozen=True)
class StoragePolicy:
    retention_hours: int = 24
    max_result_bytes: int = MAX_RESULT
    warning_percent: int = 80
    critical_percent: int = 95

    def __post_init__(self) -> None:
        if not (
            1 <= self.retention_hours <= 24 * 3650
            and 0 < self.max_result_bytes <= MAX_RESULT
            and 0 < self.warning_percent < self.critical_percent <= 100
        ):
            raise ValueError("Invalid local storage limits")


DEFAULT_POLICY = StoragePolicy()


def set_protection(db: sqlite3.Connection, run_id: UUID, protected: bool) -> None:
    with db:
        changed = db.execute(
            """
            INSERT INTO upload_state(run,protected) SELECT run,? FROM uploads WHERE run=?
            ON CONFLICT(run) DO UPDATE SET protected=excluded.protected
        """,
            (int(protected), str(run_id)),
        )
        if changed.rowcount != 1:
            raise ValueError("Unknown archived result")


class Spool:
    def __init__(self, db: sqlite3.Connection, policy: StoragePolicy):
        self.db = db
        self.policy = policy
        with db:
            db.execute("""CREATE TABLE IF NOT EXISTS uploads(
                run TEXT PRIMARY KEY, job TEXT NOT NULL, manifest BLOB NOT NULL
            )""")
            db.execute("""CREATE TABLE IF NOT EXISTS upload_objects(
                run TEXT NOT NULL, object TEXT NOT NULL, data BLOB NOT NULL,
                PRIMARY KEY (run, object)
            )""")
            # Keep v1 tables readable by the old client. Existing in-flight rows have no receipt.
            db.execute("""CREATE TABLE IF NOT EXISTS upload_state(
                run TEXT PRIMARY KEY, digest TEXT, confirmed_ns INTEGER,
                protected INTEGER NOT NULL DEFAULT 0 CHECK(protected IN (0,1))
            )""")

    def pressure(self) -> Pressure:
        """Reserve the result, SQLite transaction space and the worker input directory."""
        try:
            path = self.db.execute("PRAGMA database_list").fetchone()[2]
            scratch = Path(gettempdir())
            volumes = {scratch: 2 * ipc.SOURCE_LIMIT + MAX_FIRMWARE_BYTES}
            if path:
                state = Path(path).parent
                local = scratch if state.stat().st_dev == scratch.stat().st_dev else state
                volumes[local] = volumes.get(local, 0) + 2 * self.policy.max_result_bytes + MIB
            result: Pressure = "normal"
            for directory, required in volumes.items():
                total, _, free = disk_usage(directory)
                forecast = (total - free + required) * 100
                if forecast >= total * self.policy.critical_percent:
                    return "critical"
                if forecast >= total * self.policy.warning_percent:
                    result = "warning"
            return result
        except OSError:
            return "critical"

    def store(self, job: api.Assignment, bundle: Bundle) -> None:
        if (
            len(bundle.manifest) + sum(map(len, bundle.objects.values()))
            > self.policy.max_result_bytes
        ):
            raise ValueError("Local result limit exceeded")
        with self.db:
            key = str(job.run.id)
            self.db.execute(
                "INSERT INTO uploads VALUES (?,?,?)",
                (key, job.model_dump_json(exclude={"lease"}), bundle.manifest),
            )
            self.db.executemany(
                "INSERT INTO upload_objects VALUES (?,?,?)",
                ((key, str(obj), data) for obj, data in bundle.objects.items()),
            )
            self.db.execute(
                "INSERT INTO upload_state(run,digest) VALUES (?,?)",
                (key, sha256(bundle.manifest).hexdigest()),
            )

    def load(self, lease: api.Lease) -> tuple[api.Assignment, Bundle] | None:
        key = (str(lease.run_id),)
        row = self.db.execute(
            """
            SELECT length(manifest),length(job),(SELECT coalesce(sum(length(data)),0)
            FROM upload_objects WHERE run=uploads.run) FROM uploads WHERE run=?
        """,
            key,
        ).fetchone()
        if not row:
            return None
        # A new configuration may reduce the per-run limit, but must not strand earlier results.
        if row[0] + row[2] > MAX_RESULT or row[1] > ipc.SOURCE_LIMIT:
            raise ValueError("Oversized stored result")
        text, raw, digest = self.db.execute(
            """
            SELECT job,manifest,digest FROM uploads LEFT JOIN upload_state USING(run) WHERE run=?
        """,
            key,
        ).fetchone()
        if digest is not None and sha256(raw).hexdigest() != digest:
            raise ValueError("Changed manifest")
        saved = json.loads(text)
        if not isinstance(saved, dict):
            raise ValueError("Invalid stored job")
        job = api.Assignment.model_validate(saved | {"lease": lease})
        manifest = ResultManifest.model_validate_json(raw)
        rows = self.db.execute("SELECT object,data FROM upload_objects WHERE run=?", key)
        objects = {UUID(obj): data for obj, data in rows}
        if (
            manifest.run_id != lease.run_id
            or manifest.hardware.profile != job.profile
            or set(objects) != {item.object_id for item in manifest.objects}
            or any(
                len(objects[item.object_id]) != item.size_bytes
                or sha256(objects[item.object_id]).hexdigest() != item.sha256
                for item in manifest.objects
            )
        ):
            raise ValueError("Changed upload")
        return job, Bundle(raw, objects)

    def acknowledge(self, receipt: api.Receipt) -> None:
        # Called inside the transaction that also closes the claim.
        key = str(receipt.run_id)
        row = self.db.execute(
            """SELECT manifest,digest FROM uploads LEFT JOIN upload_state USING(run)
                        WHERE run=?""",
            (key,),
        ).fetchone()
        if (
            not row
            or sha256(row[0]).hexdigest() != receipt.manifest_sha256
            or row[1] not in (None, receipt.manifest_sha256)
        ):
            raise ValueError("Receipt does not match local result")
        self.db.execute(
            """
            INSERT INTO upload_state(run,digest,confirmed_ns) VALUES (?,?,?)
            ON CONFLICT(run) DO UPDATE SET digest=excluded.digest,
            confirmed_ns=coalesce(confirmed_ns,excluded.confirmed_ns)
        """,
            (key, receipt.manifest_sha256, time_ns()),
        )

    def purge(self) -> int:
        cutoff = time_ns() - self.policy.retention_hours * 3_600_000_000_000
        # One short transaction per result bounds the rollback journal. Check holds inside it.
        removed = 0
        for _ in range(16):
            with self.db:
                row = self.db.execute(
                    """
                    DELETE FROM upload_state WHERE run=(
                        SELECT run FROM upload_state
                        WHERE protected=0 AND confirmed_ns<=? AND digest IS NOT NULL
                        AND NOT EXISTS (SELECT 1 FROM runner_claims WHERE run=upload_state.run)
                        ORDER BY confirmed_ns LIMIT 1
                    ) RETURNING run
                """,
                    (cutoff,),
                ).fetchone()
                if not row:
                    break
                self.db.execute("DELETE FROM upload_objects WHERE run=?", row)
                self.db.execute("DELETE FROM uploads WHERE run=?", row)
                removed += 1
        return removed
