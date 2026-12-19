"""Retention only in temporary PostgreSQL schemas and tmp_path artifact directories."""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from sqlalchemy import Connection, Engine, text
from tests.integration.test_bench_drain import finish_run, roles
from tests.integration.test_instrument_health import K5, LAB_ID, VERSION, Rig
from tests.integration.test_instrument_health import rig as rig
from tests.integration.test_postgres import engine as engine
from tests.integration.test_postgres import journal_samples

from crat_contracts import staff
from crat_server import evaluation_worker, recalculations, retention_worker, runner_store
from crat_server.artifacts import LocalFiles
from crat_server.attempts import load_attempt
from crat_server.authorization import Principal
from crat_server.demo_worker import DEMO_LAB_ID
from crat_server.rest import ApiProblem
from crat_server.retention import Owner, Policy, plan
from crat_server.retention_admin import course_end, preview
from crat_server.saved_source import saved_source


def read(rig: Rig, base: str) -> staff.RetentionView:
    response = rig.user.get(base + "/retention")
    assert response.is_success, response.text
    return staff.RetentionView.model_validate(response.json())


def test_retention_holds(rig: Rig) -> None:
    initial = read(rig, rig.path)
    assert initial.revision == 1 and initial.can_protect and not initial.protected
    assert initial.artifacts[0].reason_code == "in_progress"
    path = rig.path + "/retention"
    body = VERSION | {"expected_revision": 1, "protected": True, "reason": "Требуется проверка"}
    key = rig.headers()
    assert rig.user.put(path, json=body, headers=key | {"X-CSRF-Token": "x"}).status_code == 403
    for reason in (" ", "\x00", "a" * 1025):
        assert rig.user.put(path, json=body | {"reason": reason}, headers=key).status_code == 422
    current = rig.user.put(path, json=body, headers=key)
    assert current.is_success, current.text
    assert rig.user.put(path, json=body, headers=key).json() == current.json()
    assert rig.user.put(path, json=body, headers=rig.headers()).status_code == 409
    protected = read(rig, rig.path)
    assert protected.revision == 2 and protected.artifacts[0].reason_code == "protected"
    with rig.engine.begin() as db:
        assert (
            db.scalar(text("SELECT count(*) FROM staff_audit WHERE action='setAttemptRetention'"))
            == 1
        )
    roles(rig, "engineer")
    assert rig.user.get(path).status_code == 403
    assert rig.user.put(path, json=body, headers=key).status_code == 403
    roles(rig, "teacher")
    with rig.engine.begin() as db:
        db.execute(text("DELETE FROM moodle_firmware_access"))
    assert rig.user.get(path).status_code == 404
    assert rig.user.put(path, json=body, headers=key).status_code == 404


