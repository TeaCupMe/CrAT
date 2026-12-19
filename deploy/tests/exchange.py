"""Exercise Moodle replay on disposable, loopback-only projects with either virtual worker."""

import argparse
import base64
import json
import os
import subprocess
import time
from decimal import Decimal
from http.client import HTTPConnection
from http.cookies import SimpleCookie
from pathlib import Path
from uuid import UUID, uuid4

HERE = Path(__file__).resolve().parent
SETUP = """
import json, os, secrets
from pathlib import Path
from uuid import UUID
from crat_contracts.staff import Login
from crat_server.database import database
from crat_server.demo_worker import samples
from crat_server.lms_catalog import issue_code
from crat_server.home_exchange import publish_demo
from crat_server.sessions import create_user
from crat_scenario.hardware import get_platform
with database().begin() as db:
    login = Login(schema_version="1.0", username=secrets.token_hex(12),
                  password=secrets.token_urlsafe(32))
    staff = create_user(db, login, "Integration trial")
    version = publish_demo(db, staff, Path("examples"), network=network)
    code = issue_code(db, UUID(os.environ["CRAT_MOODLE_INSTANCE"]), staff)
    images = samples(get_platform("stm32f411ceu6"))
print(json.dumps(dict(login=login.model_dump(), code=code, version=str(version),
                      images=[v.hex() for v in images.values()])))
"""


def compose(*args: str, source: str = "") -> str:
    result = subprocess.run(
        ["docker", "compose", "--profile", "demo", "--profile", "virtual", *args],
        cwd=HERE.parent,
        input=source,
        text=True,
        encoding="utf8",
        stdout=subprocess.PIPE,
        check=True,
    )
    return result.stdout.strip()


def moodle(phase: str, **data: object) -> dict:
    encoded = base64.b64encode(json.dumps(dict(phase=phase, **data)).encode()).decode()
    source = (
        (HERE / "exchange.php")
        .read_text("utf8")
        .replace("<?php", f"<?php define('CRAT_TRIAL', '{encoded}');", 1)
    )
    output = compose("exec", "-T", "--user", "www-data", "moodle", "php", source=source)
    for line in output.splitlines():
        if line.startswith("CRAT_TEST="):
            return json.loads(line.split("=", 1)[1])
    raise RuntimeError("Moodle CLI failed to produce a test result")


def register_runner() -> None:
    token = compose(
        "exec",
        "-T",
        "api",
        "python",
        "-",
        source="""
from pathlib import Path
from uuid import uuid4
from crat_server.database import database
from crat_server.home_exchange import NETWORK_LAB, network_profile
from crat_server.runner_store import issue_invitation
with database().begin() as db:
    token = issue_invitation(db, uuid4(), NETWORK_LAB, network_profile(db, Path("examples")))
print(token)
""",
    )
    compose(
        "run",
        "--rm",
        "-T",
        "--no-deps",
        "virtual-runner",
        "crat-runner",
        "register-virtual",
        "--state",
        "/var/lib/crat/runner",
        "--origin",
        "https://crat-exchange",
        "--ca-file",
        "/etc/crat-exchange.pem",
        source=token + "\n",
    )
    compose("up", "-d", "--no-build", "--no-deps", "virtual-runner")


class Staff:
    """Exercise the direct loopback nginx upstream of this test project only."""

    def __init__(self, login: dict):
        self.session = SimpleCookie()
        self.headers = {"Host": "crat.crtech.space", "X-Forwarded-Proto": "https"}
        self.headers["X-CSRF-Token"] = self.request("session")["csrf_token"]
        self.headers["X-CSRF-Token"] = self.request("session", login)["csrf_token"]

    def request(
        self,
        path: str,
        body: dict | None = None,
        status: int = 200,
        *,
        method: str = "POST",
        key: str | None = None,
    ) -> dict:
        conn = HTTPConnection("127.0.0.1", 9898, timeout=15)
        try:
            meta = self.headers.copy()
            if self.session:
                meta["Cookie"] = self.session.output(header="", sep=";").strip()
            if body is not None:
                meta["Content-Type"] = "application/json"
                meta["Idempotency-Key"] = key or str(uuid4())
            conn.request(
                "GET" if body is None else method,
                "/api/v1/staff/" + path,
                None if body is None else json.dumps(body),
                headers=meta,
            )
            reply = conn.getresponse()
            if reply.status != status:
                raise RuntimeError(f"{path}: expected {status}, got {reply.status}")
            if cookie := reply.getheader("Set-Cookie"):
                self.session.load(cookie)
            return json.loads(reply.read())
        finally:
            conn.close()

    def policy(self, binding: str, *, extended: bool) -> None:
        path = f"assignments/{UUID(binding)}/report-policy"
        old = self.request(path)["policy"]
        changed = old | {
            "mode": "extended" if extended else "minimal",
            "visible_criteria": ["initialization"] if extended else [],
            "visible_details": ["boot_reply"] if extended else [],
        }
        card = self.request(path, changed, method="PUT")
        active = self.request(path)
        if (
            card["revision"] != old["expected_revision"] + 1
            or active["policy"] != changed | {"expected_revision": card["revision"]}
            or not active["effective_from"]
        ):
            raise RuntimeError("Report policy was not saved")


