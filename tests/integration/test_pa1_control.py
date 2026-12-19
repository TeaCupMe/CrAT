"""Synthetic PA1 exchange over real HTTP handlers and a temporary PostgreSQL schema."""

import json
from collections.abc import Iterator
from dataclasses import replace
from datetime import datetime, timedelta
from hashlib import sha256
from pathlib import Path
from shutil import copyfile
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Connection, Engine, text
from sqlalchemy.exc import IntegrityError
from tests.integration.test_postgres import EXAMPLES
from tests.integration.test_postgres import engine as engine
from tests.integration.test_uart_blocks import synthetic_capture

from crat_contracts import api, staff
from crat_runner.bundle import pack_physical_journal
from crat_runner.demo import samples
from crat_runner.simulation import Firmware
from crat_scenario.hardware import get_platform
from crat_server import (
    evaluation_worker,
    lms_http,
    lms_keys,
    pa1,
    pa1_admin,
    queue_view,
    runner_http,
    runner_store,
    sessions,
    staff_access,
)
from crat_server.artifacts import LocalFiles
from crat_server.main import app

K4 = "/api/v1/lms"
K2 = "/api/v1/runner/physical"
K5 = "/api/v1/staff"
VERSION = {"schema_version": "1.0"}
EXAMPLE = json.loads((EXAMPLES / "contracts/runner.json").read_bytes())


