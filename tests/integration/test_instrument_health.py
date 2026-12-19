"""Q3 against real K2/K4/K5 endpoints, within an isolated PostgreSQL schema."""

import json
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from httpx2 import Response
from sqlalchemy import Engine, text
from tests.integration.test_postgres import BASE, EXAMPLES, LAB, sample_deliveries
from tests.integration.test_postgres import engine as engine

from crat_contracts import api, staff
from crat_runner.demo import samples
from crat_runner.simulation import Firmware
from crat_scenario import parse_scenario
from crat_scenario.hardware import get_platform
from crat_server import (
    lms_catalog,
    lms_http,
    lms_keys,
    runner_http,
    runner_store,
    sessions,
    staff_access,
)
from crat_server.artifacts import LocalFiles
from crat_server.attempts import Attempts
from crat_server.content import Content
from crat_server.main import app

K2 = "/api/v1/runner"
K5 = "/api/v1/staff"
LAB_ID = sessions.DEFAULT_LAB
VERSION = {"schema_version": "1.0"}


class Rig:
    def __init__(self, db_engine: Engine, user: TestClient, client: TestClient, path: Path):
        self.engine = db_engine
        self.user = user
        self.client = client
        self.bench = uuid4()
        self.bench_path = K5 + f"/benches/{self.bench}"
        self.lab_path = K5 + f"/laboratories/{LAB_ID}"
        instance = uuid4()
        _, deliveries = sample_deliveries(db_engine, instance, lab=LAB_ID)
        meta = deliveries[0][0]
        self.image = samples(get_platform("stm32f103c8t6"))[Firmware.REFERENCE]
        firmware = meta.firmware.model_copy(
            update={"size_bytes": len(self.image), "sha256": sha256(self.image).hexdigest()}
        )
        self.firmware = firmware
        self.attempt = Attempts(db_engine, LocalFiles(path)).submit(
            instance, meta.model_copy(update={"firmware": firmware}), self.image
        )
        self.path = K5 + f"/attempts/{self.attempt.id}"
        login = staff.Login(schema_version="1.0", username="teacher", password="temporary")
        with db_engine.begin() as db:
            secret = lms_keys.issue(db, instance)
            actor = sessions.create_user(db, login, "Teacher", bootstrap=True)
            db.execute(text("UPDATE lab_members SET roles=ARRAY['engineer','teacher']"))
            code = lms_catalog.issue_code(db, instance, actor)
            content = Content(db)
            profile = content.publish(
                content.create(
                    "hardware_profile",
                    (EXAMPLES / "profiles/bluepill_basic.yaml").read_text("utf8"),
                ).item_id,
                expected_revision=1,
            )
            credentials = runner_store.register(
                db,
                api.Registration(
                    schema_version="1.0",
                    token=runner_store.issue_invitation(db, self.bench, LAB_ID, profile.id),
                    runner_version="0.1.0",
                    supported_schemas=("1.0",),
                    supported_protocols=("1.0",),
                ),
            )
        self.auth = {"Authorization": "Bearer " + credentials.token, "X-Runner-Protocol": "1.0"}
        example = json.loads((EXAMPLES / "contracts/runner.json").read_bytes())
        self.heartbeat = example["heartbeat"] | {
            "profile": profile.reference().model_dump(mode="json")
        }
        self.claim = example["claim"]
        self.csrf = user.get(K5 + "/session").json()["csrf_token"]
        self.csrf = user.post(
            K5 + "/session", json=login.model_dump(), headers=self.headers()
        ).json()["csrf_token"]
        assert user.get(self.path + "/run-budget").status_code == 404
        headers = {"Authorization": "Bearer " + secret}
        linked = client.post(
            "/api/v1/lms/teacher-links",
            headers=headers,
            json=VERSION | {"teacher_id": "42", "code": code},
        ).json()
        assert client.post(
            "/api/v1/lms/check-catalog",
            headers=headers,
            json=VERSION
            | {
                "teacher_id": "42",
                "link_id": linked["id"],
                "assignment_id": meta.assignment_id,
                "course_id": meta.course_id,
            },
        ).is_success

    def headers(self) -> dict[str, str]:
        return {"X-CSRF-Token": self.csrf, "Idempotency-Key": str(uuid4())}

    def health(self) -> staff.BenchHealth:
        return staff.BenchHealth.model_validate(self.user.get(self.bench_path + "/health").json())

    def serial(self) -> staff.InstrumentCounter:
        return next(d for d in self.health().instruments if d.instrument == "serial")

    def budget(self) -> staff.RunBudget:
        return staff.RunBudget.model_validate(self.user.get(self.path + "/run-budget").json())

    def pulse(self) -> str:
        return self.client.post(K2 + "/heartbeats", headers=self.auth, json=self.heartbeat).json()[
            "action"
        ]

    def poll(self) -> Response:
        return self.client.post(
            K2 + "/claims", headers=self.auth, json=self.claim | {"request_id": str(uuid4())}
        )

    def command(self, action: str) -> str:
        bench = self.user.get(self.lab_path + "/benches").json()["items"][0]
        response = self.user.post(
            self.bench_path + "/commands",
            headers=self.headers(),
            json=VERSION
            | {"expected_revision": bench["revision"], "action": action, "reason": "test"},
        )
        assert response.status_code == 202, response.text
        return K5 + "/operations/" + response.json()["id"]

    def grant(self, key: dict[str, str]) -> Response:
        return self.user.post(
            self.path + "/extra-runs", headers=key, json=VERSION | {"reason": "test"}
        )

    def ready(self) -> api.Assignment:
        with self.engine.begin() as db:
            db.execute(text("UPDATE attempts SET available_at=clock_timestamp()"))
        assert self.pulse() == "CONTINUE"
        result = self.poll()
        assert result.status_code == 200, result.text
        return api.Assignment.model_validate(result.json())

    def fail(
        self,
        assignment: api.Assignment,
        code: str,
        *,
        instrument: str | None = None,
        flash: bool = False,
    ) -> None:
        path = K2 + "/runs/" + str(assignment.run.id)
        lease = VERSION | {"lease_id": str(assignment.lease.lease_id)}
        assert (
            self.client.put(
                path + "/progress",
                headers=self.auth,
                json=lease | {"sequence": 1, "status": "PREPARING"},
            ).status_code
            == 204
        )
        if flash:
            for _ in range(2):
                assert self.client.post(
                    path + "/flashing", headers=self.auth, json=lease
                ).is_success
        body = lease | {
            "stage": "FLASHING" if flash else "PREPARING",
            "code": code,
            "instrument": instrument,
        }
        assert (
            self.client.post(
                path + "/failures", headers=self.auth, json=body | {"instrument": "unknown"}
            ).status_code
            == 422
        )
        for _ in range(2):
            result = self.client.post(path + "/failures", headers=self.auth, json=body)
            assert result.status_code == 200 and result.json()["run"]["status"] == "FAILED"

    def launch(self, source: str) -> None:
        item = self.user.post(
            self.lab_path + "/content",
            headers=self.headers(),
            json=VERSION
            | {"kind": "scenario", "source_yaml": source, "visibility": "PRIVATE", "name": "Q3"},
        ).json()
        metadata = VERSION | {
            "bench_id": str(self.bench),
            "draft_item_id": item["item_id"],
            "draft_revision": 1,
            "firmware": self.firmware.model_dump(mode="json"),
        }
        result = self.user.post(
            self.lab_path + "/test-runs",
            headers=self.headers(),
            files={
                "metadata": ("test.json", json.dumps(metadata), "application/json"),
                "firmware": ("sample.bin", self.image, "application/octet-stream"),
            },
        )
        assert result.status_code == 202, result.text