def test_retention_test_run(rig: Rig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CRAT_RETENTION_ENABLED", raising=False)
    run = finish_run(rig, True)
    base = K5 + f"/test-runs/{run}"
    initial = read(rig, base)
    assert initial.test_id == run and initial.lab_id == LAB_ID and not initial.enabled
    assert {a.kind for a in initial.artifacts} == {"firmware", "measurements"}
    assert rig.user.get(base + "/measurements").json()["available"]
    files = LocalFiles(tmp_path)
    with rig.engine.begin() as db:
        db.execute(text("UPDATE test_requests SET closed_at=now()-interval '91 days'"))
        retention_worker.schedule(db)
        assert not db.scalar(text("SELECT 1 FROM background_jobs"))
    assert retention_worker.process_one(rig.engine, files) is None
    monkeypatch.setenv("CRAT_RETENTION_ENABLED", "1")
    body = VERSION | {"expected_revision": 1, "protected": True, "reason": "Проверка"}
    assert rig.user.put(base + "/retention", json=body, headers=rig.headers()).is_success
    with rig.engine.begin() as db:
        assert not plan(db, Owner(run, True), Policy.configured()).due(datetime.now(UTC))
    body.update(expected_revision=2, protected=False)
    assert rig.user.put(base + "/retention", json=body, headers=rig.headers()).is_success
    evaluation_worker.sweep(rig.engine)
    old = set(tmp_path.iterdir())

    def fault(key: UUID) -> None:
        raise PermissionError(key)

    with monkeypatch.context() as denied:
        denied.setattr(files, "discard", fault)
        job = evaluation_worker.process_one(rig.engine, files)
        assert job and job.status == "SUCCEEDED"
    assert set(tmp_path.iterdir()) == old
    current = read(rig, base)
    assert current.revision == 4 and not current.can_protect and not current.can_recalculate
    assert all(item.deleted_at for item in current.artifacts)
    index = rig.user.get(base + "/measurements").json()
    assert not index["available"] and "истёк" in index["reason"]
    with rig.engine.begin() as db:
        assert db.scalar(text("SELECT count(*) FROM retention_files WHERE failures=1")) > 1
        db.execute(text("UPDATE retention_files SET retry_at=now()"))
        assert db.scalar(text("SELECT receipt FROM runner_runs"))
        assert db.scalar(text("SELECT count(*) FROM retention_events")) == 2
    retention_worker.dispose(rig.engine, files)
    retention_worker.dispose(rig.engine, files)
    # This student's .bin has exactly the same bytes, but another UUID.
    assert rig.user.get(rig.path + "/firmware").status_code == 403
    roles(rig, "teacher")
    assert rig.user.get(rig.path + "/firmware").content == rig.image
    assert len(list(tmp_path.iterdir())) == 1


def test_retention_student(rig: Rig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    files = LocalFiles(tmp_path)
    run = finish_run(rig, False)
    roles(rig, "teacher")
    job = evaluation_worker.process_one(rig.engine, files)
    assert job and job.status == "SUCCEEDED"
    index = rig.user.get(rig.path + "/measurements").json()
    assert index["available"]
    assert read(rig, rig.path).artifacts[0].reason_code == "delivery_pending"
    owner = Owner(rig.attempt.id, False)
    with rig.engine.begin() as db:
        actor = Principal(
            "staff", db.execute(text("SELECT staff_id FROM lab_members")).scalar_one()
        )
        instance, course = db.execute(
            text("""
          SELECT b.instance_id,b.course_id FROM assignment_bindings b
          JOIN submission_inputs i USING(instance_id,binding_id)
        """)
        ).one()
        db.execute(text("UPDATE lms_results SET acknowledged_at=now()"))
        end = datetime.now(UTC) - timedelta(days=370)
        with pytest.raises(ApiProblem):
            course_end(db, actor, LAB_ID, instance, course, end, "Окончен")
        assert plan(db, owner, Policy.configured()).materials[0].item.reason_code == "no_course_end"
        db.execute(text("UPDATE lab_members SET roles=ARRAY['admin','teacher']"))
        for bad in (datetime.now(UTC) + timedelta(days=1), end.replace(tzinfo=None)):
            with pytest.raises(ApiProblem):
                course_end(db, actor, LAB_ID, instance, course, bad, "Ошибка")
        with pytest.raises(ApiProblem):
            course_end(db, actor, LAB_ID, uuid4(), course, end, "Чужая интеграция")
        course_end(db, actor, LAB_ID, instance, course, end, "Окончен")
        assert len(json.loads(preview(db, actor, owner))["due"]) == 2
        course_end(db, actor, LAB_ID, instance, course, None, "Продление")
        assert not json.loads(preview(db, actor, owner))["due"]
        course_end(db, actor, LAB_ID, instance, course, end, "Окончен")
        sandbox = db.begin_nested()
        db.execute(text("UPDATE attempts SET grade=jsonb_set(grade,'{revision}','2')"))
        assert plan(db, owner, Policy.configured()).materials[0].item.reason_code == "manual"
        sandbox.rollback()
        sandbox = db.begin_nested()
        db.execute(
            text(
                "INSERT INTO submission_conflicts(attempt_id,metadata) "
                "SELECT attempt_id,metadata FROM submission_inputs"
            )
        )
        assert plan(db, owner, Policy.configured()).materials[0].item.reason_code == "dispute"
        sandbox.rollback()
        sandbox = db.begin_nested()
        db.execute(text("UPDATE evaluations SET analysis='{}'"))
        assert plan(db, owner, Policy.configured()).materials[0].item.reason_code == "unverified"
        sandbox.rollback()
        sandbox = db.begin_nested()
        rubric = db.execute(text("SELECT id FROM published_versions LIMIT 1")).scalar_one()
        recalculations.enqueue(db, actor, LAB_ID, rubric, (owner.id,))
        assert plan(db, owner, Policy.configured()).materials[0].item.reason_code == "recalculating"
        sandbox.rollback()
    original = rig.user.get(rig.path + "/report").json()
    assert original["delivery"] == "confirmed"
    monkeypatch.setenv("CRAT_RETENTION_ENABLED", "1")
    with rig.engine.begin() as db:
        retention_worker.schedule(db)
    job = retention_worker.process_one(rig.engine, files)
    assert job and job.status == "SUCCEEDED"
    assert not list(tmp_path.iterdir())
    assert rig.user.get(rig.path + "/firmware").status_code == 404
    after = read(rig, rig.path)
    assert after.can_recalculate and not after.can_protect
    assert rig.user.get(rig.path + "/report").json() == original
    assert not rig.user.get(rig.path + "/measurements").json()["available"]
    fragment = index["fragments"][0]["id"]
    assert rig.user.get(rig.path + "/measurements/" + fragment).status_code == 404
    with rig.engine.begin() as db:
        assert saved_source(db, load_attempt(db, owner.id))[0] == run
        assert db.scalar(text("SELECT receipt FROM runner_runs"))
        assert db.scalar(
            text("SELECT descriptors FROM retention_events WHERE run_id=:run"), {"run": run}
        )


def test_retention_demo(engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    lab = DEMO_LAB_ID
    instance = uuid4()
    with engine.begin() as db:
        db.execute(text("INSERT INTO laboratories(id,name) VALUES(:id,'demo')"), {"id": lab})
    original, ids = journal_samples(engine, instance, lab, tmp_path)
    monkeypatch.setenv("CRAT_RETENTION_ENABLED", "1")
    files = LocalFiles(tmp_path)
    with engine.begin() as db:
        db.execute(
            text("""
            INSERT INTO retention_courses VALUES(:lab,:instance,:course,now()-interval '2 years')
        """),
            {"lab": lab, "instance": instance, "course": original.course_id},
        )
        db.execute(text("UPDATE lms_results SET acknowledged_at=now()"))
        retention_worker.schedule(db)
    first = Owner(UUID(ids[0]), False)
    second = Owner(UUID(ids[1]), False)
    with engine.begin() as pending:
        first.lock(pending, write=True)
        job = retention_worker.process_one(engine, files)
        assert job and job.status == "SUCCEEDED"
        assert pending.scalar(text("SELECT count(journal) FROM virtual_runs")) == 1
        assert plan(pending, first, Policy.configured()).view.can_protect
        assert plan(pending, second, Policy.configured()).view.can_recalculate
        assert not plan(pending, second, Policy.configured()).view.can_protect


def test_retention_diagnostics(rig: Rig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    run = finish_run(rig, True, interrupted=True)
    base = K5 + f"/test-runs/{run}"
    view = read(rig, base)
    assert all(item.reason_code == "in_progress" for item in view.artifacts)
    with rig.engine.begin() as db:
        db.execute(text("UPDATE runner_runs SET expires_at=now()"))
        assert runner_store.expire_runs(db) == 1
        db.execute(text("UPDATE runner_runs SET closed_at=now()-interval '31 days'"))
        plan_view = plan(db, Owner(run, True), Policy.configured())
        diag = next(item for item in plan_view.view.artifacts if item.kind == "diagnostics")
        assert diag.expires_at
        assert not plan_view.due(diag.expires_at - timedelta(microseconds=1))
        assert len(plan_view.due(diag.expires_at)) == 1
        monkeypatch.setenv("CRAT_RETENTION_ENABLED", "1")
        retention_worker.schedule(db)
    files = LocalFiles(tmp_path)
    job = retention_worker.process_one(rig.engine, files)
    assert job and job.status == "SUCCEEDED"
    current = read(rig, base)
    assert current.can_protect
    assert {item.kind for item in current.artifacts if item.deleted_at} == {"diagnostics"}
    assert len(list(tmp_path.iterdir())) == 2


def test_retention_rollback(rig: Rig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    run = finish_run(rig, True)
    monkeypatch.setenv("CRAT_RETENTION_ENABLED", "1")
    files = LocalFiles(tmp_path)
    old = set(tmp_path.iterdir())
    with rig.engine.begin() as db:
        db.execute(text("UPDATE test_requests SET closed_at=now()-interval '91 days'"))
        retention_worker.schedule(db)
    original = retention_worker.Removal.record

    def fail(action: retention_worker.Removal, db: Connection, job: UUID, stamp: datetime) -> None:
        original(action, db, job, stamp)
        raise RuntimeError("Interrupted")

    monkeypatch.setattr(retention_worker.Removal, "record", fail)
    with pytest.raises(RuntimeError, match="Interrupted"):
        retention_worker.process_one(rig.engine, files)
    retention_worker.dispose(rig.engine, files)
    with rig.engine.begin() as db:
        assert not db.scalar(text("SELECT 1 FROM retention_events"))
        assert not db.scalar(text("SELECT 1 FROM artifacts WHERE deleted_at IS NOT NULL"))
        assert not db.scalar(text("SELECT 1 FROM retention_files"))
    assert set(tmp_path.iterdir()) == old
    assert read(rig, K5 + f"/test-runs/{run}").revision == 1


def test_retention_date_config(monkeypatch: pytest.MonkeyPatch) -> None:
    policy = Policy(1, 90, 30)
    assert policy.anniversary(datetime(2024, 2, 29, tzinfo=UTC)) == datetime(
        2025, 2, 28, tzinfo=UTC
    )
    for value in ("-3", "0", "garbage", "36501"):
        monkeypatch.setenv("CRAT_TEST_RETENTION_DAYS", value)
        with pytest.raises(ValueError):
            Policy.configured()
