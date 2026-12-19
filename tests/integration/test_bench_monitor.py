"""A passive Raspberry Pi identity is neither a virtual runner nor a test target."""

import json
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from tests.integration.test_instrument_health import K2, K5, LAB_ID, VERSION, Rig
from tests.integration.test_instrument_health import rig as rig
from tests.integration.test_postgres import EXAMPLES, LAB
from tests.integration.test_postgres import engine as engine

from crat_contracts import api, staff
from crat_scenario import parse_scenario
from crat_server import home_exchange, runner_store
from crat_server.content import Content

MON = K2 + "/monitors"
OBSERVE = MON + "/heartbeats"


def test_home_network_provisions_a_selectable_pa1_card_without_exposing_other_items(
    rig: Rig,
) -> None:
    lab = home_exchange.NETWORK_LAB
    root = f"{K5}/laboratories/{lab}"
    with rig.engine.begin() as db:
        actor = db.execute(text("SELECT id FROM staff_users WHERE username='teacher'")).scalar_one()
        source = (EXAMPLES / "profiles/blackpill_basic.yaml").read_text("utf8")
        content = Content(db)
        legacy = content.publish(
            content.create("hardware_profile", source).item_id, expected_revision=1
        )
        check = home_exchange.publish_demo(db, actor, EXAMPLES, network=True)
        private = home_exchange.network_profile(db, EXAMPLES)
        assert legacy.id != private and not runner_store.profile_allowed(db, lab, legacy.id)
        db.execute(
            text("""
            UPDATE staff_content SET visibility='PRIVATE'
            WHERE item_id=(SELECT item_id FROM published_versions WHERE id=:id)
            """),
            {"id": private},
        )
        assert home_exchange.publish_demo(db, actor, EXAMPLES, network=True) == check
        published = home_exchange.network_profile(db, EXAMPLES)
        assert published not in (legacy.id, private)
        assert not runner_store.profile_allowed(db, lab, private)
        assert runner_store.profile_allowed(db, lab, published)
        assert not runner_store.profile_allowed(db, LAB_ID, published)
        assert home_exchange.publish_demo(db, actor, EXAMPLES, network=True) == check
        assert home_exchange.network_profile(db, EXAMPLES) == published
        assert (
            db.scalar(text("SELECT count(*) FROM staff_audit WHERE action='networkProfile'")) == 2
        )
    data = VERSION | {"name": "Pi 3", "profile_version_id": str(published)}
    assert rig.user.post(root + "/monitors", headers=rig.headers(), json=data).status_code == 403
    with rig.engine.begin() as db:
        home_exchange.bootstrap_network_admin(db, actor)
    cards = rig.user.get(root + "/content").json()["items"]
    (card,) = [c for c in cards if c["visibility"] == "LABORATORY"]
    assert card["published"]["id"] == str(published)
    result = rig.user.post(root + "/monitors", headers=rig.headers(), json=data)
    assert result.is_success, result.text
    bench = result.json()["bench_id"]
    profile = rig.user.get(K5 + f"/benches/{bench}/profile").json()["profile"]
    assert profile["id"] == "blackpill_pa1"
    assert profile["connections"]["PA1"][0]["channel"] == "BCM27"
    assert "PA5" not in profile["connections"]


def recent(rig: Rig) -> staff.BenchMonitor:
    response = rig.user.get(rig.lab_path + "/monitors")
    assert response.is_success, response.text
    (monitor,) = staff.BenchMonitorPage.model_validate(response.json()).items
    return monitor


def create_monitor(rig: Rig) -> staff.BenchMonitor:
    draft = rig.user.post(
        rig.lab_path + "/content",
        headers=rig.headers(),
        json=VERSION
        | {
            "name": "Blue",
            "visibility": "LABORATORY",
            "kind": "hardware_profile",
            "source_yaml": (EXAMPLES / "profiles/bluepill_basic.yaml").read_text("utf8"),
        },
    ).json()
    published = rig.user.post(
        K5 + f"/content/{draft['item_id']}/versions",
        headers=rig.headers(),
        json=VERSION | {"expected_revision": 1, "comment": "monitor"},
    ).json()
    data = VERSION | {"name": "Raspberry Pi", "profile_version_id": published["reference"]["id"]}
    key = rig.headers()
    path = rig.lab_path + "/monitors"
    assert rig.user.post(path, json=data).status_code == 403
    response = rig.user.post(path, json=data, headers=key)
    assert response.is_success, response.text
    assert rig.user.post(path, json=data, headers=key).json() == response.json()
    created = staff.BenchMonitor.model_validate(response.json())
    assert not created.online and not created.registered and not created.invitation_pending
    assert created == recent(rig)
    return created


