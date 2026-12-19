"""Run a K5 to K2 presence check on a disposable server using synthetic Pi metadata."""

import json
import os
from uuid import UUID

from exchange import HERE, Staff, compose

SETUP = """
import json, secrets
from pathlib import Path
from sqlalchemy import text
from crat_contracts.staff import Login
from crat_server.database import database
from crat_server.home_exchange import NETWORK_LAB, network_profile, publish_demo
from crat_server.sessions import create_user

with database().begin() as db:
    login = Login(schema_version="1.0", username=secrets.token_hex(12),
                  password=secrets.token_urlsafe(32))
    actor = create_user(db, login, "Monitor trial")
    publish_demo(db, actor, Path("examples"), network=True)
    profile = network_profile(db, Path("examples"))
    db.execute(text("UPDATE lab_members SET roles=ARRAY['engineer'] "
                    "WHERE lab_id=:lab AND staff_id=:actor"), {"lab":NETWORK_LAB, "actor":actor})
print(json.dumps(dict(login=login.model_dump(), lab=str(NETWORK_LAB), profile=str(profile))))
"""

SAMPLE = """
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from crat_runner import monitor
from crat_runner.bench_map import Inventory

ca = "/etc/crat-exchange.pem"
with TemporaryDirectory() as tmp:
    directory = Path(tmp)
    mapping = directory / "map.json"
    mapping.write_text(local_map)
    with patch("sys.stdin", StringIO(invitation)):
        if monitor.register_monitor(directory, "https://crat-exchange", ca):
            raise RuntimeError("Monitor registration failed")
    inventory = Inventory.model_validate_json(snapshot)
    with patch.object(monitor, "scan", return_value=inventory):
        if monitor.monitor_pi(directory, mapping, ca, once=True):
            raise RuntimeError("Initial report failed")
        inventory.usb_candidates.serial.clear()
        inventory.usb_access.pop("serial")
        if monitor.monitor_pi(directory, mapping, ca, once=True):
            raise RuntimeError("Disconnection report failed")
"""


def main() -> None:
    project = os.environ.get("COMPOSE_PROJECT_NAME", "")
    if not project.startswith("crat-") or not project.endswith("-local"):
        raise SystemExit("Use a disposable crat-*-local project")
    if compose("port", "web", "80") != "127.0.0.1:9898":
        raise SystemExit("Use loopback bindings")
    settings = json.loads(compose("exec", "-T", "api", "python", "-", source=SETUP))
    staff = Staff(settings["login"])
    lab = f"laboratories/{UUID(settings['lab'])}"
    version = {"schema_version": "1.0"}
    created = staff.request(
        lab + "/monitors",
        version | {"name": "Test Pi", "profile_version_id": settings["profile"]},
    )
    key = UUID(created["bench_id"])
    endpoint = f"benches/{key}/monitor-registration-tokens"
    examples = HERE.parents[1] / "examples/bench"
    try:
        token = staff.request(endpoint, version | {"expected_revision": created["revision"]})
        # Pass the invitation through stdin only. No secrets in argv, logs or persistent volumes.
        source = (
            f"invitation = {token['token']!r}\n"
            f"local_map = {(examples / 'pi3-map.json').read_text('utf8')!r}\n"
            f"snapshot = {(examples / 'synthetic-inventory.json').read_text('utf8')!r}\n"
        )
        output = compose("exec", "-T", "virtual-runner", "python", "-", source=source + SAMPLE)
        initial, lost = [json.loads(line) for line in output.splitlines()[-2:]]
        if initial != dict.fromkeys(("probe", "serial", "host_gpio"), "DETECTED") or lost != (
            initial | {"serial": "MISSING"}
        ):
            raise RuntimeError("Expected a missing CP2102 only")
        row = next(
            m for m in staff.request(lab + "/monitors")["items"] if m["bench_id"] == str(key)
        )
        readings = {i["instrument"]: i["presence"] for i in row["instruments"]}
        if readings != lost or not row["online"] or row["state"] != "MAINTENANCE":
            raise RuntimeError("Staff did not see the current monitor report")
        if any(b["id"] == str(key) for b in staff.request(lab + "/benches")["items"]):
            raise RuntimeError("Unexpected runner capacity")
    finally:
        compose("exec", "-T", "api", "python", "-m", "crat_server.runner_store", "revoke", str(key))
    print("OK K5 / K2 over TLS, PA1, synthetic CP2102 DETECTED -> MISSING, monitor revoked")


if __name__ == "__main__":
    main()