@pytest.fixture
def rig(engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Rig]:
    for module in (sessions, staff_access, runner_http, lms_http):
        monkeypatch.setattr(module, "staff_engine", lambda: engine)
    monkeypatch.setenv("CRAT_ARTIFACT_ROOT", str(tmp_path))
    with (
        TestClient(app, base_url="https://testserver") as user,
        TestClient(app, base_url="https://testserver") as client,
    ):
        yield Rig(engine, user, client, tmp_path)


def test_quarantine_preserves_independent_tasks(rig: Rig) -> None:
    for count in (1, 2, 3):
        rig.fail(rig.ready(), "DEVICE_UNAVAILABLE", instrument="serial")
        serial = rig.serial()
        assert serial.failures == count and serial.quarantined == (count == 3)
        assert serial.last_failure and serial.last_failure.code == "DEVICE_UNAVAILABLE"
    assert rig.health().failures == 0
    rig.launch(BASE)
    with rig.engine.begin() as db:
        db.execute(text("UPDATE attempts SET available_at=clock_timestamp()"))
    assert rig.pulse() == "CONTINUE"
    with rig.engine.begin() as db:
        capacity = runner_store.Capacity(db, {LAB_ID})
        assert capacity.counts(LAB_ID, parse_scenario(LAB).requirements) == (1, 0)
        assert capacity.counts(LAB_ID, parse_scenario(BASE).requirements) == (1, 1)
    assignment = api.Assignment.model_validate(rig.poll().json())
    assert assignment.run.origin.type == "TEST"
    rig.fail(assignment, "EXECUTION_FAILED")
    assert rig.pulse() == "CONTINUE" and rig.poll().status_code == 204
    assert rig.serial().quarantined
    op = rig.command("recover")
    assert rig.pulse() == "SELF_TEST"
    assert rig.serial().quarantined
    assert rig.pulse() == "CONTINUE"
    assert rig.user.get(op).json()["status"] == "SUCCEEDED" and rig.serial().failures == 0
    rig.fail(rig.ready(), "RECOVERY_FAILED")
    assert rig.health().quarantined and rig.pulse() == "MAINTENANCE"
    assert rig.poll().status_code == 409
    rig.command("maintenance")
    resume = rig.command("resume")
    assert rig.pulse() == "SELF_TEST"
    with rig.engine.begin() as db:
        db.execute(text("UPDATE lab_members SET roles=ARRAY['teacher']"))
    rig.pulse()
    assert rig.user.get(rig.bench_path + "/health").status_code == 403
    with rig.engine.begin() as db:
        db.execute(text("UPDATE lab_members SET roles=ARRAY['engineer']"))
    assert rig.user.get(resume).json()["status"] == "FAILED" and rig.health().quarantined
    assert rig.user.get(rig.path + "/run-budget").status_code == 403
    assert rig.grant(rig.headers()).status_code == 403