def registration(rig: Rig, protocol: str) -> api.RunnerCredentials:
    created = create_monitor(rig)
    bench = K5 + f"/benches/{created.bench_id}"
    command = VERSION | {"expected_revision": created.revision}
    key = rig.headers()
    invite = bench + "/monitor-registration-tokens"
    assert (
        rig.user.post(bench + "/registration-tokens", headers=key, json=command).status_code == 404
    )
    response = rig.user.post(invite, headers=key, json=command)
    assert response.is_success, response.text
    assert rig.user.post(invite, headers=key, json=command).status_code == 409
    assert recent(rig).invitation_pending
    body = VERSION | {
        "token": response.json()["token"],
        "runner_version": "0.1.0",
        "supported_schemas": ["1.0"],
        "supported_protocols": [protocol],
    }
    assert rig.client.post(K2 + "/registrations", json=body).status_code == 401
    assert (
        rig.client.post(
            MON + "/registrations", json=body | {"supported_protocols": ["9.0"]}
        ).status_code
        == 409
    )
    grant = rig.client.post(MON + "/registrations", json=body)
    assert grant.is_success, grant.text
    assert rig.client.post(MON + "/registrations", json=body).status_code == 401
    identity = api.RunnerCredentials.model_validate(grant.json())
    assert identity.protocol_version == protocol and identity.bench_id == created.bench_id
    enrolled = recent(rig)
    assert enrolled.state == "OFFLINE" and enrolled.registered and not enrolled.invitation_pending
    assert not enrolled.instruments and enrolled.last_seen is None
    return identity


def pulse(identity: api.RunnerCredentials) -> api.MonitorHeartbeat:
    return api.MonitorHeartbeat(
        schema_version="1.0",
        profile=identity.profile,
        state="INITIALIZING",
        self_test="PENDING",
        runner_version="0.1.0",
        supported_schemas=("1.0",),
        supported_protocols=(identity.protocol_version,),
        instruments=(
            api.MonitorInstrument(instrument="probe", driver="jlink", presence="MISSING"),
            api.MonitorInstrument(instrument="serial", driver="usb_uart", presence="MISSING"),
            api.MonitorInstrument(
                instrument="host_gpio", driver="rpi_gpio", presence="INACCESSIBLE"
            ),
        ),
    )


def credentials(identity: api.RunnerCredentials) -> dict[str, str]:
    return {
        "Authorization": "Bearer " + identity.token,
        "X-Runner-Protocol": identity.protocol_version,
    }


@pytest.mark.parametrize("protocol", ["1.0", "1.1"])
def test_monitor_report_and_loss(rig: Rig, protocol: str) -> None:
    identity = registration(rig, protocol)
    auth = credentials(identity)
    base = K5 + f"/benches/{identity.bench_id}"
    profile = rig.user.get(base + "/profile").json()
    assert profile["reference"] == identity.profile.model_dump(mode="json")
    assert rig.client.get(K2 + f"/profiles/{identity.profile.id}", headers=auth).is_success
    assert rig.client.get(K2 + f"/profiles/{uuid4()}", headers=auth).status_code == 404
    body = pulse(identity)
    data = body.model_dump(mode="json")
    assert rig.client.post(OBSERVE, headers=rig.auth, json=data).status_code == 401
    assert (
        rig.client.post(OBSERVE, headers=auth | {"X-Runner-Protocol": "9.0"}, json=data).status_code
        == 409
    )
    for change in (
        {"state": "READY"},
        {"self_test": "PASSED"},
        {"run_id": str(uuid4())},
        {"instruments": [data["instruments"][0]] * 2},
        {"instruments": [data["instruments"][0] | {"presence": "AVAILABLE"}]},
        {"channels": ["SWD"]},
        {"serial": "private"},
    ):
        assert rig.client.post(OBSERVE, headers=auth, json=data | change).status_code == 422
    for change in (
        {"instruments": list[object]()},
        {"profile": data["profile"] | {"version": 900}},
        {"supported_protocols": ["9.0"]},
    ):
        assert rig.client.post(OBSERVE, headers=auth, json=data | change).status_code == 409
    assert recent(rig).last_seen is None
    connected = data | {"instruments": [i | {"presence": "DETECTED"} for i in data["instruments"]]}
    for payload in (connected, data):
        reply = rig.client.post(OBSERVE, headers=auth, json=payload)
        assert reply.status_code == 200 and reply.json()["action"] == "MAINTENANCE"
        assert reply.json()["protocol_version"] == protocol
        current = recent(rig)
        assert current.online and current.state == "MAINTENANCE" and current.last_seen
        assert current.model_dump(mode="json")["instruments"] == payload["instruments"]
    with rig.engine.begin() as db:
        row = db.execute(
            text("""
            SELECT heartbeat,monitor_heartbeat,faults FROM runner_benches WHERE mode='monitor'
        """)
        ).one()
        assert (
            row.heartbeat is None
            and not row.faults
            and "runner_version" not in row.monitor_heartbeat
        )
        db.execute(
            text("""
            UPDATE runner_benches SET heartbeat_at=now()-interval '60 seconds' WHERE mode='monitor'
        """)
        )
    offline = recent(rig)
    assert (
        not offline.online
        and offline.state == "OFFLINE"
        and offline.instruments == body.instruments
    )
    with rig.engine.begin() as db:
        runner_store.revoke(db, identity.bench_id)
        with pytest.raises(ValueError):
            runner_store.issue_invitation(db, identity.bench_id, LAB_ID, identity.profile.id)
        runner_store.issue_invitation(
            db, identity.bench_id, LAB_ID, identity.profile.id, mode="monitor"
        )
    assert rig.client.post(OBSERVE, headers=auth, json=data).status_code == 401
    revoked = recent(rig)
    assert (
        revoked.state == "UNREGISTERED" and not revoked.instruments and revoked.invitation_pending
    )


