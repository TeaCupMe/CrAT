"""The local archive must never count an unacknowledged result as reclaimable."""

import json
import sqlite3
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock
from uuid import UUID, uuid4

import pytest

from crat_contracts import api
from crat_contracts.bundle import Bundle, journal_id
from crat_runner import storage
from crat_runner.cli import main
from crat_runner.storage import DEFAULT_POLICY, MAX_RESULT, MIB, Spool, StoragePolicy

ROOT = Path(__file__).resolve().parents[3] / "examples/contracts"
JOB = api.Assignment.model_validate(json.loads((ROOT / "runner.json").read_bytes())["assignment"])
META = json.loads((ROOT / "bundle-objects.json").read_bytes())
RECEIPT = api.Receipt.model_validate(META["receipt"])
DAY = 24 * 3600 * 10**9


def result() -> Bundle:
    objects = {UUID(k): bytes.fromhex(v) for k, v in META["objects_hex"].items()}
    objects[journal_id(JOB.run.id)] = (ROOT / "journal-index.json").read_bytes()
    return Bundle((ROOT / "bundle-manifest.json").read_bytes(), objects)


def test_first_receipt_starts_ttl_holds_and_pending_claims_survive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    journal = state / "controller.sqlite"
    now = DAY + 123
    monkeypatch.setattr(storage, "time_ns", lambda: now)
    command = ["protect-result", "--state", str(state), "--run-id", str(JOB.run.id)]
    with closing(sqlite3.connect(journal)) as db:
        db.execute("CREATE TABLE runner_claims(run TEXT)")
        spool = Spool(db, DEFAULT_POLICY)
        spool.store(JOB, result())
        now += 10 * DAY
        assert spool.purge() == 0
        with db, pytest.raises(ValueError):
            spool.acknowledge(RECEIPT.model_copy(update={"manifest_sha256": "0" * 64}))
        assert main(command) == 0
        with db:
            spool.acknowledge(RECEIPT)
        now += DAY - 1
        assert main(command + ["--release"]) == 0
        with db:
            spool.acknowledge(RECEIPT)
        assert spool.purge() == 0
        assert main(command) == 0
    with closing(sqlite3.connect(journal)) as db:
        spool = Spool(db, DEFAULT_POLICY)
        now += 1
        assert spool.purge() == 0
        assert main(command + ["--release"]) == 0
        with db:
            db.execute("INSERT INTO runner_claims VALUES (?)", (str(JOB.run.id),))
        assert spool.purge() == 0
        with db:
            db.execute("DELETE FROM runner_claims")
        assert spool.purge() == 1
        assert spool.load(JOB.lease) is None
        for table in ("upload_state", "upload_objects", "uploads"):
            assert db.execute(f"SELECT count(*) FROM {table}").fetchone() == (0,)
        assert main(command) == 2


def test_legacy_pending_upload_survives_new_limit_and_missing_parts_are_rejected() -> None:
    bundle = result()
    with closing(sqlite3.connect(":memory:")) as db:
        spool = Spool(db, DEFAULT_POLICY)
        spool.store(JOB, bundle)
        with db:
            db.execute("DROP TABLE upload_state")
        strict = Spool(db, StoragePolicy(max_result_bytes=1))
        assert strict.load(JOB.lease) == (JOB, bundle)
        with pytest.raises(ValueError, match="limit"):
            strict.store(JOB, bundle)
        with db:
            db.execute("DELETE FROM upload_objects WHERE object=?", (str(journal_id(JOB.run.id)),))
        with pytest.raises(ValueError, match="Changed upload"):
            strict.load(JOB.lease)


def test_modified_manifest_or_extra_file_cannot_be_uploaded() -> None:
    with closing(sqlite3.connect(":memory:")) as db:
        spool = Spool(db, DEFAULT_POLICY)
        spool.store(JOB, result())
        with db:
            db.execute(
                "INSERT INTO upload_objects VALUES (?,?,?)", (str(JOB.run.id), str(uuid4()), b"")
            )
        with pytest.raises(ValueError, match="Changed upload"):
            spool.load(JOB.lease)
        with db:
            db.execute("UPDATE uploads SET manifest=?", (result().manifest + b" ",))
        with pytest.raises(ValueError, match="Changed manifest"):
            spool.load(JOB.lease)


def test_forecast_counts_worker_files_and_rollback_journal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(storage, "gettempdir", lambda: str(tmp_path))
    with closing(sqlite3.connect(tmp_path / "controller.sqlite")) as db:
        spool = Spool(db, DEFAULT_POLICY)
        total = 1000 * MIB
        required = 2 * MAX_RESULT + MIB + 2 * storage.ipc.SOURCE_LIMIT + storage.MAX_FIRMWARE_BYTES
        for used, level in (
            (800 * MIB - 1, "normal"),
            (800 * MIB, "warning"),
            (950 * MIB - 1, "warning"),
            (950 * MIB, "critical"),
        ):
            free = total - used + required
            monkeypatch.setattr(
                storage, "disk_usage", Mock(return_value=(total, total - free, free))
            )
            assert spool.pressure() == level

        def broken(_: Path) -> None:
            raise OSError("No statistics")

        monkeypatch.setattr(storage, "disk_usage", broken)
        assert spool.pressure() == "critical"


@pytest.mark.parametrize(
    "args",
    [
        ["--max-result-mib", "17"],
        ["--retention-hours", "0"],
        ["--disk-critical-percent", "80"],
        ["--disk-warning-percent", "96"],
    ],
)
def test_invalid_limits_do_not_create_a_service(tmp_path: Path, args: list[str]) -> None:
    assert main(["serve-virtual", "--state", str(tmp_path), "--once", *args]) == 2
    assert not any(tmp_path.iterdir())