class Control:
    def __init__(
        self,
        db_engine: Engine,
        client: TestClient,
        user: TestClient,
        path: Path,
        patch: pytest.MonkeyPatch,
    ):
        self.engine = db_engine
        self.client = client
        self.user = user
        self.root = path
        self.instance = uuid4()
        login = staff.Login(schema_version="1.0", username="operator", password="temporary")
        with self.engine.begin() as db:
            self.actor = sessions.create_user(db, login, "Operator", bootstrap=True)
            examples = path / "app" / "examples"
            for name in (
                "profiles/blackpill_basic.yaml",
                "scenarios/uart_gpio_control_f411.yaml",
                "rubrics/pa1_functional.yaml",
            ):
                destination = examples / name
                destination.parent.mkdir(parents=True, exist_ok=True)
                copyfile(EXAMPLES / name, destination)
            self.check = pa1_admin.provision(db, self.actor, examples)
            assert pa1_admin.provision(db, self.actor, examples) == self.check
            assert db.scalar(
                text("SELECT roles FROM lab_members WHERE lab_id=:lab AND staff_id=:id"),
                {"lab": pa1.LAB, "id": self.actor},
            ) == ["admin", "engineer"]
            key = lms_keys.issue(db, self.instance)
            private = path / "demo"
            self.teacher, username = pa1_admin.teacher(db, self.actor, self.instance, private)
            code = (private / "code").read_text("ascii")
            login = staff.Login(
                schema_version="1.0",
                username=username,
                password=(private / "password").read_text("ascii"),
            )
        csrf = user.get(K5 + "/session").json()["csrf_token"]
        assert user.post(
            K5 + "/session",
            headers={"X-CSRF-Token": csrf, "Idempotency-Key": str(uuid4())},
            json=login.model_dump(),
        ).is_success
        self.moodle = {"Authorization": "Bearer " + key}
        linked = client.post(
            K4 + "/teacher-links",
            headers=self.moodle,
            json=VERSION | {"teacher_id": "12", "code": code},
        )
        access = VERSION | {
            "teacher_id": "12",
            "link_id": linked.json()["id"],
            "assignment_id": "42",
            "course_id": "7",
        }
        item = client.post(K4 + "/check-catalog", headers=self.moodle, json=access).json()["items"][
            0
        ]
        assert item["laboratory_id"] == str(pa1.LAB) and item["version"]["id"] == str(self.check)
        binding = client.post(
            K4 + "/bindings",
            headers=self.moodle,
            json=access
            | {
                "request_id": str(uuid4()),
                "previous_id": None,
                "check_version_id": str(self.check),
            },
        )
        self.binding = binding.json()["id"]
        virtual = samples(get_platform("stm32f411ceu6"))[Firmware.REFERENCE]
        self.image = virtual.ljust(pa1.SIZE, b"\0")
        assert len(self.image) == pa1.SIZE
        patch.setattr(pa1, "IMAGE", sha256(self.image).hexdigest())
        self.attempt = self.submit(self.image, "QUEUED")
        self.path = f"{K5}/attempts/{self.attempt}"

    def submit(self, image: bytes, status: str) -> UUID:
        meta = json.loads((EXAMPLES / "contracts/moodle.json").read_bytes())["submissions"][0][
            "metadata"
        ]
        meta.update(
            binding_id=self.binding,
            check_version_id=str(self.check),
            external_attempt_id=str(uuid4()),
        )
        meta["firmware"].update(
            size_bytes=len(image), sha256=sha256(image).hexdigest(), object_id=str(uuid4())
        )
        response = self.client.post(
            K4 + "/attempts",
            headers=self.moodle,
            files={
                "metadata": (None, json.dumps(meta), "application/json"),
                "firmware": ("reference.bin", image, "application/octet-stream"),
            },
        )
        assert response.is_success, response.text
        assert response.json()["status"] == status, response.text
        return UUID(response.json()["id"])

    def register(self) -> None:
        with self.engine.begin() as db:
            self.bench, token = pa1_admin.invite(db, self.actor, self.attempt, "Synthetic PA1 test")
            assert db.scalar(text("SELECT expires_at-issued_at FROM pa1_permits")) == timedelta(
                minutes=15
            )
        registration = VERSION | {
            "token": token,
            "runner_version": "0.1.0",
            "supported_schemas": ["1.0"],
            "supported_protocols": ["1.1"],
        }
        for wrong in ("/api/v1/runner", "/api/v1/runner/monitors"):
            assert self.client.post(wrong + "/registrations", json=registration).status_code == 401
        assert (
            self.client.post(
                K2 + "/registrations", json=registration | {"supported_protocols": ["1.0"]}
            ).status_code
            == 409
        )
        response = self.client.post(K2 + "/registrations", json=registration)
        assert response.is_success, response.text
        creds = response.json()
        self.auth = {"Authorization": "Bearer " + creds["token"], "X-Runner-Protocol": "1.1"}
        self.heartbeat = EXAMPLE["heartbeat"] | {
            "profile": creds["profile"],
            "supported_protocols": ["1.1"],
        }
        profile = "/profiles/" + creds["profile"]["id"]
        assert self.client.get("/api/v1/runner" + profile, headers=self.auth).status_code == 401
        assert (
            sha256(self.client.get(K2 + profile, headers=self.auth).content).hexdigest()
            == pa1.PROFILE
        )
        assert (
            self.client.post(K2 + "/heartbeats", headers=self.auth, json=self.heartbeat).json()[
                "action"
            ]
            == "CONTINUE"
        )

    def prepare(self) -> api.Assignment:
        self.register()
        claim = EXAMPLE["claim"]
        result = self.client.post(K2 + "/claims", json=claim, headers=self.auth)
        assert result.is_success, result.text
        job = api.Assignment.model_validate(result.json())
        assert (
            self.client.post(K2 + "/claims", json=claim, headers=self.auth).json()["run"]
            == result.json()["run"]
        )
        assert job.run.origin.type == "STUDENT" and job.run.origin.attempt_id == self.attempt
        self.run = K2 + "/runs/" + str(job.run.id)
        self.headers = self.auth | {"X-Lease-ID": str(job.lease.lease_id)}
        self.lease = VERSION | {"lease_id": str(job.lease.lease_id)}
        assert (
            self.client.get(self.run + "/files/firmware", headers=self.headers).content
            == self.image
        )
        self.progress("PREPARING", 1)
        return job

    def progress(self, status: str, sequence: int) -> None:
        result = self.client.put(
            self.run + "/progress",
            headers=self.auth,
            json=self.lease | {"sequence": sequence, "status": status},
        )
        assert result.status_code == 204, result.text

    def finish(self, *, late: bool = False) -> api.Assignment:
        job = self.prepare()
        assert self.client.post(
            self.run + "/flashing", headers=self.auth, json=self.lease
        ).is_success
        assert (
            self.client.post(self.run + "/flashing", headers=self.auth, json=self.lease).status_code
            == 409
        )
        self.progress("EXECUTING", 2)
        self.progress("UPLOADING", 3)
        report, _, _ = synthetic_capture(late=late)
        for step in report.steps:
            item = step.reading
            if item and item.source.instrument == "host_gpio":
                step.reading = replace(
                    item,
                    quality=item.quality.model_copy(update={"warnings": ("uncalibrated_gpio",)}),
                )
        report.image_sha256 = job.firmware.sha256
        report.runner_version = "0.1.0"
        report.devices = tuple(replace(d, driver=pa1.DRIVERS[d.instrument]) for d in report.devices)
        bundle = pack_physical_journal(report, job.run.id, job.profile, phase_journal=False)

        def upload(path: str, data: bytes, media: str) -> None:
            result = self.client.put(
                self.run + path,
                headers=self.headers
                | {"Content-Type": media, "X-Content-SHA256": sha256(data).hexdigest()},
                content=data,
            )
            assert result.is_success, result.text

        foreign = json.loads(bundle.manifest)
        foreign["hardware"]["instruments"][0]["driver"] = "virtual.jlink"
        altered = json.dumps(foreign).encode()
        assert (
            self.client.put(
                self.run + "/manifest",
                headers=self.headers
                | {
                    "Content-Type": "application/json",
                    "X-Content-SHA256": sha256(altered).hexdigest(),
                },
                content=altered,
            ).status_code
            == 409
        )
        upload("/manifest", bundle.manifest, "application/json")
        for key, data in bundle.objects.items():
            if data:
                upload(f"/objects/{key}/parts/0", data, "application/octet-stream")
        final = self.lease | {"manifest_sha256": sha256(bundle.manifest).hexdigest()}
        receipt = self.client.post(self.run + "/complete", headers=self.auth, json=final)
        assert receipt.is_success, receipt.text
        assert (
            self.client.post(self.run + "/complete", headers=self.auth, json=final).json()
            == receipt.json()
        )
        return job