def resolve_grade(login: dict, course: dict, attempt: str) -> None:
    request = Staff(login).request
    path = "attempts/" + attempt
    if moodle("refresh", **course) != {"authorized": True}:
        raise RuntimeError("Teacher could not refresh course access")
    if request(path + "/report")["delivery"] != "blocked":
        raise RuntimeError("Missing conflict in staff journal")
    command = {
        "schema_version": "1.0",
        "expected_revision": 1,
        "value": "72",
        "scale": {"maximum": "100"},
        "reason": "Teacher confirmed the observed Moodle grade",
    }
    request(path + "/manual-grades", command, status=403)
    if moodle("approve", **course) != {"approved": attempt}:
        raise RuntimeError("Approval for the wrong attempt")
    key = str(uuid4())
    result = request(path + "/manual-grades", command, key=key)
    if result["revision"] != 2 or Decimal(result["value"]) != 72:
        raise RuntimeError("Unexpected revision")
    if request(path + "/manual-grades", command, key=key) != result:
        raise RuntimeError("Replay created another grade")
    if moodle("resolved", **course) != {"ack": 2}:
        raise RuntimeError("Missing Moodle acknowledgement")
    if request(path + "/report")["delivery"] != "confirmed":
        raise RuntimeError("Missing confirmation in CrAT")
    print("OK K4 approval, K5 decision, replay, grade 72 revision 2 confirmed")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--network", action="store_true", help="Require K2/K3 and S6")
    parser.add_argument("--policies", action="store_true", help="Change report visibility offline")
    parser.add_argument(
        "--resolve", action="store_true", help="Confirm a manual grade through K4 and K5"
    )
    options = parser.parse_args()
    network = options.network
    project = os.environ.get("COMPOSE_PROJECT_NAME", "")
    if not project.startswith("crat-") or not project.endswith("-local"):
        raise SystemExit("Use a disposable crat-*-local project")
    for service, port in (("web", 9898), ("moodle", 9899)):
        if compose("port", service, "80") != f"127.0.0.1:{port}":
            raise SystemExit("Use loopback bindings")
    active = set(compose("ps", "--services", "--status", "running").splitlines())
    required = {"worker", "scheduler"} if network else {"demo-worker"}
    if missing := (required | {"cron", "crat-exchange", "api", "moodle"}) - active:
        raise SystemExit(f"Missing services: {sorted(missing)}")
    settings = json.loads(
        compose("exec", "-T", "api", "python", "-", source=f"network={network}\n" + SETUP)
    )
    if network and "virtual-runner" not in active:
        register_runner()
    login = settings.pop("login")
    images = settings.pop("images")
    course = moodle("configure", **settings)
    print("K4 teacher linked, catalog read, assignment configured", flush=True)
    compose("stop", "crat-exchange")
    try:
        if options.policies:
            staff = Staff(login)
            if moodle("submit", **course, images=images[:1]) != {"queued": 1}:
                raise RuntimeError("Missing first submission")
            staff.policy(course["binding"], extended=True)
            # Moodle records submission times in whole seconds.
            time.sleep(1.1)
            if moodle("submit", **course, images=images[1:], offset=1) != {"queued": 2}:
                raise RuntimeError("Missing second submission")
            staff.policy(course["binding"], extended=False)
            time.sleep(1.1)
            print("Changed report policy twice before delivering either submission", flush=True)
        elif moodle("submit", **course, images=images) != {"queued": 2}:
            raise RuntimeError("Missing offline snapshots")
        print("Two final submissions saved while the transport was offline", flush=True)
        compose(
            "exec",
            "-T",
            "--user",
            "www-data",
            "moodle",
            "php",
            "admin/cli/scheduled_task.php",
            "--execute=\\local_cratprobe\\task\\deliver",
        )
    finally:
        compose("start", "crat-exchange")
    deadline = time.monotonic() + 540
    status = None
    while time.monotonic() < deadline:
        state = moodle("poll", **course)
        if state != status:
            print(state, flush=True)
            status = state
        if "grades" in state:
            break
        time.sleep(15)
    else:
        raise RuntimeError("Cron and worker did not deliver both grades")
    result = moodle("verify", **course, policies=options.policies)
    if options.policies:
        print("OK offline snapshots, two criteria then one criterion and one UART timing")
    ids = [str(UUID(item)) for item in result["attempts"]]
    runs = "virtual_runs v"
    if network:
        runs = """evaluations v
            JOIN runner_runs u ON u.id=v.run_id AND u.status='COMPLETED' AND u.receipt IS NOT NULL
            JOIN background_jobs j ON j.id=v.job_id AND j.status='SUCCEEDED'"""
    verify = f"""
from crat_server.database import database
from sqlalchemy import text
from uuid import UUID
with database().connect() as db:
    for attempt in ids:
        count = db.scalar(text('''
            SELECT count(*) FROM {runs} JOIN lms_results r ON r.attempt_id=v.attempt_id
            WHERE v.attempt_id=:id AND r.acknowledged_at IS NOT NULL
              AND jsonb_array_length(v.analysis->'metrics')=28 AND r.revision=1
        '''), {{"id": UUID(attempt)}})
        if count != 1:
            raise RuntimeError("Expected a single acknowledged evaluation and 28 metrics")
"""
    compose("exec", "-T", "api", "python", "-", source=f"ids = {ids!r}\n" + verify)
    if moodle("conflict", **course) != {"manual": 72}:
        raise RuntimeError("Manual grade not preserved")
    print("OK 100/85, gradebook 85, reports, replay, conflict protected at 72")
    if options.resolve:
        resolve_grade(login, course, ids[1])


if __name__ == "__main__":
    main()