def test_critical_instrument_failure_needs_confirmed_recovery(rig: Rig) -> None:
    rig.fail(rig.ready(), "RECOVERY_FAILED", instrument="serial")
    assert rig.serial().quarantined and rig.serial().failures == 1
    assert rig.pulse() == "CONTINUE" and rig.serial().quarantined
    op = rig.command("self_test")
    assert rig.pulse() == "SELF_TEST"
    partial = rig.heartbeat | {
        "instruments": [d for d in rig.heartbeat["instruments"] if d["instrument"] != "serial"]
    }
    result = rig.client.post(K2 + "/heartbeats", headers=rig.auth, json=partial)
    assert result.is_success and rig.serial().quarantined
    assert rig.user.get(op).json()["status"] == "FAILED"
    assert rig.user.get(rig.command("maintenance")).json()["status"] == "SUCCEEDED"
    resume = rig.command("resume")
    assert rig.pulse() == "SELF_TEST" and rig.serial().quarantined
    assert rig.pulse() == "CONTINUE" and not rig.serial().quarantined
    assert rig.user.get(resume).json()["status"] == "SUCCEEDED"


def test_one_extra_flash(rig: Rig) -> None:
    assert (
        rig.budget().reason_code == "invalid_status" and rig.grant(rig.headers()).status_code == 409
    )
    for count in (1, 2, 3):
        rig.fail(rig.ready(), "EXECUTION_FAILED", flash=True)
        assert rig.budget().flash_count == count
    assert rig.budget().can_request_extra and rig.health().failures == 0
    assert rig.grant(rig.headers() | {"X-CSRF-Token": "wrong"}).status_code == 403
    keys = [rig.headers(), rig.headers()]
    with ThreadPoolExecutor(2) as pool:
        responses = list(pool.map(rig.grant, keys))
    assert sorted(r.status_code for r in responses) == [202, 409]
    winner = next(i for i, r in enumerate(responses) if r.status_code == 202)
    approved = responses[winner].json()
    op = K5 + "/operations/" + approved["id"]
    assert approved["status"] == "SUCCEEDED" and rig.user.get(op).json() == approved
    assert rig.grant(keys[winner]).json() == approved
    rig.fail(rig.ready(), "INVALID_FILE")
    budget = rig.budget()
    assert (
        budget.extra_granted and not budget.extra_consumed and budget.extra_assignment_losses == 1
    )
    rig.fail(rig.ready(), "EXECUTION_FAILED", flash=True)
    budget = rig.budget()
    assert budget.flash_count == 4 and budget.extra_consumed and budget.assignment_losses == 0
    assert budget.reason_code == "already_granted" and rig.grant(rig.headers()).status_code == 409
    with rig.engine.begin() as db:
        assert db.scalar(text("SELECT status FROM attempts")) == "TECHNICAL_ERROR"
        assert (
            db.scalar(text("SELECT count(*) FROM staff_audit WHERE action='requestExtraRun'")) == 1
        )
        assert db.scalar(text("SELECT count(*) FROM lms_results")) == 0
        db.execute(text("DELETE FROM moodle_firmware_access"))
    assert rig.user.get(op).status_code == 404 and rig.grant(keys[winner]).status_code == 404


def test_extra_guard_after_preparation_failures(rig: Rig) -> None:
    with rig.engine.begin() as db:
        db.execute(text("UPDATE attempts SET status='TECHNICAL_ERROR',assignment_losses=5"))
    assert rig.grant(rig.headers()).status_code == 202
    for losses in range(1, 6):
        rig.fail(rig.ready(), "INVALID_FILE")
        budget = rig.budget()
        assert budget.assignment_losses == losses + 5 and budget.extra_assignment_losses == losses
        assert not budget.extra_consumed
    assert rig.grant(rig.headers()).status_code == 409
    with rig.engine.begin() as db:
        assert db.scalar(text("SELECT status FROM attempts")) == "TECHNICAL_ERROR"