@pytest.fixture
def control(engine: Engine, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[Control]:
    for module in (sessions, staff_access, runner_http, lms_http):
        monkeypatch.setattr(module, "staff_engine", lambda: engine)
    monkeypatch.setenv("CRAT_ARTIFACT_ROOT", str(tmp_path))
    with (
        TestClient(app, base_url="https://testserver") as client,
        TestClient(app, base_url="https://testserver") as user,
    ):
        yield Control(engine, client, user, tmp_path, monkeypatch)


def test_pa1_control(control: Control) -> None:
    control.submit(control.image[:-1] + b"\x01", "REJECTED")
    job = control.finish()
    with control.engine.begin() as db:
        assert db.execute(
            text("SELECT mode,runner_version,status FROM runner_runs WHERE id=:id"),
            {"id": job.run.id},
        ).one() == ("physical", "0.1.0", "COMPLETED")
        with pytest.raises(ValueError):
            pa1_admin.invite(db, control.actor, control.attempt, "No second authorization")
    result = evaluation_worker.process_one(control.engine, LocalFiles(control.root))
    assert result and result.status == "SUCCEEDED", result
    response = control.client.get(
        f"{K4}/attempts/{control.attempt}",
        headers=control.moodle,
        params={"course_id": "7", "assignment_id": "42", "student_id": "19"},
    )
    assert response.json()["status"] == "COMPLETED", response.text
    assert response.json()["grade"]["value"] == "100.00"
    assert "не калиброваны" in response.json()["feedback"]
    with control.engine.begin() as db:
        metrics = db.execute(text("SELECT analysis FROM evaluations")).scalar_one()["metrics"]
        assert len(metrics) == 28 and all(
            m["elapsed_ns"] is None and m["uncertainty_ns"] is None for m in metrics
        )
        assert (
            db.scalar(
                text("SELECT flash_count FROM attempts WHERE id=:id"), {"id": control.attempt}
            )
            == 1
        )
        with pytest.raises(IntegrityError), db.begin_nested():
            db.execute(
                text("UPDATE runner_runs SET mode='virtual' WHERE id=:id"), {"id": job.run.id}
            )


def test_pa1_control_revoke(control: Control) -> None:
    job = control.prepare()
    with control.engine.begin() as db:
        db.execute(
            text("UPDATE lab_members SET roles=ARRAY['teacher'] WHERE lab_id=:lab"),
            {"lab": pa1.LAB},
        )
    assert (
        control.client.post(
            control.run + "/flashing", json=control.lease, headers=control.auth
        ).status_code
        == 403
    )
    with control.engine.begin() as db:
        db.execute(
            text("UPDATE runner_runs SET expires_at=clock_timestamp() WHERE id=:run"),
            {"run": job.run.id},
        )
        runner_store.expire_runs(db)
        assert db.execute(
            text("SELECT status,flash_count FROM attempts WHERE id=:id"), {"id": control.attempt}
        ).one() == ("TECHNICAL_ERROR", 0)


def test_pa1_control_partial_does_not_grade(control: Control) -> None:
    control.finish(late=True)
    result = evaluation_worker.process_one(control.engine, LocalFiles(control.root))
    assert result and result.status == "SUCCEEDED"
    with control.engine.begin() as db:
        assert db.execute(text("SELECT status,grade FROM attempts")).one() == (
            "TECHNICAL_ERROR",
            None,
        )
        assert not db.scalar(text("SELECT 1 FROM lms_results"))


def test_pa1_control_technical_teacher(control: Control) -> None:
    target = control.root / "teacher"
    with control.engine.begin() as db:
        account, login = pa1_admin.teacher(db, control.actor, control.instance, target)
        assert account != control.actor and login.startswith("pa1-")
        assert db.execute(
            text("""
            SELECT u.can_create_laboratory,m.lab_id,m.roles FROM staff_users u
            JOIN lab_members m ON m.staff_id=u.id WHERE u.id=:id
        """),
            {"id": account},
        ).one() == (False, pa1.LAB, ["teacher"])
        with pytest.raises(ValueError):
            pa1_admin.invite(db, account, control.attempt, "No permission")
        with pytest.raises(FileExistsError):
            pa1_admin.teacher(db, control.actor, control.instance, target)
    link = control.client.post(
        K4 + "/teacher-links",
        headers=control.moodle,
        json=VERSION | {"code": (target / "code").read_text(), "teacher_id": "333"},
    )
    assert link.is_success, link.text
    assert len((target / "password").read_text()) > 32
    with control.engine.begin() as db:
        assert db.scalar(text("SELECT count(*) FROM lms_teacher_links")) == 2


def test_pa1_control_cannot_cross_labs_or_revive_expired_permit(control: Control) -> None:
    control.register()
    with control.engine.begin() as db:
        profile = db.execute(text("SELECT profile_id FROM pa1_control")).scalar_one()
        with pytest.raises(ValueError):
            runner_store.issue_invitation(db, uuid4(), pa1.LAB, profile)
        with pytest.raises(ValueError):
            runner_store.issue_invitation(
                db, uuid4(), sessions.DEFAULT_LAB, profile, mode="physical"
            )
        other = runner_store.issue_invitation(db, uuid4(), sessions.DEFAULT_LAB, profile)
        reg = api.Registration(
            schema_version="1.0",
            token=other,
            runner_version="0.1.0",
            supported_schemas=("1.0",),
            supported_protocols=("1.1",),
        )
        virtual = runner_store.register(db, reg)
    wrong_auth = control.auth | {"Authorization": "Bearer " + virtual.token}
    assert (
        control.client.post(K2 + "/claims", headers=wrong_auth, json=EXAMPLE["claim"]).status_code
        == 401
    )
    assert (
        control.client.post(
            "/api/v1/runner/claims", headers=control.auth, json=EXAMPLE["claim"]
        ).status_code
        == 401
    )
    with control.engine.begin() as db:
        pending = list(queue_view.entries(db, pa1.LAB, queue_view.QueueQuery()))
        assert pending[0].reason == "READY"
        db.execute(
            text("""
            UPDATE pa1_permits SET issued_at=issued_at-interval '16 minutes',
                   expires_at=expires_at-interval '16 minutes'
        """)
        )
    assert (
        control.client.post(K2 + "/claims", headers=control.auth, json=EXAMPLE["claim"]).status_code
        == 403
    )
    with control.engine.begin() as db:
        assert db.scalar(text("SELECT status FROM attempts")) == "TECHNICAL_ERROR"
        assert db.scalar(text("SELECT count(*) FROM runner_runs")) == 0
        with pytest.raises(ValueError):
            pa1_admin.invite(db, control.actor, control.attempt, "Expired")
        pa1_admin.cancel(db, control.actor, control.bench, "End of session")
        assert (
            db.scalar(text("SELECT count(*) FROM staff_audit WHERE action='revokePhysicalRun'"))
            == 1
        )
    assert (
        control.client.post(K2 + "/claims", headers=control.auth, json=EXAMPLE["claim"]).status_code
        == 401
    )


def test_pa1_control_long_flash_and_distinct_attempt(
    control: Control, monkeypatch: pytest.MonkeyPatch
) -> None:
    other = control.submit(control.image, "QUEUED")
    with control.engine.connect() as db:
        assert not db.scalar(text("SELECT 1 FROM pa1_permits"))
        assert not db.scalar(text("SELECT 1 FROM runner_benches"))
    job = control.prepare()
    assert job.run.origin.type == "STUDENT" and job.run.origin.attempt_id != other
    with control.engine.begin() as db:
        with pytest.raises(ValueError):
            pa1_admin.invite(db, control.actor, other, "Already in use")
    first = control.client.post(control.run + "/flashing", headers=control.auth, json=control.lease)
    assert first.is_success
    start = api.Lease.model_validate(first.json()).server_time
    # Model elapsed time in the K2 issuer only. PostgreSQL uses an isolated real transaction.
    stamp = start

    def clock(_db: Connection) -> datetime:
        return stamp

    monkeypatch.setattr(runner_store, "now", clock)
    for elapsed in range(15, 91, 15):
        stamp = start + timedelta(seconds=elapsed)
        response = control.client.post(
            control.run + "/renewals",
            headers=control.auth,
            json=control.lease | {"request_id": str(uuid4())},
        )
        assert response.is_success, response.text
        assert api.Lease.model_validate(response.json()).expires_at == stamp + timedelta(seconds=60)
    control.progress("EXECUTING", 2)
    with control.engine.connect() as db:
        assert db.execute(
            text("SELECT status,flash_count FROM attempts WHERE id=:id"), {"id": other}
        ).one() == ("QUEUED", 0)
        assert db.scalar(text("SELECT count(*) FROM runner_runs")) == 1