def test_monitor_cannot_run_or_appear_as_capacity(rig: Rig) -> None:
    identity = registration(rig, "1.0")
    auth = credentials(identity)
    base = K5 + f"/benches/{identity.bench_id}"
    assert rig.client.post(
        OBSERVE, headers=auth, json=pulse(identity).model_dump(mode="json")
    ).is_success
    assert rig.client.post(K2 + "/heartbeats", headers=auth, json=rig.heartbeat).status_code == 401
    assert rig.client.post(K2 + "/claims", headers=auth, json=rig.claim).status_code == 401
    assert [b["id"] for b in rig.user.get(rig.lab_path + "/benches").json()["items"]] == [
        str(rig.bench)
    ]
    assert rig.user.get(base + "/health").status_code == 404
    command = VERSION | {"expected_revision": recent(rig).revision, "reason": "test"}
    for action in ("self_test", "resume", "maintenance", "recover"):
        assert (
            rig.user.post(
                base + "/commands", headers=rig.headers(), json=command | {"action": action}
            ).status_code
            == 404
        )
    assert (
        rig.user.post(
            base + "/drain", headers=rig.headers(), json=command | {"run_id": str(uuid4())}
        ).status_code
        == 404
    )
    job = rig.ready()
    path = K2 + f"/runs/{job.run.id}"
    assert rig.client.get(path, headers=auth).status_code == 401
    lease = VERSION | {"lease_id": str(job.lease.lease_id)}
    assert rig.client.post(path + "/flashing", headers=auth, json=lease).status_code == 401
    assert (
        rig.client.get(
            path + "/files/firmware", headers=auth | {"X-Lease-ID": lease["lease_id"]}
        ).status_code
        == 401
    )
    draft = rig.user.post(
        rig.lab_path + "/content",
        headers=rig.headers(),
        json=VERSION
        | {"kind": "scenario", "source_yaml": LAB, "visibility": "PRIVATE", "name": "No monitor"},
    ).json()
    result = rig.user.post(
        K5 + f"/content/{draft['item_id']}/validate",
        headers=rig.headers(),
        json=VERSION | {"expected_revision": 1},
    )
    assert result.json()["compatible_benches"] == [str(rig.bench)]
    for target in (
        {"bench_id": str(identity.bench_id)},
        {"profile_version_id": str(identity.profile.id)},
    ):
        metadata = (
            VERSION
            | target
            | {
                "draft_item_id": draft["item_id"],
                "draft_revision": 1,
                "firmware": rig.firmware.model_dump(mode="json"),
            }
        )
        result = rig.user.post(
            rig.lab_path + "/test-runs",
            headers=rig.headers(),
            files={
                "metadata": ("meta.json", json.dumps(metadata), "application/json"),
                "firmware": ("known.bin", rig.image, "application/octet-stream"),
            },
        )
        assert result.status_code == 404, result.text
    with rig.engine.begin() as db:
        capacity = runner_store.Capacity(db, {LAB_ID})
        assert capacity.counts(LAB_ID, parse_scenario(LAB).requirements) == (1, 0)
        assert not db.scalar(text("SELECT count(*) FROM test_requests"))
        assert not db.scalar(text("SELECT count(*) FROM bench_operations"))
        for sql in (
            "UPDATE runner_benches SET maintenance=false WHERE mode='monitor'",
            "UPDATE runner_benches SET mode='virtual' WHERE mode='monitor'",
            "UPDATE runner_benches SET mode='monitor' WHERE mode='virtual'",
            "UPDATE runner_runs SET bench_id="
            "(SELECT bench_id FROM runner_benches WHERE mode='monitor')",
        ):
            with pytest.raises(IntegrityError), db.begin_nested():
                db.execute(text(sql))
        db.execute(text("UPDATE lab_members SET roles=ARRAY['teacher']"))
    assert rig.user.get(rig.lab_path + "/monitors").status_code == 403
    assert rig.user.get(base + "/profile").status_code == 403
    assert rig.user.get(K5 + f"/laboratories/{uuid4()}/monitors").status_code == 404
