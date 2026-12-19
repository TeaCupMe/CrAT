"""Queue monitor backed by PostgreSQL, K5 sessions and the real K2 reservation path."""

from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

from sqlalchemy import text
from tests.integration.test_instrument_health import K5, Rig
from tests.integration.test_instrument_health import rig as rig
from tests.integration.test_postgres import BASE
from tests.integration.test_postgres import engine as engine

from crat_contracts import staff
from crat_contracts.moodle import MoodleSubmission
from crat_server import evaluation_worker, queue_monitor, sessions
from crat_server.artifacts import LocalFiles
from crat_server.attempts import Attempts


def read_queue(rig: Rig, suffix: str = "") -> staff.QueuePage:
    response = rig.user.get(rig.lab_path + "/queue" + suffix)
    assert response.status_code == 200, response.text
    for private in (
        "student_id",
        "assignment_id",
        "lease_id",
        "scenario",
        "sha256",
        "grade",
        "firmware",
        "runner_id",
    ):
        assert private not in response.text
    return staff.QueuePage.model_validate(response.json())


def notices(rig: Rig, suffix: str = "") -> staff.NotificationPage:
    response = rig.user.get(rig.lab_path + "/notifications" + suffix)
    assert response.status_code == 200, response.text
    return staff.NotificationPage.model_validate(response.json())


def test_queue_wait_and_assignment(rig: Rig) -> None:
    initial = read_queue(rig)
    (item,) = initial.items
    assert (item.state, item.reason, item.compatible, item.available) == (
        "QUEUED",
        "UNAVAILABLE",
        1,
        0,
    )
    assert item.work_id == rig.attempt.id and initial.binding_ids == (item.binding_id,)
    assert not read_queue(rig, f"?bench_id={uuid4()}").items
    assert read_queue(rig, f"?binding_id={item.binding_id}").items == (item,)
    assert not read_queue(rig, f"?binding_id={uuid4()}").items
    assigned = rig.ready()
    (active,) = read_queue(rig, "?state=ACTIVE").items
    assert active.id == assigned.run.id and active.bench_id == rig.bench
    assert active.run_status == "ASSIGNED" and active.since == assigned.run.assigned_at
    assert not read_queue(rig, "?state=QUEUED").items
    rig.fail(assigned, "EXECUTION_FAILED")
    with rig.engine.begin() as db:
        db.execute(text("UPDATE attempts SET available_at=now()+interval '1 hour'"))
    (pending,) = read_queue(rig).items
    assert pending.reason == "BACKOFF"
    (previous,) = read_queue(rig, "?state=HISTORY").items
    assert previous.id == active.id and previous.run_status == "FAILED"
    assert len(read_queue(rig, f"?work_id={item.id}").items) == 2
    assert not read_queue(rig, f"?state=HISTORY&bench_id={uuid4()}").items
    with rig.engine.begin() as db:
        db.execute(text("UPDATE attempts SET available_at=now()"))
    assert rig.pulse() == "CONTINUE"
    assert read_queue(rig).items[0].reason == "READY"
    rig.launch(BASE)
    first = read_queue(rig, f"?bench_id={rig.bench}&limit=1")
    (trial,) = first.items
    assert trial.origin == "TEST" and trial.reason == "READY" and trial.bench_id == rig.bench
    assert first.next_cursor
    assert (
        read_queue(rig, f"?bench_id={rig.bench}&cursor={first.next_cursor}").items[0].id == item.id
    )
    assert rig.user.get(rig.lab_path + "/queue?cursor=" + first.next_cursor).status_code == 400
    assert rig.user.get(rig.lab_path + "/queue?state=FAKE").status_code == 422
    rig.command("maintenance")
    assert all(row.reason == "UNAVAILABLE" for row in read_queue(rig).items)


