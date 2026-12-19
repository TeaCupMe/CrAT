"""Deferred virtual bench maintenance shares the K2 lock and terminal transaction."""

from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text
from tests.integration.test_instrument_health import K2, K5, LAB_ID, VERSION, Rig
from tests.integration.test_instrument_health import rig as rig
from tests.integration.test_postgres import BASE, EXAMPLES, LAB
from tests.integration.test_postgres import engine as engine

from crat_contracts import api, staff
from crat_runner.bench import VirtualBench
from crat_runner.bundle import pack_report
from crat_runner.execution import execute
from crat_scenario import parse_scenario
from crat_server import runner_store
from crat_server.content import Content


def bench(rig: Rig) -> staff.Bench:
    page = staff.BenchPage.model_validate(rig.user.get(rig.lab_path + "/benches").json())
    return next(b for b in page.items if b.id == rig.bench)


def profile(rig: Rig) -> staff.BenchProfile:
    response = rig.user.get(rig.bench_path + "/profile")
    assert response.is_success, response.text
    assert "source_yaml" not in response.text and "token" not in response.text
    return staff.BenchProfile.model_validate(response.json())


def roles(rig: Rig, role: str) -> None:
    with rig.engine.begin() as db:
        db.execute(text("UPDATE lab_members SET roles=ARRAY[CAST(:role AS text)]"), {"role": role})


def command(rig: Rig, run_id: UUID) -> staff.BenchDrain:
    return staff.BenchDrain(
        schema_version="1.0",
        expected_revision=bench(rig).revision,
        run_id=run_id,
        reason="Замена кабеля",
    )


def drain(rig: Rig, assignment: api.Assignment) -> str:
    roles(rig, "admin")
    body = command(rig, assignment.run.id).model_dump(mode="json")
    response = rig.user.post(rig.bench_path + "/drain", headers=rig.headers(), json=body)
    assert response.status_code == 202, response.text
    assert response.json()["status"] == "PENDING"
    return K5 + "/operations/" + response.json()["id"]


def test_drain_is_pinned_and_admin_only(rig: Rig) -> None:
    snapshot = profile(rig)
    assert snapshot.bench_id == rig.bench and snapshot.reference == bench(rig).profile
    item = snapshot.profile.connections["PA1"][0]
    assert item.role == "drive" and item.channel == "BCM16"
    roles(rig, "teacher")
    assert rig.user.get(rig.bench_path + "/profile").status_code == 403
    roles(rig, "engineer")
    job = rig.ready()
    body = command(rig, job.run.id).model_dump(mode="json")
    path = rig.bench_path + "/drain"
    assert rig.user.post(path, json=body, headers=rig.headers()).status_code == 403
    roles(rig, "admin")
    bad = rig.headers() | {"X-CSRF-Token": "no"}
    assert rig.user.post(path, json=body, headers=bad).status_code == 403
    for reason in (" ", "invalid\x00", "a" * 1025):
        assert (
            rig.user.post(path, json=body | {"reason": reason}, headers=rig.headers()).status_code
            == 422
        )
    rig.fail(job, "EXECUTION_FAILED")
    current = rig.ready()
    assert rig.user.post(path, json=body, headers=rig.headers()).status_code == 409
    body = command(rig, current.run.id).model_dump(mode="json")
    keys = [rig.headers(), rig.headers()]
    with ThreadPoolExecutor(2) as pool:
        submitted = [pool.submit(rig.user.post, path, json=body, headers=key) for key in keys]
        responses = [future.result() for future in submitted]
    assert sorted(r.status_code for r in responses) == [202, 409]
    winner = next(i for i, r in enumerate(responses) if r.status_code == 202)
    key = keys[winner]
    receipt = responses[winner].json()
    assert rig.user.post(path, json=body, headers=key).json() == receipt
    op = K5 + "/operations/" + receipt["id"]
    assert rig.user.get(op).json()["status"] == "PENDING"
    assert bench(rig).state == "BUSY" and bench(rig).problem
    assert profile(rig).drain_run_id == current.run.id
    with rig.engine.begin() as db:
        actor, lab, target, note = db.execute(
            text("""
            SELECT actor_id,lab_id,object_id,reason FROM staff_audit
            WHERE action='scheduleMaintenance'
        """)
        ).one()
        assert actor and lab == LAB_ID and target == rig.bench
        assert str(current.run.id) in note and body["reason"] in note
    roles(rig, "engineer")
    assert rig.user.get(op).status_code == 403
    assert rig.user.post(path, json=body, headers=key).status_code == 403
    rig.fail(current, "RECOVERY_FAILED", instrument="serial")
    assert rig.pulse() == "MAINTENANCE" and rig.poll().status_code == 409
    assert rig.serial().quarantined
    assert bench(rig).state == "MAINTENANCE" and profile(rig).drain_run_id is None
    roles(rig, "admin")
    assert rig.user.get(op).json()["status"] == "SUCCEEDED"
    assert rig.user.post(path, json=body, headers=key).json() == receipt
    resume = rig.command("resume")
    assert rig.pulse() == "SELF_TEST" and rig.serial().quarantined
    assert rig.pulse() == "CONTINUE" and not rig.serial().quarantined
    assert rig.user.get(resume).json()["status"] == "SUCCEEDED"


