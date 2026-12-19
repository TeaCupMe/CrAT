"""Exercise Moodle replay on disposable, loopback-only projects with either virtual worker."""

import argparse
import base64
import json
import os
import subprocess
import time
from decimal import Decimal
from hashlib import sha256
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
from crat_server.home_exchange import DEMO_LAB, NETWORK_LAB, publish_demo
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
                      lab=str(NETWORK_LAB if network else DEMO_LAB),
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
        firmware: bytes | None = None,
    ) -> dict:
        conn = HTTPConnection("127.0.0.1", 9898, timeout=15)
        try:
            meta = self.headers.copy()
            if self.session:
                meta["Cookie"] = self.session.output(header="", sep=";").strip()
            payload = None if body is None else json.dumps(body).encode()
            if body is not None:
                meta["Content-Type"] = "application/json"
                meta["Idempotency-Key"] = key or str(uuid4())
                if firmware is not None:
                    boundary = uuid4().hex
                    meta["Content-Type"] = f"multipart/form-data; boundary={boundary}"
                    payload = (
                        (
                            f'--{boundary}\r\nContent-Disposition: form-data; name="metadata"; '
                            'filename="trial.json"\r\nContent-Type: application/json\r\n\r\n'
                            f"{json.dumps(body)}\r\n--{boundary}\r\n"
                            'Content-Disposition: form-data; name="firmware"; '
                            'filename="trial.bin"\r\n'
                            "Content-Type: application/octet-stream\r\n\r\n"
                        ).encode()
                        + firmware
                        + f"\r\n--{boundary}--\r\n".encode()
                    )
            conn.request(
                "GET" if body is None else method,
                "/api/v1/staff/" + path,
                payload,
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

    def operation(self, path: str, body: dict, *, firmware: bytes | None = None) -> str:
        key = str(uuid4())
        started = self.request(path, body, status=202, key=key, firmware=firmware)
        if self.request(path, body, status=202, key=key, firmware=firmware) != started:
            raise RuntimeError("Duplicate operation")
        operation = str(UUID(started["id"]))
        for _ in range(60):
            state = self.request(f"operations/{operation}")
            if state["status"] == "SUCCEEDED" and state["processed"] == started["total"]:
                return operation
            if state["status"] == "FAILED":
                raise RuntimeError(f"Operation failed at {path}")
            time.sleep(2)
        raise RuntimeError(f"Operation did not finish at {path}")

    def publish(self, lab: str, kind: str, source: str) -> str:
        draft = self.request(
            f"laboratories/{UUID(lab)}/content",
            {
                "schema_version": "1.0",
                "kind": kind,
                "name": f"Trial {kind} {uuid4().hex[:8]}",
                "visibility": "LABORATORY",
                "source_yaml": source,
            },
        )
        path = f"content/{draft['item_id']}"
        revision = {"schema_version": "1.0", "expected_revision": draft["revision"]}
        result = self.request(path + "/validate", revision)
        if any(item["severity"] == "error" for item in result["diagnostics"]):
            raise RuntimeError(f"Invalid {kind} draft")
        version = self.request(path + "/versions", {**revision, "comment": "Trial"})
        return str(UUID(version["reference"]["id"]))


def retention_roundtrip(staff: Staff, path: str, *, trial: bool) -> None:
    """Hold and release the source files without changing a grade, report or TEST score."""
    report = path + ("/score" if trial else "/report")
    original = staff.request(report)
    endpoint = path + "/retention"
    initial = staff.request(endpoint)
    items = initial["artifacts"]
    if (
        initial["enabled"]
        or initial["protected"]
        or not initial["can_protect"]
        or {item["kind"] for item in items} != {"firmware", "measurements"}
        or any(item["deleted_at"] for item in items)
    ):
        raise RuntimeError("Expected unprotected, available files with automatic cleanup off")
    for item in items:
        if trial:
            if not item["expires_at"] or item["reason_code"]:
                raise RuntimeError("No TEST deadline")
        elif item["expires_at"] or item["reason_code"] != "no_course_end":
            raise RuntimeError("Unexpected deadline for an open course")
    view = initial
    for protect in (True, False):
        request = {
            "schema_version": "1.0",
            "expected_revision": view["revision"],
            "protected": protect,
            "reason": "Integration check of evidence protection",
        }
        key = str(uuid4())
        changed = staff.request(endpoint, request, method="PUT", key=key)
        if (
            changed["revision"] != view["revision"] + 1
            or changed["protected"] != protect
            or staff.request(endpoint, request, method="PUT", key=key) != changed
            or staff.request(endpoint) != changed
        ):
            raise RuntimeError("Protection replay or readback mismatch")
        if protect and any(i["reason_code"] != "protected" for i in changed["artifacts"]):
            raise RuntimeError("Some files were not protected")
        staff.request(endpoint, request, status=409, method="PUT")
        view = changed
    if view["artifacts"] != items or staff.request(report) != original:
        raise RuntimeError("Protection changed the deadline, score or report")
    print("OK retention, replay and stale revision:", "TEST" if trial else "STUDENT", flush=True)


def staff_trial(login: dict, lab: str, images: list[str]) -> None:
    staff = Staff(login)
    root = f"laboratories/{UUID(lab)}"
    examples = HERE.parents[1] / "examples"
    image = next(bytes.fromhex(s) for s in images if bytes.fromhex(s).endswith(b" reference"))
    for _ in range(30):
        benches = staff.request(root + "/benches")["items"]
        ready = [b for b in benches if b["state"] == "READY"]
        if ready:
            break
        time.sleep(2)
    else:
        raise RuntimeError("No ready virtual bench for TEST")
    scenario = (examples / "scenarios/uart_gpio_control_f411.yaml").read_text("utf8")
    rubric = (examples / "rubrics/uart_gpio_models.yaml").read_text("utf8")
    metadata = {
        "schema_version": "1.0",
        "bench_id": ready[0]["id"],
        "scenario_version_id": staff.publish(lab, "scenario", scenario),
        "rubric_version_id": staff.publish(lab, "rubric", rubric),
        "firmware": {
            "object_id": str(uuid4()),
            "size_bytes": len(image),
            "sha256": sha256(image).hexdigest(),
        },
    }
    key = staff.operation(root + "/test-runs", metadata, firmware=image)
    run = staff.request(f"test-runs/{key}")
    score = staff.request(f"test-runs/{key}/score")
    if (
        run["origin"]["type"] != "TEST"
        or run["status"] != "COMPLETED"
        or score["test_id"] != key
        or score["status"] != "COMPLETED"
        or score["rubric"]["id"] != metadata["rubric_version_id"]
        or score["grade"]["value"] != "100.00"
        or len(score["criteria"]) != 4
        or any(c["visible"] for c in score["criteria"])
    ):
        raise RuntimeError("Invalid TEST score or visibility")
    print("OK BlackPill TEST, same request replayed, K3 and private score 100/100", flush=True)
    retention_roundtrip(staff, f"test-runs/{key}", trial=True)


def publish_check(staff: Staff, lab: str) -> str:
    """Rebuild the F411 check using real K5 publications after the Moodle teacher link."""
    examples = HERE.parents[1] / "examples"
    scenario = (examples / "scenarios/uart_gpio_control_f411.yaml").read_text("utf8")
    rubric = (examples / "rubrics/uart_gpio_points.yaml").read_text("utf8")
    requirements = compose(
        "exec",
        "-T",
        "api",
        "python",
        "-c",
        "import sys; from crat_scenario import parse_scenario; "
        "print(parse_scenario(sys.stdin.read()).requirements.model_dump_json())",
        source=scenario,
    )
    document = {"schema_version": "1.0"}
    check = {
        **document,
        "kind": "check",
        "scenario_version_id": staff.publish(lab, "scenario", scenario),
        "rubric_version_id": staff.publish(lab, "rubric", rubric),
        "requirements_version_id": staff.publish(lab, "hardware_requirements", requirements),
        "analysis": [
            {"function": name, "version": "1.0.0"} for name in ("gpio_window", "uart_line")
        ],
    }
    version = staff.publish(lab, "check", json.dumps(check))
    if staff.request(f"versions/{version}/moodle", document)["reference"]["id"] != version:
        raise RuntimeError("Published the wrong check")
    return version


def rebind(login: dict, lab: str, course: dict, images: list[str], original: str) -> None:
    staff = Staff(login)
    version = publish_check(staff, lab)
    if original == version:
        raise RuntimeError("Expected a second check")
    # Defer final submissions while allowing the teacher to change the binding via K4.
    compose("stop", "cron")
    try:
        if moodle("submit", **course, images=images[1:]) != {"queued": 1}:
            raise RuntimeError("First submission did not stay queued")
        second = moodle("rebind", **course, version=version)["second"]
        if second == course["binding"]:
            raise RuntimeError("No new binding")
        staff.policy(second, extended=True)
        time.sleep(1.1)
        if moodle("submit", **course, images=images[:1], offset=1) != {"queued": 2}:
            raise RuntimeError("Second submission did not stay queued")
        staff.policy(second, extended=False)
        time.sleep(1.1)
    finally:
        compose("start", "cron")
    print("Two queued submissions, different checks, maximum 100 then 5", flush=True)
    deadline = time.monotonic() + 540
    while time.monotonic() < deadline:
        state = moodle("scales", **course, original=original, version=version, second=second)
        if "attempt" in state:
            break
        time.sleep(15)
    else:
        raise RuntimeError("Moodle did not receive both results")
    moodle("refresh", **course)
    path = f"attempts/{UUID(state['attempt'])}"
    conflict = staff.request(path + "/grade-conflict")
    target = conflict["automatic_proposal"]
    if (
        conflict["reason"] != "scale_changed"
        or Decimal(conflict["disputed_grade"]["value"]) != 85
        or Decimal(conflict["disputed_grade"]["scale"]["maximum"]) != 100
        or not target
        or Decimal(target["value"]) != Decimal("4.25")
        or Decimal(target["scale"]["maximum"]) != 5
    ):
        raise RuntimeError("Unexpected scale conversion")
    decision = {
        "schema_version": "1.0",
        "conflict_id": conflict["conflict_id"],
        "expected_revision": conflict["current_grade"]["revision"],
        "action": "rescale_auto",
        "grade": target,
        "reason": "Confirm the new maximum",
    }
    staff.request(path + "/grade-resolutions", decision, status=403)
    if moodle("approve_scale", **course) != {"approved": state["attempt"]}:
        raise RuntimeError("Wrong authorization")
    key = str(uuid4())
    for _ in range(2):
        revised = staff.request(path + "/grade-resolutions", decision, key=key)
        if revised["revision"] != 2 or Decimal(revised["value"]) != Decimal("4.25"):
            raise RuntimeError("Unexpected revision")
    if moodle("rescaled", **course) != {"ack": 2}:
        raise RuntimeError("Missing confirmation after rescaling")
    print("OK K5 authoring and K4 rebind, 85/100 -> 4.25/5 with consent, latest 5/5")
    print("OK reports after rescaling, two policies, unreleased and cross-student access denied")


def recalculate(login: dict, lab: str, course: dict, attempts: list[str]) -> None:
    if moodle("refresh", **course) != {"authorized": True}:
        raise RuntimeError("Teacher could not refresh course access")
    staff = Staff(login)
    document = {"schema_version": "1.0"}
    # Use the same authoring and publication endpoints as the staff editor.
    rubric = {
        **document,
        "kind": "rubric",
        "metadata": {"id": "trial", "name": "Recalculation trial"},
        "criteria": [
            {
                "id": "fast",
                "name": "UART",
                "model": "binary",
                "points": 3,
                "condition": {
                    "left": "${metrics.boot_reply.elapsed_ns}",
                    "operator": "le",
                    "right": 100000000,
                },
            },
            {
                "id": "low",
                "name": "GPIO",
                "model": "binary",
                "points": 1,
                "condition": "${metrics.first_on_gpio.fell}",
            },
        ],
    }
    command = {
        **document,
        "attempt_ids": attempts,
        "rubric_version_id": staff.publish(lab, "rubric", json.dumps(rubric)),
    }
    operation = staff.operation("recalculations", command)
    preview = f"recalculations/{operation}"
    rows = staff.request(preview)["rows"]
    if (
        [item["attempt_id"] for item in rows] != attempts
        or Decimal(rows[0]["previous"]["value"]) != 100
        or Decimal(rows[0]["proposed"]["value"]) != 75
        or rows[1]["excluded"] != "manual_override"
        or rows[1]["evaluation_id"] is not None
    ):
        raise RuntimeError("Preview did not protect the manual decision")
    if moodle("resolved", **course) != {"ack": 2}:
        raise RuntimeError("Preview changed the gradebook")
    selected = {**document, "evaluation_ids": [rows[0]["evaluation_id"]]}
    staff.operation(preview + "/confirm", selected)
    staff.request(preview + "/confirm", selected, status=409)
    if moodle("recalculated", **course) != {"ack": 2}:
        raise RuntimeError("Moodle did not acknowledge the corrected earlier attempt")
    print("OK published rubric, K6 preview, first grade 100 -> 75, latest manual grade 72")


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
    parser.add_argument("--trial", action="store_true", help="Test staff launch and private score")
    parser.add_argument("--policies", action="store_true", help="Change report visibility offline")
    parser.add_argument("--recalculate", action="store_true", help="Check saved-run grade changes")
    parser.add_argument("--rebind", action="store_true", help="Change the check and grade scale")
    parser.add_argument(
        "--resolve", action="store_true", help="Confirm a manual grade through K4 and K5"
    )
    options = parser.parse_args()
    if options.trial and not options.network:
        parser.error("--trial requires --network")
    if options.rebind and (
        not options.network or options.policies or options.resolve or options.recalculate
    ):
        parser.error("Use --network --rebind alone")
    if options.recalculate and not (options.network and options.resolve):
        parser.error("--recalculate requires --network --resolve")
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
    lab = settings.pop("lab")
    images = settings.pop("images")
    course = moodle("configure", **settings)
    print("K4 teacher linked, catalog read, assignment configured", flush=True)
    if options.trial:
        staff_trial(login, lab, images)
    if options.rebind:
        rebind(login, lab, course, images, settings["version"])
        return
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
    if network:
        # Moodle cron can finish after the five-minute teacher permission window.
        if moodle("refresh", **course) != {"authorized": True}:
            raise RuntimeError("Teacher could not refresh course access before reviewing files")
        retention_roundtrip(Staff(login), f"attempts/{ids[0]}", trial=False)
    if moodle("conflict", **course) != {"manual": 72}:
        raise RuntimeError("Manual grade not preserved")
    print("OK 100/85, gradebook 85, reports, replay, conflict protected at 72")
    if options.resolve:
        resolve_grade(login, course, ids[1])
    if options.recalculate:
        recalculate(login, lab, course, ids)


if __name__ == "__main__":
    main()