def test_queue_notifications(rig: Rig) -> None:
    with rig.engine.begin() as db:
        db.execute(text("UPDATE attempts SET queued_at=now()-interval '61 minutes'"))
    assert evaluation_worker.sweep(rig.engine) == 0
    (first,) = notices(rig).items
    assert first.code == "LONG_WAIT" and first.work_id == rig.attempt.id
    with rig.engine.begin() as db:
        db.execute(text("UPDATE queue_incidents SET started_at=now()-interval '31 minutes'"))
    with ThreadPoolExecutor(2) as pool:
        list(pool.map(queue_monitor.observe, [rig.engine] * 2))
    page = notices(rig, "?severity=WARNING&limit=1")
    assert page.next_cursor and page.unread_count == 2 and page.items[0].code == "NO_CAPACITY"
    assert notices(rig, "?severity=WARNING&cursor=" + page.next_cursor).items == (first,)
    assert (
        rig.user.get(rig.lab_path + "/notifications?cursor=" + page.next_cursor).status_code == 400
    )
    assert rig.pulse() == "CONTINUE"
    queue_monitor.observe(rig.engine)
    assert notices(rig).items[0].resolved_at
    rig.command("maintenance")
    queue_monitor.observe(rig.engine)
    assert len(notices(rig).items) == 2
    with rig.engine.begin() as db:
        db.execute(text("UPDATE queue_incidents SET started_at=now()-interval '31 minutes'"))
    queue_monitor.observe(rig.engine)
    assert len(notices(rig).items) == 3 and not notices(rig).items[0].resolved_at
    path = rig.lab_path + f"/notifications/{first.id}/read"
    headers = rig.headers()
    assert rig.user.post(path, headers=headers | {"X-CSRF-Token": "bad"}).status_code == 403
    response = rig.user.post(path, headers=headers)
    assert response.status_code == 200 and response.json()["read_at"]
    assert rig.user.post(path, headers=headers).json() == response.json()
    assert rig.user.post(path, headers=rig.headers()).json() == response.json()
    assert len(notices(rig, "?unread=true").items) == 2
    assert notices(rig, "?unread=false").items[0].id == first.id
    assert notices(rig, "?severity=CRITICAL").unread_count == 2
    assert (
        rig.user.post(
            rig.lab_path + f"/notifications/{uuid4()}/read", headers=rig.headers()
        ).status_code
        == 404
    )
    assert rig.user.get(K5 + f"/laboratories/{uuid4()}/notifications").status_code == 404
    with rig.engine.begin() as db:
        db.execute(text("UPDATE lab_members SET roles=ARRAY['teacher']"))
        other = staff.Login(schema_version="1.0", username="admin", password="temporary")
        sessions.create_user(db, other, "Admin", bootstrap=True)
    assert rig.user.post(path, headers=headers).status_code == 403
    assert rig.user.get(rig.lab_path + "/queue").status_code == 403
    assert rig.user.get(rig.lab_path + "/notifications").status_code == 403
    csrf = rig.client.get(K5 + "/session").json()["csrf_token"]
    assert rig.client.post(
        K5 + "/session", json=other.model_dump(), headers=rig.headers() | {"X-CSRF-Token": csrf}
    ).is_success
    personal = rig.client.get(rig.lab_path + "/notifications").json()
    assert personal["unread_count"] == 3 and all(not n["read_at"] for n in personal["items"])


def test_queue_immediate_faults(rig: Rig) -> None:
    rig.fail(rig.ready(), "RECOVERY_FAILED", instrument="serial")
    queue_monitor.observe(rig.engine)
    (alert,) = notices(rig).items
    assert (alert.code, alert.instrument, alert.bench_id) == (
        "INSTRUMENT_FAULT",
        "serial",
        rig.bench,
    )
    rig.command("recover")
    assert rig.pulse() == "SELF_TEST" and rig.pulse() == "CONTINUE"
    queue_monitor.observe(rig.engine)
    assert notices(rig).items[0].resolved_at
    rig.fail(rig.ready(), "RECOVERY_FAILED")
    queue_monitor.observe(rig.engine)
    (blocked,) = notices(rig, "?severity=CRITICAL").items
    assert blocked.code == "BENCH_FAULT" and blocked.bench_id == rig.bench


def test_queue_predecessors_and_unroutable_work(rig: Rig, tmp_path: Path) -> None:
    with rig.engine.begin() as db:
        instance, metadata = db.execute(
            text("SELECT instance_id,metadata FROM submission_inputs")
        ).one()
        db.execute(
            text("""
            INSERT INTO lms_checks(check_version_id,lab_id,name,queue_tags)
            SELECT check_version_id,lab_id,'Q2',ARRAY['restricted'] FROM assignment_bindings
        """)
        )
    assert rig.pulse() == "CONTINUE"
    assert read_queue(rig).items[0].reason == "NO_MATCH"
    assert not read_queue(rig, f"?bench_id={rig.bench}").items
    with rig.engine.begin() as db:
        db.execute(text("UPDATE runner_benches SET queue_tags=ARRAY['restricted']"))
    assert read_queue(rig).items[0].reason == "READY"
    attempts = Attempts(rig.engine, LocalFiles(tmp_path))
    later = MoodleSubmission.model_validate(
        metadata | {"external_attempt_id": "106", "attempt_number": 1}
    )
    following = attempts.submit(instance, later, rig.image)
    assert read_queue(rig, f"?work_id={following.id}").items[0].reason == "PREVIOUS"
    different = rig.image + b"not-a-sample"
    other = later.model_copy(
        update={
            "student_id": "other",
            "firmware": later.firmware.model_copy(
                update={"sha256": sha256(different).hexdigest(), "size_bytes": len(different)}
            ),
        }
    )
    blocked = attempts.submit(instance, other, different)
    assert read_queue(rig, f"?work_id={blocked.id}").items[0].reason == "VIRTUAL_ONLY"
    assert rig.ready().run.origin.type == "STUDENT"
    assert read_queue(rig, f"?work_id={following.id}").items[0].reason == "PREVIOUS"