def test_drain_waits_through_revocation(rig: Rig) -> None:
    assignment = rig.ready()
    op = drain(rig, assignment)
    with rig.engine.begin() as db:
        runner_store.revoke(db, rig.bench)
    assert bench(rig).state == "UNREGISTERED"
    assert rig.poll().status_code == 401
    assert rig.user.get(op).json()["status"] == "PENDING"
    with rig.engine.begin() as db:
        with pytest.raises(ValueError):
            runner_store.issue_invitation(db, rig.bench, LAB_ID, assignment.profile.id)
        db.execute(text("UPDATE runner_runs SET expires_at=now()"))
        assert runner_store.expire_runs(db) == 1
        assert db.scalar(text("SELECT maintenance FROM runner_benches"))
        assert db.scalar(text("SELECT status FROM attempts")) == "QUEUED"
        assert db.scalar(text("SELECT flash_count FROM attempts")) == 0
    assert bench(rig).state == "UNREGISTERED" and rig.poll().status_code == 401
    assert rig.user.get(op).json()["status"] == "SUCCEEDED"


@pytest.mark.parametrize("trial", [True, False])
def test_drain_allows_final_upload(rig: Rig, trial: bool) -> None:
    finish_run(rig, trial)


def finish_run(rig: Rig, trial: bool, *, interrupted: bool = False) -> UUID:
    if trial:
        rig.launch(BASE)
    job = rig.ready()
    assert (job.run.origin.type == "TEST") == trial
    op = drain(rig, job)
    run = K2 + "/runs/" + str(job.run.id)
    heartbeat = rig.heartbeat | {"state": "BUSY", "run_id": str(job.run.id)}
    assert (
        rig.client.post(K2 + "/heartbeats", headers=rig.auth, json=heartbeat).json()["action"]
        == "CONTINUE"
    )
    headers = rig.auth | {"X-Lease-ID": str(job.lease.lease_id)}
    lease = VERSION | {"lease_id": str(job.lease.lease_id)}
    assert rig.client.post(
        run + "/renewals", headers=rig.auth, json=lease | {"request_id": str(uuid4())}
    ).is_success
    assert rig.client.get(run + "/files/firmware", headers=headers).content == rig.image
    for sequence, status in enumerate(("PREPARING", "EXECUTING", "UPLOADING"), 1):
        result = rig.client.put(
            run + "/progress",
            headers=rig.auth,
            json=lease | {"sequence": sequence, "status": status},
        )
        assert result.status_code == 204
        if sequence == 1:
            assert rig.client.post(run + "/flashing", headers=rig.auth, json=lease).is_success
    lab = parse_scenario(BASE if trial else LAB)
    report = execute(
        lab,
        VirtualBench(profile(rig).profile, lab.requirements),
        rig.image,
        sha256=job.firmware.sha256,
    )
    bundle = pack_report(report, job)

    def upload(path: str, data: bytes, content: str) -> None:
        result = rig.client.put(
            run + path,
            headers=headers
            | {"Content-Type": content, "X-Content-SHA256": sha256(data).hexdigest()},
            content=data,
        )
        assert result.is_success, result.text

    upload("/manifest", bundle.manifest, "application/json")
    if interrupted:
        return job.run.id
    for key, data in bundle.objects.items():
        if data:
            upload(f"/objects/{key}/parts/0", data, "application/octet-stream")
    assert rig.user.get(op).json()["status"] == "PENDING"
    final = lease | {"manifest_sha256": sha256(bundle.manifest).hexdigest()}
    ack = rig.client.post(run + "/complete", headers=rig.auth, json=final)
    assert ack.is_success, ack.text
    assert rig.client.post(run + "/complete", headers=rig.auth, json=final).json() == ack.json()
    assert rig.user.get(op).json()["status"] == "SUCCEEDED"
    assert rig.pulse() == "MAINTENANCE" and rig.poll().status_code == 409
    with rig.engine.begin() as db:
        assert db.scalar(text("SELECT status FROM attempts")) == (
            "QUEUED" if trial else "EVALUATING"
        )
        assert db.scalar(text("SELECT count(*) FROM background_jobs")) == (0 if trial else 1)
    return job.run.id


def test_drain_cli_profile_uses_its_own_routing(rig: Rig) -> None:
    source = (EXAMPLES / "profiles/blackpill_basic.yaml").read_text("utf8")
    source = source.replace("  PA5:", "  PA1:")
    key = uuid4()
    with rig.engine.begin() as db:
        content = Content(db)
        version = content.publish(
            content.create("hardware_profile", source).item_id, expected_revision=1
        )
        runner_store.issue_invitation(db, key, LAB_ID, version.id)
    result = rig.user.get(K5 + f"/benches/{key}/profile")
    data = staff.BenchProfile.model_validate(result.json())
    assert data.reference == version.reference() and data.profile.target.platform == "stm32f411ceu6"
    assert "PA1" in data.profile.connections and "PA5" not in data.profile.connections
    assert rig.user.get(K5 + f"/benches/{version.id}/profile").status_code == 404
