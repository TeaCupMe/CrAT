"""Integration checks in a new private schema of a dedicated test database."""

import hashlib
import json
import os
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from io import BytesIO
from pathlib import Path
from threading import Barrier
from uuid import UUID, uuid4

import pytest
from alembic import command
from alembic.runtime.migration import MigrationContext
from sqlalchemy import Connection, Engine, text
from sqlalchemy.exc import IntegrityError as ConstraintError
from sqlalchemy.schema import CreateSchema, DropSchema
from tests.integration.test_claim_client import certificate as certificate

from crat_contracts.api import Assignment, Operation, Reason, RunSnapshot
from crat_contracts.attempts import Attempt, Submission, VersionRef
from crat_contracts.bundle import journal_id
from crat_contracts.hardware import HardwareProfile
from crat_contracts.jobs import (
    GradeDelivery,
    JobRequest,
    JobSnapshot,
    PrimaryEvaluation,
    StaffOperation,
)
from crat_contracts.moodle import AssignmentBinding, LmsAttempt, MoodleSubmission
from crat_runner.bench import VirtualBench
from crat_runner.bundle import pack_report
from crat_runner.execution import execute
from crat_runner.simulation import Firmware, Simulation
from crat_scenario import ScenarioError, parse_scenario
from crat_scenario.check_hardware import read_document
from crat_server.analysis import analyze
from crat_server.analysis.bundle import analyze_bundle
from crat_server.artifacts import Artifacts, IntegrityError, LocalFiles, artifact_transaction
from crat_server.attempts import Attempts, load_attempt, record_binding
from crat_server.authorization import Principal
from crat_server.content import Content, RevisionConflict
from crat_server.database import database, migration_config, upgrade
from crat_server.grading import evaluate, evaluate_submission
from crat_server.idempotency import execute_once
from crat_server.jobs import JobConflict, Jobs, LeaseLost, primary_request
from crat_server.rest import ApiProblem

EXAMPLES = Path(__file__).resolve().parents[2] / "examples"
LAB = (EXAMPLES / "scenarios/uart_gpio_control.yaml").read_text(encoding="utf8")
BASE = (EXAMPLES / "scenarios/gpio_baseline.yaml").read_text(encoding="utf8")


@pytest.fixture
def engine() -> Iterator[Engine]:
    url = os.getenv("CRAT_TEST_DATABASE_URL")
    if not url:
        pytest.skip("Запустите tools/test_postgres.py или задайте CRAT_TEST_DATABASE_URL")
    admin = database(url)
    name = "crat_test_" + uuid4().hex
    with admin.begin() as connection:
        connection.execute(CreateSchema(name))
    # A connection option also sets the search path on new concurrent connections.
    test = database(admin.url.update_query_dict({"options": "-csearch_path=" + name}))
    try:
        with test.begin() as connection:
            upgrade(connection)
        yield test
    finally:
        test.dispose()
        with admin.begin() as connection:
            connection.execute(DropSchema(name, cascade=True))
        admin.dispose()


def test_migrate_twice_and_reverse(engine: Engine) -> None:
    with engine.begin() as connection:
        upgrade(connection)
        context = MigrationContext.configure(connection)
        assert context.get_current_heads() == ("0027_pa1_physical",)
        command.downgrade(migration_config(connection), "0026_measurement_retention")
        command.downgrade(migration_config(connection), "0025_bench_monitor")
        assert connection.scalar(text("SELECT to_regclass('retention_events')")) is None
        command.downgrade(migration_config(connection), "0024_bench_drain")
        assert "mode" not in connection.execute(text("SELECT * FROM runner_benches LIMIT 0")).keys()
        command.downgrade(migration_config(connection), "0023_queue_monitor")
        assert (
            "drain_run_id"
            not in connection.execute(text("SELECT * FROM bench_operations LIMIT 0")).keys()
        )
        command.downgrade(migration_config(connection), "0022_instrument_health")
        assert connection.scalar(text("SELECT to_regclass('queue_notifications')")) is None
        command.downgrade(migration_config(connection), "0021_test_runs")
        assert connection.scalar(text("SELECT to_regclass('extra_runs')")) is None
        command.downgrade(migration_config(connection), "0020_queue_allocation")
        assert connection.scalar(text("SELECT to_regclass('test_requests')")) is None
        command.downgrade(migration_config(connection), "0019_runner_protocol")
        assert connection.scalar(text("SELECT to_regclass('runner_waiters')")) is None
        command.downgrade(migration_config(connection), "0018_grade_decisions")
        assert (
            "protocol_version"
            not in connection.execute(text("SELECT * FROM runner_runs LIMIT 0")).keys()
        )
        command.downgrade(migration_config(connection), "0017_recalculations")
        assert connection.scalar(text("SELECT to_regclass('grade_decisions')")) is None
        command.downgrade(migration_config(connection), "0016_report_policy")
        assert connection.scalar(text("SELECT to_regclass('staff_recalculations')")) is None
        command.downgrade(migration_config(connection), "0015_bench_control")
        assert connection.scalar(text("SELECT to_regclass('submission_policies')")) is None
        command.downgrade(migration_config(connection), "0014_staff_content")
        assert connection.scalar(text("SELECT to_regclass('bench_operations')")) is None
        command.downgrade(migration_config(connection), "0013_grade_approvals")
        assert connection.scalar(text("SELECT to_regclass('staff_content')")) is None
        command.downgrade(migration_config(connection), "0012_evaluations")
        assert connection.scalar(text("SELECT to_regclass('moodle_grade_approvals')")) is None
        command.downgrade(migration_config(connection), "0011_runner_results")
        assert connection.scalar(text("SELECT to_regclass('evaluations')")) is None
        command.downgrade(migration_config(connection), "0010_runner")
        assert connection.scalar(text("SELECT to_regclass('runner_parts')")) is None
        command.downgrade(migration_config(connection), "0009_virtual_runs")
        assert connection.scalar(text("SELECT to_regclass('runner_runs')")) is None
        command.downgrade(migration_config(connection), "0008_moodle")
        assert connection.scalar(text("SELECT to_regclass('virtual_runs')")) is None
        command.downgrade(migration_config(connection), "0007_firmware_access")
        assert connection.scalar(text("SELECT to_regclass('lms_results')")) is None
        command.downgrade(migration_config(connection), "0006_lms_keys")
        assert connection.scalar(text("SELECT to_regclass('moodle_firmware_access')")) is None
        command.downgrade(migration_config(connection), "0005_attempts")
        assert context.get_current_revision() == "0005_attempts"
        assert connection.scalar(text("SELECT to_regclass('lms_keys')")) is None
        assert connection.scalar(text("SELECT count(*) FROM attempts")) == 0
        upgrade(connection)
        assert connection.scalar(text("SELECT count(*) FROM lms_keys")) == 0
        command.downgrade(migration_config(connection), "0004_access")
        assert context.get_current_revision() == "0004_access"
        assert connection.scalar(text("SELECT to_regclass('submission_inputs')")) is None
        # An existing laboratory must survive both applying and reverting S2.
        lab = uuid4()
        connection.execute(
            text("INSERT INTO laboratories(id, name) VALUES (:id, 'Lab S1')"), {"id": lab}
        )
        lookup = text("SELECT name FROM laboratories WHERE id=:id")
        upgrade(connection)
        assert context.get_current_heads() == ("0027_pa1_physical",)
        assert connection.scalar(text("SELECT count(*) FROM attempts")) == 0
        assert connection.scalar(lookup, {"id": lab}) == "Lab S1"
        command.downgrade(migration_config(connection), "0004_access")
        assert connection.scalar(lookup, {"id": lab}) == "Lab S1"
        command.downgrade(migration_config(connection), "0003_jobs")
        assert connection.scalar(text("SELECT to_regclass('staff_users')")) is None
        upgrade(connection)
        assert connection.scalar(text("SELECT count(*) FROM laboratories")) == 1
        command.downgrade(migration_config(connection), "base")
        assert connection.scalar(text("SELECT to_regclass('background_jobs')")) is None
        assert connection.scalar(text("SELECT to_regclass('content_items')")) is None
        upgrade(connection)
        assert connection.scalar(text("SELECT count(*) FROM artifacts")) == 0


def test_staff_idempotency_is_atomic_under_concurrency(engine: Engine) -> None:
    actor = Principal("staff", uuid4())
    key, target = uuid4(), uuid4()
    body = Reason(schema_version="1.0", reason="retry")
    barrier = Barrier(2)

    def create() -> Operation:
        return Operation(schema_version="1.0", id=uuid4(), status="PENDING", processed=0, total=1)

    def submit() -> Operation:
        with engine.begin() as db:
            barrier.wait(timeout=10)

            def action() -> Operation:
                db.execute(text("INSERT INTO effects DEFAULT VALUES"))
                return create()

            return execute_once(db, actor, "extra", key, target, body, Operation, action)

    with engine.begin() as db:
        db.execute(text("CREATE TABLE effects (id serial PRIMARY KEY)"))
    with ThreadPoolExecutor(max_workers=2) as pool:
        a, b = pool.submit(submit), pool.submit(submit)
        assert a.result() == b.result()
    with engine.begin() as db:
        assert db.scalar(text("SELECT count(*) FROM effects")) == 1
        changed = Reason(schema_version="1.0", reason="other")
        for resource, payload in ((target, changed), (uuid4(), body)):
            with pytest.raises(ApiProblem) as error:
                execute_once(db, actor, "extra", key, resource, payload, Operation, create)
            assert error.value.status_code == 409
        for person, name in ((Principal("staff", uuid4()), "extra"), (actor, "manual")):
            assert (
                execute_once(db, person, name, key, target, body, Operation, create) != a.result()
            )

        def failing() -> Operation:
            db.execute(text("INSERT INTO effects DEFAULT VALUES"))
            raise RuntimeError("rollback")

        other = uuid4()
        with pytest.raises(RuntimeError, match="rollback"):
            execute_once(db, actor, "extra", other, target, body, Operation, failing)
        assert db.scalar(text("SELECT count(*) FROM effects")) == 1
        assert execute_once(db, actor, "extra", other, target, body, Operation, create).total == 1


def test_draft_validation_publication_restore(engine: Engine) -> None:
    invalid = (EXAMPLES / "invalid/missing-unit.yaml").read_text(encoding="utf8")
    with engine.begin() as conn:
        draft = Content(conn).create("scenario", invalid)
    item = draft.item_id
    original = "# Комментарий автора\r\n" + BASE.replace("\n", "\r\n")
    with engine.begin() as conn:
        content = Content(conn)
        assert content.draft(item) == draft
        with pytest.raises(ScenarioError, match="limits.timeout"):
            content.publish(item, expected_revision=1)
        assert content.history(item) == []
        assert content.save(item, original, expected_revision=1).revision == 2
        with pytest.raises(RevisionConflict):
            content.publish(item, expected_revision=1)
        first = content.publish(item, expected_revision=2, comment="Первая")
        assert first.version_number == 1 and first.draft_revision == 2
        assert first.document_jsonb["metadata"]["id"] == "gpio_baseline"
        assert first.sha256 == hashlib.sha256(original.encode()).hexdigest()
        assert first.source_yaml == original
        assert content.publish(item, expected_revision=2) == first
    with engine.begin() as conn:
        content = Content(conn)
        content.save(item, LAB, expected_revision=2)
        second = content.publish(item, expected_revision=3)
        assert second.id != first.id and second.version_number == 2
        assert content.history(item) == [first.reference(), second.reference()]
        restored = content.restore(first.id, expected_revision=3)
        assert restored.revision == 4 and restored.source_yaml == original
        assert content.version(first.id) == first
        assert content.version(second.id).source_yaml == LAB
        with pytest.raises(RevisionConflict):
            content.restore(second.id, expected_revision=3)


def test_database_blocks_version_changes(engine: Engine) -> None:
    with engine.begin() as conn:
        content = Content(conn)
        draft = content.create("scenario", BASE)
        version = content.publish(draft.item_id, expected_revision=1)
    for statement in (
        "UPDATE published_versions SET comment='changed'",
        "DELETE FROM published_versions",
        "TRUNCATE published_versions CASCADE",
    ):
        with pytest.raises(ConstraintError, match="immutable"), engine.begin() as conn:
            conn.execute(text(statement))
    with engine.begin() as conn:
        assert Content(conn).version(version.id) == version


def test_racing_editors_and_publishers(engine: Engine) -> None:
    with engine.begin() as conn:
        item = Content(conn).create("scenario", BASE).item_id
    gate = Barrier(2, timeout=15)

    def save(label: str) -> str:
        with engine.begin() as conn:
            gate.wait()
            try:
                Content(conn).save(item, BASE + "\n# " + label, expected_revision=1)
            except RevisionConflict:
                return "conflict"
            return "saved"

    def publish(label: str) -> str:
        with engine.begin() as conn:
            gate.wait()
            return str(Content(conn).publish(item, expected_revision=2, comment=label).id)

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(save, ("a", "b"))) == ["conflict", "saved"]
        assert len(set(pool.map(publish, ("a", "b")))) == 1
    with engine.begin() as conn:
        assert len(Content(conn).history(item)) == 1


def test_check_pins_published_inputs(engine: Engine) -> None:
    with engine.begin() as conn:
        content = Content(conn)
        scenario = content.create("scenario", LAB)
        rubric = content.create(
            "rubric", (EXAMPLES / "rubrics/uart_gpio_points.yaml").read_text("utf8")
        )
        requirements = content.create(
            "hardware_requirements",
            (EXAMPLES / "requirements/uart_gpio_control.yaml").read_text("utf8"),
        )
        profile = content.create(
            "hardware_profile", (EXAMPLES / "profiles/bluepill_basic.yaml").read_text("utf8")
        )
        content.publish(profile.item_id, expected_revision=1)
        s, r, h = (
            content.publish(d.item_id, expected_revision=1)
            for d in (scenario, rubric, requirements)
        )
        data = {
            "schema_version": "1.0",
            "kind": "check",
            "scenario_version_id": str(s.id),
            "rubric_version_id": str(r.id),
            "requirements_version_id": str(h.id),
            "analysis": [
                {"function": name, "version": "1.0.0"} for name in ("gpio_window", "uart_line")
            ],
        }
        check = content.create("check", json.dumps(data))
        initial = content.publish(check.item_id, expected_revision=1)
        snapshot = content.check_version(initial.id)
        assert (snapshot.scenario, snapshot.rubric, snapshot.hardware_requirements) == (
            s.reference(),
            r.reference(),
            h.reference(),
        )
        content.save(scenario.item_id, BASE, expected_revision=1)
        newer = content.publish(scenario.item_id, expected_revision=2)
        assert content.check_version(initial.id) == snapshot
        for revision, change in enumerate(
            [
                {"analysis": list[str]()},
                {"scenario_version_id": str(newer.id)},
                {"rubric_version_id": str(h.id)},
            ],
            start=1,
        ):
            edited = content.save(
                check.item_id, json.dumps(data | change), expected_revision=revision
            )
            with pytest.raises(ValueError):
                content.publish(check.item_id, expected_revision=edited.revision)
        assert content.history(check.item_id) == [initial.reference()]


def test_grading_uses_the_rubric_pinned_at_submission(engine: Engine) -> None:
    parsed = parse_scenario(LAB)
    profile = read_document(EXAMPLES / "profiles/bluepill_basic.yaml", HardwareProfile)
    bench = VirtualBench(profile, parsed.requirements, Simulation(firmware=Firmware.PARTIAL))
    image = b"submitted fixture"
    sha = hashlib.sha256(image).hexdigest()
    report = execute(parsed, bench, image, sha256=sha)
    analysis = analyze(parsed, report.to_dict())
    with engine.begin() as conn:
        content = Content(conn)
        source = (EXAMPLES / "rubrics/uart_gpio_points.yaml").read_text("utf8")
        drafts = (
            content.create("scenario", LAB),
            content.create("rubric", source),
            content.create("hardware_requirements", parsed.requirements.model_dump_json()),
        )
        scenario, rubric, requirements = (
            content.publish(d.item_id, expected_revision=1) for d in drafts
        )
        data = json.loads((EXAMPLES / "contracts/uart-run.json").read_bytes())
        check = content.create(
            "check",
            json.dumps(
                {
                    "schema_version": "1.0",
                    "kind": "check",
                    "scenario_version_id": str(scenario.id),
                    "rubric_version_id": str(rubric.id),
                    "requirements_version_id": str(requirements.id),
                    "analysis": data["check_version"]["analysis"],
                }
            ),
        )
        published = content.publish(check.item_id, expected_revision=1)
        submission = data["attempt"]["submission"]
        submission["check_version_id"] = str(published.id)
        submission["firmware"].update(sha256=sha, size_bytes=len(image))
        content.save(
            rubric.item_id,
            source.replace("id: invalid_input", "id: replacement"),
            expected_revision=1,
        )
        content.publish(rubric.item_id, expected_revision=2)
        result = evaluate_submission(content, Submission.model_validate(submission), analysis)
        assert result.grade and result.grade.value == "4.25"
        assert result.criteria[-1].id == "invalid_input"
        assert result.inputs.check and result.inputs.check.rubric == rubric.reference()
        submission["firmware"]["sha256"] = "0" * 64
        with pytest.raises(ValueError, match="образу"):
            evaluate_submission(content, Submission.model_validate(submission), analysis)


def _unexpected(_db: Connection, job: JobSnapshot) -> None:
    pytest.fail(f"Unexpected effect for {job.id}")


def _expire(db: Connection) -> None:
    # Emulate downtime without sleeps or replacing the database clock.
    db.execute(
        text("UPDATE background_jobs SET expires_at=clock_timestamp() WHERE status='RUNNING'")
    )


def _ready(db: Connection) -> None:
    db.execute(
        text("UPDATE background_jobs SET available_at=clock_timestamp() WHERE status='RETRY_WAIT'")
    )


def test_recover_primary_evaluation_after_crashes(engine: Engine) -> None:
    runner = json.loads((EXAMPLES / "contracts/runner.json").read_bytes())
    assignment = Assignment.model_validate(runner["assignment"])
    student = json.loads((EXAMPLES / "contracts/uart-run.json").read_bytes())["attempt"]
    student["submission"]["firmware"] = runner["assignment"]["firmware"]
    attempt = Attempt.model_validate(student)
    lab = parse_scenario(LAB)
    profile = EXAMPLES / "profiles/bluepill_basic.yaml"
    bench = VirtualBench(
        read_document(profile, HardwareProfile),
        lab.requirements,
        Simulation(firmware=Firmware.PARTIAL),
    )
    report = execute(
        lab, bench, bytes.fromhex(runner["firmware_hex"]), sha256=assignment.firmware.sha256
    )
    bundle = pack_report(report, assignment)
    runner["snapshot"]["receipt"]["manifest_sha256"] = hashlib.sha256(bundle.manifest).hexdigest()
    request = primary_request(RunSnapshot.model_validate(runner["snapshot"]), attempt)

    # S5/S6 boundary doubles. No unique constraint on effects to mask duplicate callbacks.
    with engine.begin() as db:
        db.execute(text("CREATE TABLE accepted (run_id uuid PRIMARY KEY)"))
        db.execute(text("CREATE TABLE trial_evaluations (run_id uuid, score text)"))

    def accept(db: Connection) -> JobSnapshot:
        db.execute(text("INSERT INTO accepted VALUES (:id)"), {"id": assignment.run.id})
        return Jobs(db).enqueue(request)

    with pytest.raises(RuntimeError, match="before commit"), engine.begin() as db:
        accept(db)
        raise RuntimeError("before commit")
    with engine.begin() as db:
        assert db.scalar(text("SELECT count(*) FROM background_jobs")) == 0
        pending = accept(db)
    engine.dispose()
    with engine.begin() as db:
        queue = Jobs(db)
        assert queue.enqueue(request) == pending
        assert isinstance(request.payload, PrimaryEvaluation)
        changed_receipt = request.payload.receipt.model_copy(update={"manifest_sha256": "0" * 64})
        with pytest.raises(JobConflict):
            queue.enqueue(
                JobRequest(
                    schema_version="1.0",
                    payload=request.payload.model_copy(update={"receipt": changed_receipt}),
                )
            )
        changed = request.payload.model_copy(update={"engine_version": "2.0.0"})
        with pytest.raises(JobConflict):
            queue.enqueue(JobRequest(schema_version="1.0", payload=changed))
        lost = queue.claim(uuid4())
        assert lost and lost.token and lost.tries == 1
        old_token = lost.token
        renewed = queue.renew(lost.id, old_token, seconds=120)
        assert renewed.expires_at and lost.expires_at and renewed.expires_at > lost.expires_at
    with engine.begin() as db:
        _expire(db)
        queue = Jobs(db)
        with pytest.raises(LeaseLost):
            queue.renew(lost.id, old_token)
        recovered = queue.recover_one(_unexpected)
        assert (
            recovered
            and recovered.status == "RETRY_WAIT"
            and recovered.last_error == "lease_expired"
        )
        assert queue.claim(uuid4()) is None
        assert queue.recover_one(_unexpected) is None
        _ready(db)
    with engine.begin() as db:
        current = Jobs(db).claim(uuid4())
        assert current and current.token and current.token != old_token and current.tries == 2
        token = current.token

    # Read and compute outside the queue transaction, using the exact accepted K3 bytes.
    task = current.request.payload
    assert isinstance(task, PrimaryEvaluation)
    assert task.check_version_id == attempt.submission.check_version_id
    analysis = analyze_bundle(bundle, assignment, task.receipt, lab, profile.read_bytes())
    result = evaluate(
        analysis,
        (EXAMPLES / "rubrics/uart_gpio_points.yaml").read_text("utf8"),
        scale=attempt.submission.scale,
    )
    assert result.grade and result.grade.value == "4.25"
    score = result.grade.value
    delivery = JobRequest(
        schema_version="1.0",
        payload=GradeDelivery(kind="deliver_grade", attempt_id=task.attempt_id, revision=1),
    )

    def persist(db: Connection, job: JobSnapshot) -> None:
        assert job.request == request
        db.execute(
            text("INSERT INTO trial_evaluations VALUES (:id,:score)"),
            {"id": task.receipt.run_id, "score": score},
        )
        Jobs(db).enqueue(delivery)

    def interrupted(db: Connection, job: JobSnapshot) -> None:
        persist(db, job)
        raise RuntimeError("before acknowledgement")

    with engine.begin() as db:
        queue = Jobs(db)
        with pytest.raises(LeaseLost):
            queue.complete(lost.id, old_token, _unexpected)
        with pytest.raises(RuntimeError, match="before acknowledgement"):
            queue.complete(current.id, token, interrupted)

        def expires_during_write(conn: Connection, job: JobSnapshot) -> None:
            persist(conn, job)
            _expire(conn)

        with pytest.raises(LeaseLost):
            queue.complete(current.id, token, expires_during_write)
        assert db.scalar(text("SELECT count(*) FROM trial_evaluations")) == 0
        assert db.scalar(text("SELECT count(*) FROM background_jobs")) == 1
        _expire(db)
    with engine.begin() as db:
        assert Jobs(db).recover_one(_unexpected)
        _ready(db)
    with engine.begin() as db:
        final = Jobs(db).claim(uuid4())
        assert final and final.token and final.tries == 3
        final_token = final.token
    with engine.begin() as db:
        assert Jobs(db).complete(final.id, final_token, persist).status == "SUCCEEDED"
    engine.dispose()
    with engine.begin() as db:
        queue = Jobs(db)
        assert queue.enqueue(request).status == "SUCCEEDED"
        with pytest.raises(LeaseLost):
            queue.complete(final.id, final_token, _unexpected)
        follow_up = queue.claim(uuid4())
        assert follow_up and follow_up.request == delivery and follow_up.token
        queue.fail(follow_up.id, follow_up.token, "service_unavailable", _unexpected)
        assert queue.claim(uuid4()) is None
        assert db.execute(text("SELECT * FROM trial_evaluations")).all() == [
            (assignment.run.id, "4.25")
        ]
        assert db.scalar(text("SELECT count(*) FROM background_jobs")) == 2
        next_delivery = JobRequest(
            schema_version="1.0",
            payload=GradeDelivery(kind="deliver_grade", attempt_id=task.attempt_id, revision=2),
        )
        assert queue.enqueue(next_delivery).id != follow_up.id


def test_job_retry_budget_terminal_effect_and_manual_restart(engine: Engine) -> None:
    request = JobRequest.model_validate(
        json.loads((EXAMPLES / "contracts/jobs.json").read_bytes())["claimed"]["request"]
    )

    def record(db: Connection, job: JobSnapshot) -> None:
        db.execute(text("INSERT INTO transitions VALUES (:state)"), {"state": job.status})

    with engine.begin() as db:
        db.execute(text("CREATE TABLE transitions (state text)"))
        queue = Jobs(db)
        job = queue.enqueue(request, max_tries=3)
        for delay in (5, 10):
            processing = queue.claim(uuid4())
            assert processing and processing.token
            now = db.execute(text("SELECT clock_timestamp()")).scalar_one()
            waiting = queue.fail(job.id, processing.token, "worker_error", _unexpected)
            assert waiting.available_at >= now + timedelta(seconds=delay)
            assert waiting.status == "RETRY_WAIT" and queue.claim(uuid4()) is None
            _ready(db)
        assert queue.claim(uuid4())
        _expire(db)
        dead = queue.recover_one(record)
        assert dead and dead.status == "FAILED" and dead.tries == 3
        assert queue.enqueue(request) == dead
        assert queue.recover_one(record) is None and queue.claim(uuid4()) is None
        again = queue.restart(job.id, dead.generation, record)
        assert again.request == request and again.generation == 2 and again.tries == 0
        running = queue.claim(uuid4())
        assert running and running.token
        failed = queue.fail(job.id, running.token, "invalid_configuration", record)
        assert failed.status == "FAILED" and failed.tries == 1
        with pytest.raises(JobConflict):
            queue.restart(job.id, dead.generation, _unexpected)
        assert db.execute(text("SELECT state FROM transitions")).scalars().all() == [
            "FAILED",
            "PENDING",
            "FAILED",
        ]


def test_concurrent_producers_workers_and_schedulers(engine: Engine) -> None:
    request = JobRequest(
        schema_version="1.0", payload=StaffOperation(kind="preview", operation_id=uuid4())
    )
    barrier = Barrier(2)

    def producer() -> JobSnapshot:
        with engine.begin() as db:
            barrier.wait(timeout=10)
            return Jobs(db).enqueue(request)

    with ThreadPoolExecutor(max_workers=2) as pool:
        a, b = pool.submit(producer), pool.submit(producer)
        assert a.result() == b.result()
    with engine.begin() as first, engine.begin() as second:
        claimed = Jobs(first).claim(uuid4())
        assert claimed and claimed.token
        second.execute(text("SET LOCAL lock_timeout='1s'"))
        assert Jobs(second).claim(uuid4()) is None
        scheduled = Jobs(second).schedule("cleanup", every_seconds=86400)
        assert Jobs(second).enqueue(scheduled.request) == scheduled
        assert Jobs(second).claim(uuid4())
        assert Jobs(second).claim(uuid4()) is None
    with engine.begin() as first:
        _expire(first)
    with engine.begin() as first, engine.begin() as second:
        a1 = Jobs(first).recover_one(_unexpected)
        a2 = Jobs(second).recover_one(_unexpected)
        assert a1 and a2 and a1.id != a2.id
        assert Jobs(first).recover_one(_unexpected) is None


def test_artifacts_are_verified_on_read(engine: Engine, tmp_path: Path) -> None:
    data = b"\x00\xfffirmware"
    digest = hashlib.sha256(data).hexdigest()
    files = LocalFiles(tmp_path)
    with artifact_transaction(engine, files) as writer:
        with pytest.raises(IntegrityError):
            writer.put(BytesIO(data), max_bytes=64, expected_sha256="0" * 64)
        assert writer.find_by_sha256(digest) == []
        first = writer.put(BytesIO(data), max_bytes=64, expected_sha256=digest)
        second = writer.put(BytesIO(data), max_bytes=64)
    with engine.begin() as conn:
        repo = Artifacts(conn, files)
        assert first.object_id != second.object_id
        assert repo.find_by_sha256(digest) == sorted([first, second], key=lambda a: a.object_id)
        with repo.verified(first.object_id, expected_sha256=digest) as verified:
            assert verified.read() == data
        with pytest.raises(IntegrityError):
            repo.verified(first.object_id, expected_sha256="0" * 64)
        with pytest.raises(KeyError):
            repo.get(uuid4())
        (tmp_path / first.object_id.hex).write_bytes(b"X" * len(data))
        with pytest.raises(IntegrityError), repo.verified(first.object_id):
            pytest.fail("Corrupt data must never be exposed")
        conn.execute(
            text("UPDATE artifacts SET deleted_at=now() WHERE object_id=:id"),
            {"id": first.object_id},
        )
        assert repo.find_by_sha256(digest) == [second]
        with pytest.raises(KeyError):
            repo.get(first.object_id)


def test_file_rollback_keeps_prior_objects(engine: Engine, tmp_path: Path) -> None:
    files = LocalFiles(tmp_path)
    with artifact_transaction(engine, files) as writer:
        kept = writer.put(BytesIO(b"same"), max_bytes=4)
    with pytest.raises(ScenarioError), artifact_transaction(engine, files) as writer:
        writer.put(BytesIO(b"same"), max_bytes=4)
        content = Content(writer.db)
        invalid = content.create("scenario", "not a scenario")
        content.publish(invalid.item_id, expected_revision=1)
    assert list(tmp_path.iterdir()) == [tmp_path / kept.object_id.hex]
    with engine.begin() as conn:
        assert conn.scalar(text("SELECT count(*) FROM content_items")) == 0
        assert Artifacts(conn, files).find_by_sha256(kept.sha256) == [kept]


def test_home_teacher_link(engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from fastapi.testclient import TestClient

    from crat_contracts.staff import Login
    from crat_server import home_exchange, lms_keys, sessions, staff_access
    from crat_server.main import app

    instance = uuid4()
    monkeypatch.setenv("CRAT_MOODLE_INSTANCE", str(instance))
    monkeypatch.setenv("CRAT_ARTIFACT_ROOT", str(tmp_path))
    for module in (sessions, staff_access):
        monkeypatch.setattr(module, "staff_engine", lambda: engine)
    keyfile = tmp_path / "token"
    lab = home_exchange.DEMO_LAB
    account = Login(schema_version="1.0", username="staff", password="private")
    with engine.begin() as db:
        home_exchange.enroll(db, instance, keyfile)
        original = keyfile.read_text()
        home_exchange.enroll(db, instance, keyfile)
        assert keyfile.read_text() == original
        member = sessions.create_user(db, account, "Teacher")
    prefix = "/api/v1/staff"
    url = f"{prefix}/integrations/{instance}/teacher-codes"
    sites = f"{prefix}/laboratories/{lab}/integrations"
    with TestClient(app, base_url="https://testserver") as client:
        csrf = client.get(prefix + "/session").json()["csrf_token"]
        login = client.post(
            prefix + "/session",
            json=account.model_dump(),
            headers={"X-CSRF-Token": csrf, "Idempotency-Key": str(uuid4())},
        )
        headers = {"X-CSRF-Token": login.json()["csrf_token"], "Idempotency-Key": str(uuid4())}
        assert client.post(url, headers=headers).status_code == 403
        with engine.begin() as db:
            check = home_exchange.publish_demo(db, member, EXAMPLES)
            assert home_exchange.publish_demo(db, member, EXAMPLES) == check
            # Simulate the old name, then provision the PA1 check alongside it.
            db.execute(
                text("UPDATE lms_checks SET name=:name WHERE check_version_id=:check"),
                {"name": home_exchange.DEMO_TITLE, "check": check},
            )
            pa1 = home_exchange.publish_demo(db, member, EXAMPLES)
            assert pa1 != check
            assert home_exchange.publish_demo(db, member, EXAMPLES) == pa1
            assert (
                db.scalar(
                    text("SELECT name FROM lms_checks WHERE check_version_id=:check"),
                    {"check": check},
                )
                == home_exchange.DEMO_TITLE
            )
        assert client.get(sites).json()["items"][0]["linked"] is False
        assert client.post(url).status_code == 403
        issued = client.post(url, headers=headers)
        assert issued.status_code == 200 and issued.headers["cache-control"] == "no-store"
        retry = client.post(url, headers=headers)
        assert retry.status_code == 409 and issued.json()["code"] not in retry.text
        with engine.begin() as db:
            assert db.scalar(text("SELECT response FROM staff_command_results")) == {}
            lms_keys.revoke(db, instance)
            with pytest.raises(ValueError, match="revoked"):
                home_exchange.enroll(db, instance, keyfile)
            assert lms_keys.verify(db, "lms", original) is None
        assert client.get(sites).json()["items"] == []


@pytest.mark.parametrize("already_teacher", [False, True])
def test_network_lab_first_admin(engine: Engine, already_teacher: bool) -> None:
    from crat_contracts.staff import Login
    from crat_server import home_exchange, sessions

    with engine.begin() as db:

        def create(username: str, *, bootstrap: bool = False) -> UUID:
            login = Login(schema_version="1.0", username=username, password="private")
            return sessions.create_user(db, login, username, bootstrap=bootstrap)

        teacher = create("teacher")
        admin = create("operator", bootstrap=True)
        other = create("another", bootstrap=True)
        with pytest.raises(ValueError, match="Provision"):
            home_exchange.bootstrap_network_admin(db, admin)
        published = home_exchange.publish_demo(db, teacher, EXAMPLES, network=True)
        assert (
            db.scalar(
                text("SELECT check_version_id FROM lms_checks WHERE lab_id=:lab AND name=:name"),
                {"lab": home_exchange.NETWORK_LAB, "name": home_exchange.NETWORK_CHECK},
            )
            == published
        )
        if already_teacher:
            home_exchange.publish_demo(db, admin, EXAMPLES, network=True)
        for invalid in (teacher, uuid4()):
            with pytest.raises(ValueError, match="bootstrap"):
                home_exchange.bootstrap_network_admin(db, invalid)
        home_exchange.bootstrap_network_admin(db, admin)
        home_exchange.bootstrap_network_admin(db, admin)
        with pytest.raises(ValueError, match="already"):
            home_exchange.bootstrap_network_admin(db, other)
        lab = {"lab": home_exchange.NETWORK_LAB}
        members = db.execute(
            text("SELECT staff_id,roles,revision FROM lab_members WHERE lab_id=:lab"), lab
        )
        assert {user: (roles, revision) for user, roles, revision in members} == {
            teacher: (["teacher"], 1),
            admin: (["teacher", "admin"], 2) if already_teacher else (["admin"], 1),
        }
        audit = db.execute(
            text(
                "SELECT actor_id,object_id FROM staff_audit WHERE lab_id=:lab "
                "AND action='networkAdmin'"
            ),
            lab,
        )
        assert audit.all() == [(admin, admin)]


def test_staff_content(engine: Engine, monkeypatch: pytest.MonkeyPatch) -> None:
    from fastapi.testclient import TestClient

    from crat_contracts.api import Registration
    from crat_contracts.staff import Login
    from crat_server import runner_store, sessions, staff_access
    from crat_server.main import app

    for module in (sessions, staff_access):
        monkeypatch.setattr(module, "staff_engine", lambda: engine)
    owner = Login(schema_version="1.0", username="alice", password="private-1")
    guest = Login(schema_version="1.0", username="bob", password="private-2")
    root = "/api/v1/staff"
    lab = sessions.DEFAULT_LAB
    other = uuid4()
    bench = uuid4()
    with engine.begin() as db:
        author = sessions.create_user(db, owner, "Alice", bootstrap=True)
        colleague = sessions.create_user(db, guest, "Bob")
        db.execute(text("INSERT INTO laboratories(id,name) VALUES(:id,'B')"), {"id": other})
        db.execute(
            text("""
            INSERT INTO lab_members(lab_id,staff_id,roles) VALUES
                (:lab,:actor,ARRAY['engineer']),(:other,:actor,ARRAY['teacher'])
        """),
            {"lab": lab, "actor": colleague, "other": other},
        )
        content = Content(db)
        profile = content.create(
            "hardware_profile", (EXAMPLES / "profiles/bluepill_basic.yaml").read_text("utf8")
        )
        version = content.publish(profile.item_id, expected_revision=1)
        token = runner_store.issue_invitation(db, bench, lab, version.id)
        runner_store.register(
            db,
            Registration(
                schema_version="1.0",
                runner_version="0.1.0",
                supported_schemas=("1.0",),
                supported_protocols=("1.0",),
                token=token,
            ),
        )

    def enter(client: TestClient, credentials: Login) -> str:
        path = root + "/session"
        csrf = client.get(path).json()["csrf_token"]
        response = client.post(
            path,
            headers={"Idempotency-Key": str(uuid4()), "X-CSRF-Token": csrf},
            json=credentials.model_dump(),
        )
        return response.json()["csrf_token"]

    path = f"{root}/laboratories/{lab}/content"
    second = f"{root}/laboratories/{other}/content"
    initial = {"schema_version": "1.0", "expected_revision": 1}
    publish = initial | {"comment": "published"}
    with (
        TestClient(app, base_url="https://testserver") as a,
        TestClient(app, base_url="https://testserver") as b,
    ):
        assert a.get(path).status_code == 401
        csrf = enter(a, owner)
        bcsrf = enter(b, guest)

        def command(secret: str = csrf) -> dict[str, str]:
            return {"X-CSRF-Token": secret, "Idempotency-Key": str(uuid4())}

        assert a.get(second).status_code == 404
        assert a.get(path).json()["items"] == []
        assert a.get(root + f"/versions/{version.id}").status_code == 404
        create = {
            "schema_version": "1.0",
            "name": "UART GPIO",
            "kind": "scenario",
            "visibility": "PRIVATE",
            "source_yaml": LAB + "\ninvalid: [",
        }
        assert a.post(path, json=create).status_code == 403
        assert (
            b.post(path, headers=command(bcsrf), json=create | {"kind": "rubric"}).status_code
            == 403
        )
        assert (
            b.post(
                second, headers=command(bcsrf), json=create | {"kind": "hardware_profile"}
            ).status_code
            == 403
        )
        key = command()
        draft = a.post(path, headers=key, json=create).json()
        assert a.post(path, headers=key, json=create).json() == draft
        assert a.post(path, headers=key, json=create | {"name": "other"}).status_code == 409
        item = root + "/content/" + draft["item_id"]
        assert a.get(item + "/draft").json() == draft
        assert (
            b.get(item + "/draft").status_code == 404
            and b.get(item + "/versions").status_code == 404
        )
        assert b.get(path).json()["items"] == []
        errors = a.post(item + "/validate", headers=command(), json=initial).json()
        assert errors["diagnostics"][0]["line"] > 1 and errors["compatible_benches"] == []
        assert a.post(item + "/versions", headers=command(), json=publish).status_code == 422
        save = initial | {"source_yaml": LAB}
        key = command()
        updated = a.put(item + "/draft", headers=key, json=save).json()
        assert updated["revision"] == 2
        assert a.put(item + "/draft", headers=key, json=save).json() == updated
        assert (
            a.put(item + "/draft", headers=command(), json=save).json()["code"]
            == "revision_conflict"
        )
        assert a.post(item + "/versions", headers=command(), json=publish).status_code == 409
        valid = a.post(
            item + "/validate", headers=command(), json=initial | {"expected_revision": 2}
        ).json()
        assert valid["diagnostics"] == [] and valid["compatible_benches"] == [str(bench)]
        v1 = a.post(
            item + "/versions", headers=command(), json=publish | {"expected_revision": 2}
        ).json()
        assert v1["reference"]["sha256"] == hashlib.sha256(LAB.encode()).hexdigest()
        original = root + "/versions/" + v1["reference"]["id"]
        assert a.get(original).json() == v1 and b.get(original).status_code == 404
        assert (
            a.put(
                item + "/draft",
                headers=command(),
                json=save | {"expected_revision": 2, "source_yaml": LAB + "\n# v2"},
            ).status_code
            == 200
        )
        v2 = a.post(
            item + "/versions", headers=command(), json=publish | {"expected_revision": 3}
        ).json()
        history = a.get(item + "/versions?limit=1").json()
        assert history["items"] == [v2["reference"]]
        cursor = history["next_cursor"]
        assert a.get(item + "/versions?cursor=" + cursor).json()["items"] == [v1["reference"]]
        assert a.get(path + "?cursor=" + cursor).status_code == 400
        restored = a.post(
            original + "/restore", headers=command(), json=initial | {"expected_revision": 3}
        ).json()
        assert (
            restored["source_yaml"] == LAB
            and restored["revision"] == 4
            and restored["published"] == v2["reference"]
        )
        assert a.get(original).json() == v1

        shared = create | {"visibility": "LABORATORY", "source_yaml": LAB}
        card = a.post(path, headers=command(), json=shared).json()
        shared_path = root + "/content/" + card["item_id"]
        assert not b.get(shared_path + "/draft").json()["editable"]
        assert b.put(shared_path + "/draft", headers=command(bcsrf), json=save).status_code == 403
        assert not b.get(second).json()["items"]
        global_card = a.post(path, headers=command(), json=shared | {"visibility": "GLOBAL"}).json()
        assert b.get(second).json()["items"][0]["item_id"] == global_card["item_id"]
        page = a.get(path + "?limit=1").json()
        assert len(a.get(path + "?cursor=" + page["next_cursor"]).json()["items"]) == 2

        def material(kind: str, source: str, visibility: str = "PRIVATE") -> str:
            body = create | {"kind": kind, "source_yaml": source, "visibility": visibility}
            row = a.post(path, json=body, headers=command()).json()
            return root + "/content/" + row["item_id"]

        def published_id(item_url: str) -> str:
            response = a.post(item_url + "/versions", headers=command(), json=publish)
            assert response.status_code == 200
            return response.json()["reference"]["id"]

        rubric_file = (EXAMPLES / "rubrics/uart_gpio_points.yaml").read_text("utf8")
        rubric = published_id(material("rubric", rubric_file))
        requirements = published_id(
            material("hardware_requirements", parse_scenario(LAB).requirements.model_dump_json())
        )
        spec = {
            "schema_version": "1.0",
            "kind": "check",
            "scenario_version_id": v1["reference"]["id"],
            "rubric_version_id": rubric,
            "requirements_version_id": requirements,
            "analysis": [
                {"function": name, "version": "1.0.0"} for name in ("uart_line", "gpio_window")
            ],
        }
        check = material("check", json.dumps(spec))
        assert a.post(check + "/validate", headers=command(), json=initial).json()[
            "compatible_benches"
        ] == [str(bench)]
        assert published_id(check)
        wider = material("check", json.dumps(spec), "LABORATORY")
        assert a.post(wider + "/validate", headers=command(), json=initial).json()["diagnostics"]
        assert a.post(wider + "/versions", headers=command(), json=publish).status_code == 422
        with engine.begin() as db:
            assert (
                db.scalar(
                    text("""
                SELECT count(*) FROM staff_audit WHERE actor_id=:author AND action='restoreDraft'
                """),
                    {"author": author},
                )
                == 1
            )

        with engine.begin() as db:
            assert db.scalar(text("SELECT count(*) FROM staff_audit WHERE action='saveDraft'")) == 2
            db.execute(text("UPDATE lab_members SET roles='{}' WHERE lab_id=:lab"), {"lab": lab})
        assert b.get(shared_path + "/draft").status_code == 404
        assert a.put(item + "/draft", headers=key, json=save).status_code == 404
        assert a.get(original).status_code == 404


def test_staff_http_access(engine: Engine, monkeypatch: pytest.MonkeyPatch) -> None:
    from fastapi.testclient import TestClient

    from crat_contracts.staff import Login, StaffSession
    from crat_server import sessions, staff_access
    from crat_server.main import app

    monkeypatch.setattr(sessions, "staff_engine", lambda: engine)
    monkeypatch.setattr(staff_access, "staff_engine", lambda: engine)
    prefix = "/api/v1/staff"
    admin = Login(schema_version="1.0", username="admin", password="private-1")
    teacher = Login(schema_version="1.0", username="teacher", password="private-2")
    with engine.begin() as db:
        sessions.create_user(db, admin, "Admin", bootstrap=True)
        uid = sessions.create_user(db, teacher, "Teacher")
        assert db.scalar(text("SELECT bool_and(password_hash LIKE '$argon2id%') FROM staff_users"))

    def headers(session: StaffSession) -> dict[str, str]:
        return {"X-CSRF-Token": session.csrf_token, "Idempotency-Key": str(uuid4())}

    def enter(client: TestClient, credentials: Login) -> StaffSession:
        initial = client.get(prefix + "/session")
        assert initial.headers["Cache-Control"] == "no-store"
        cookie = initial.headers["set-cookie"].lower()
        assert all(x in cookie for x in ("secure", "httponly", "samesite=lax", "path=/"))
        anon = StaffSession.model_validate(initial.json())
        assert anon.user is None
        old = client.cookies["crat_session"]
        data = credentials.model_dump()
        assert client.post(prefix + "/session", json=data).status_code == 403
        response = client.post(prefix + "/session", json=data, headers=headers(anon))
        assert response.status_code == 200
        signed = StaffSession.model_validate(response.json())
        assert signed.user and signed.csrf_token != anon.csrf_token
        assert client.cookies["crat_session"] != old
        with TestClient(app, base_url="https://testserver") as other:
            other.cookies.set("crat_session", old)
            assert other.get(prefix + "/laboratories").status_code == 401
        return signed

    labs = prefix + "/laboratories"
    with (
        TestClient(app, base_url="https://testserver") as a,
        TestClient(app, base_url="https://testserver") as t,
    ):
        root = enter(a, admin)
        staff_session = enter(t, teacher)
        assert t.get(labs).json()["items"] == []
        template = {"schema_version": "1.0", "name": "B"}
        assert t.post(labs, json=template, headers=headers(staff_session)).status_code == 403
        created = a.post(labs, json=template, headers=headers(root)).json()
        assert "grade" not in created["permissions"]
        lab_b = labs + "/" + created["id"]
        lab_a = labs + "/" + str(sessions.DEFAULT_LAB)
        assert t.get(lab_b + "/members").status_code == 404
        assert (
            a.put(lab_b, json=template | {"expected_revision": 1}, headers=headers(root)).json()[
                "revision"
            ]
            == 2
        )
        target = "/members/" + str(uid)
        grant = {
            "schema_version": "1.0",
            "expected_revision": 0,
            "roles": ["teacher"],
            "reason": "test",
        }
        h = headers(root)
        assert a.put(lab_a + target, json=grant, headers=h).status_code == 200
        assert a.put(lab_a + target, json=grant, headers=h).json()["revision"] == 1
        assert a.put(lab_b + target, json=grant, headers=h).json()["code"] == "idempotency_conflict"
        assert (
            a.put(lab_a + target, json=grant, headers=headers(root)).json()["code"]
            == "revision_conflict"
        )
        assert (
            a.put(
                lab_b + target, json=grant | {"roles": ["engineer"]}, headers=headers(root)
            ).status_code
            == 200
        )
        listed = t.get(labs + "?limit=1").json()
        cursor = listed["next_cursor"]
        assert listed["items"][0]["roles"] == ["engineer"]
        assert "grade" not in listed["items"][0]["permissions"]
        assert "manage_benches" in listed["items"][0]["permissions"]
        next_url = labs + "?cursor=" + cursor
        assert a.get(next_url).status_code == 400
        # Cursor context belongs to the user, not the session that issued it.
        assert t.post(prefix + "/logout", headers=headers(staff_session)).status_code == 200
        t.cookies.clear()
        enter(t, teacher)
        assert t.get(next_url).status_code == 200
        other_lab = t.get(next_url).json()["items"][0]
        assert "grade" in other_lab["permissions"]
        assert "manage_benches" not in other_lab["permissions"]
        assert t.get(lab_a + "/members").status_code == 403
        assert len(a.get(lab_a + "/members").json()["items"]) == 2
        assert (
            a.put(
                lab_a + target,
                json=grant | {"roles": [], "expected_revision": 1},
                headers=headers(root),
            ).status_code
            == 200
        )
        assert len(t.get(labs).json()["items"]) == 1
        assert t.get(lab_a + "/members").status_code == 404
        with engine.begin() as db:
            sessions.revoke_sessions(db, uid)
            assert (
                db.scalar(text("SELECT count(*) FROM staff_audit WHERE action='setMemberRoles'"))
                == 3
            )
        assert t.get(labs).status_code == 401
        assert root.user is not None
        own = lab_b + "/members/" + str(root.user.id)
        demote = grant | {"expected_revision": 1}
        for roles in ([], ["teacher"]):
            denied = a.put(own, json=demote | {"roles": roles}, headers=headers(root))
            assert denied.status_code == 409 and denied.json()["code"] == "last_lab_admin"
        assert a.get(lab_b + "/members").status_code == 200
        promote = demote | {"roles": ["admin"]}
        assert a.put(lab_b + target, json=promote, headers=headers(root)).status_code == 200
        assert a.put(own, json=demote, headers=headers(root)).status_code == 200
        assert a.get(lab_b + "/members").status_code == 403
        signed_out = a.post(prefix + "/logout", headers=headers(root))
        assert signed_out.json()["user"] is None
        assert signed_out.json()["csrf_token"] != root.csrf_token
        assert a.get(labs).status_code == 401
        with engine.begin() as db:
            db.execute(text("UPDATE staff_sessions SET expires_at=now()"))
        assert (
            a.post(
                prefix + "/session",
                json=admin.model_dump(),
                headers=headers(StaffSession.model_validate(signed_out.json())),
            ).status_code
            == 401
        )
        new = StaffSession.model_validate(a.get(prefix + "/session").json())
        with engine.begin() as db:
            db.execute(text("UPDATE login_limits SET attempts=9"))
        bad = admin.model_dump() | {"password": "wrong-secret"}
        failed = a.post(prefix + "/session", json=bad, headers=headers(new))
        assert failed.status_code == 401 and "wrong-secret" not in failed.text
        blocked = a.post(prefix + "/session", json=bad, headers=headers(new))
        assert blocked.status_code == 429 and blocked.headers["Retry-After"] == "60"


def _deliveries(
    engine: Engine, instance: UUID, *, lab: UUID | None = None, first_scenario: str = LAB
) -> tuple[VersionRef, list[tuple[MoodleSubmission, bytes]]]:
    examples = json.loads((EXAMPLES / "contracts/moodle.json").read_bytes())
    deliveries: list[tuple[MoodleSubmission, bytes]] = []
    with engine.begin() as db:
        content = Content(db)
        drafts = (
            content.create("scenario", first_scenario),
            content.create(
                "rubric", (EXAMPLES / "rubrics/uart_gpio_points.yaml").read_text("utf8")
            ),
            content.create(
                "hardware_requirements",
                parse_scenario(first_scenario).requirements.model_dump_json(),
            ),
        )
        scenario, rubric, requirements = (
            content.publish(d.item_id, expected_revision=1) for d in drafts
        )
        data = {
            "schema_version": "1.0",
            "kind": "check",
            "scenario_version_id": str(scenario.id),
            "rubric_version_id": str(rubric.id),
            "requirements_version_id": str(requirements.id),
            "analysis": [
                {"function": name, "version": "1.0.0"} for name in ("gpio_window", "uart_line")
            ],
        }
        check = content.create("check", json.dumps(data))
        for n, wire in enumerate(examples["submissions"]):
            if n:
                content.save(rubric.item_id, rubric.source_yaml + "\n# v2", expected_revision=1)
                newer = content.publish(rubric.item_id, expected_revision=2)
                data["rubric_version_id"] = str(newer.id)
                if first_scenario != LAB:
                    for field, original, source in (
                        ("scenario_version_id", scenario, LAB),
                        (
                            "requirements_version_id",
                            requirements,
                            parse_scenario(LAB).requirements.model_dump_json(),
                        ),
                    ):
                        content.save(original.item_id, source, expected_revision=1)
                        data[field] = str(content.publish(original.item_id, expected_revision=2).id)
                content.save(check.item_id, json.dumps(data), expected_revision=1)
            version = content.publish(check.item_id, expected_revision=n + 1)
            binding = AssignmentBinding.model_validate(
                examples["bindings"][n] | {"check_version_id": version.id}
            )
            record_binding(db, instance, binding, lab_id=lab)
            request = MoodleSubmission.model_validate(
                wire["metadata"]
                | {"check_version_id": version.id, "scale": {"maximum": "5" if n else "100"}}
            )
            deliveries.append((request, bytes.fromhex(wire["firmware_hex"])))

    return rubric.reference(), deliveries


# Shared fixtures for PostgreSQL tests that exercise the live K2/K4/K5 routes.
sample_deliveries = _deliveries


def test_staff_moodle_publication(
    engine: Engine, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from fastapi.testclient import TestClient

    from crat_contracts.moodle import CheckCatalog
    from crat_contracts.staff import Login, PublishedContent
    from crat_server import lms_catalog, lms_http, lms_keys, sessions, staff_access
    from crat_server.main import app

    for module in (lms_http, sessions, staff_access):
        monkeypatch.setattr(module, "staff_engine", lambda: engine)
    instance, lab = uuid4(), sessions.DEFAULT_LAB
    monkeypatch.setenv("CRAT_MOODLE_INSTANCE", str(instance))
    monkeypatch.setenv("CRAT_ARTIFACT_ROOT", str(tmp_path))
    login = Login(schema_version="1.0", username="author", password="private")
    with engine.begin() as db:
        author = sessions.create_user(db, login, "Teacher", bootstrap=True)
        secret = lms_keys.issue(db, instance)
        code = lms_catalog.issue_code(db, instance, author)
    base = "/api/v1/staff"
    lms = "/api/v1/lms"
    materials = base + f"/laboratories/{lab}/content"
    initial = {"schema_version": "1.0", "expected_revision": 1}
    with (
        TestClient(app, base_url="https://testserver") as user,
        TestClient(app, base_url="https://testserver") as moodle,
    ):
        moodle.headers.update({"Authorization": "Bearer " + secret})
        csrf = user.get(base + "/session").json()["csrf_token"]

        def headers() -> dict[str, str]:
            return {"X-CSRF-Token": csrf, "Idempotency-Key": str(uuid4())}

        csrf = user.post(base + "/session", headers=headers(), json=login.model_dump()).json()[
            "csrf_token"
        ]

        def create(kind: str, source: str, visibility: str = "LABORATORY") -> str:
            body = {
                "schema_version": "1.0",
                "name": "GPIO 1",
                "kind": kind,
                "visibility": visibility,
                "source_yaml": source,
            }
            result = user.post(materials, json=body, headers=headers())
            return base + "/content/" + result.json()["item_id"]

        def publish(path: str, revision: int = 1) -> PublishedContent:
            response = user.post(
                path + "/versions",
                headers=headers(),
                json=initial | {"expected_revision": revision, "comment": "internal note"},
            )
            return PublishedContent.model_validate(response.json())

        def expose(version: PublishedContent) -> str:
            return base + f"/versions/{version.reference.id}/moodle"

        scenario = publish(create("scenario", LAB))
        rubric_text = (EXAMPLES / "rubrics/uart_gpio_points.yaml").read_text("utf8")
        rubric = publish(create("rubric", rubric_text))
        needs = publish(
            create("hardware_requirements", parse_scenario(LAB).requirements.model_dump_json())
        )
        analysis = [{"function": fn, "version": "1.0.0"} for fn in ("gpio_window", "uart_line")]
        spec = {
            "schema_version": "1.0",
            "kind": "check",
            "scenario_version_id": str(scenario.reference.id),
            "rubric_version_id": str(rubric.reference.id),
            "requirements_version_id": str(needs.reference.id),
            "analysis": analysis,
        }
        bad_rubric = publish(
            create("rubric", rubric_text.replace("boot_gpio.unchanged_low", "boot_gpio.invalid"))
        )
        for override in (
            {"analysis": [analysis[0] | {"version": "2.0.0"}, analysis[1]]},
            {"rubric_version_id": str(bad_rubric.reference.id)},
            {"requirements_version_id": str(scenario.reference.id)},
        ):
            invalid = create("check", json.dumps(spec | override))
            assert user.post(invalid + "/validate", headers=headers(), json=initial).json()[
                "diagnostics"
            ]
            assert (
                user.post(
                    invalid + "/versions", headers=headers(), json=initial | {"comment": ""}
                ).status_code
                == 422
            )

        personal = publish(create("check", json.dumps(spec), "PRIVATE"))
        check = create("check", json.dumps(spec))
        one = publish(check)
        first = expose(one)
        assert user.post(first, headers=headers()).status_code == 403
        link = moodle.post(
            lms + "/teacher-links", json={"schema_version": "1.0", "teacher_id": "11", "code": code}
        ).json()
        access = {
            "schema_version": "1.0",
            "teacher_id": "11",
            "course_id": "7",
            "assignment_id": "42",
            "link_id": link["id"],
        }

        def catalog() -> CheckCatalog:
            response = moodle.post(lms + "/check-catalog", json=access)
            assert "source_yaml" not in response.text and "internal note" not in response.text
            assert (
                str(rubric.reference.id) not in response.text
                and str(scenario.reference.id) not in response.text
            )
            return CheckCatalog.model_validate(response.json())

        # Administrator alone may publish a CrAT version but cannot expose it to Moodle.
        assert user.post(first, headers=headers()).status_code == 403
        with engine.begin() as db:
            db.execute(
                text("UPDATE lab_members SET roles=ARRAY['teacher'] WHERE staff_id=:id"),
                {"id": author},
            )
        assert not catalog().items
        assert user.post(expose(personal), headers=headers()).status_code == 403
        assert user.post(expose(scenario), headers=headers()).status_code == 403
        assert user.post(first).status_code == 403
        monkeypatch.setenv("CRAT_MOODLE_INSTANCE", str(uuid4()))
        assert user.post(first, headers=headers()).status_code == 403
        monkeypatch.setenv("CRAT_MOODLE_INSTANCE", str(instance))
        command = headers()
        for _ in range(2):
            assert PublishedContent.model_validate(user.post(first, headers=command).json()) == one
        (option,) = catalog().items
        assert (
            option.check_id == one.item_id
            and option.version == one.reference
            and option.name == "GPIO 1"
        )
        with engine.begin() as db:
            assert (
                db.scalar(
                    text("SELECT count(*) FROM staff_audit WHERE action='publishMoodleCheck'")
                )
                == 1
            )
            assert db.scalar(text("SELECT report_mode FROM lms_checks")) == "minimal"
        assert user.post(first, headers=headers()).status_code == 200

        bind = access | {
            "request_id": str(uuid4()),
            "previous_id": None,
            "check_version_id": str(one.reference.id),
        }
        binding = moodle.post(lms + "/bindings", json=bind).json()
        submission = json.loads((EXAMPLES / "contracts/moodle.json").read_bytes())["submissions"][0]
        metadata = submission["metadata"] | {
            "binding_id": binding["id"],
            "check_version_id": str(one.reference.id),
        }
        accepted = moodle.post(
            lms + "/attempts",
            files={
                "metadata": (None, json.dumps(metadata), "application/json"),
                "firmware": (
                    "student.bin",
                    bytes.fromhex(submission["firmware_hex"]),
                    "application/octet-stream",
                ),
            },
        )
        attempt = LmsAttempt.model_validate(accepted.json())
        assert attempt.status == "QUEUED"
        assert user.put(
            check + "/draft",
            json=initial | {"source_yaml": json.dumps(spec, indent=2)},
            headers=headers(),
        ).is_success
        two = publish(check, 2)
        assert catalog().items == (option,)
        assert user.post(expose(two), headers=command).status_code == 409
        assert user.post(expose(two), headers=headers()).is_success
        assert [(it.check_id, it.version.version) for it in catalog().items] == [
            (one.item_id, 2),
            (one.item_id, 1),
        ]
        with engine.begin() as db:
            assert db.scalar(text("SELECT binding_id FROM lms_current_bindings")) == UUID(
                binding["id"]
            )
        newer = bind | {
            "request_id": str(uuid4()),
            "previous_id": binding["id"],
            "check_version_id": str(two.reference.id),
        }
        assert moodle.post(lms + "/bindings", json=newer).is_success
        with engine.begin() as db:
            assert load_attempt(db, attempt.id).submission.check_version_id == one.reference.id
            db.execute(
                text("UPDATE lab_members SET roles=ARRAY['admin'] WHERE staff_id=:id"),
                {"id": author},
            )
        assert user.post(first, headers=command).status_code == 403
        assert not catalog().items
        assert moodle.post(lms + "/bindings", json=bind).status_code == 403
        with engine.begin() as db:
            db.execute(
                text("UPDATE lab_members SET roles=ARRAY['teacher'] WHERE staff_id=:id"),
                {"id": author},
            )
            lms_keys.revoke(db, instance)
        assert user.post(first, headers=command).status_code == 403


def test_report_policy(engine: Engine, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from fastapi.testclient import TestClient

    from crat_contracts.moodle import StudentReport
    from crat_contracts.staff import AssignmentReportPolicy, Login
    from crat_runner.demo import DEMO_LAB_ID, samples
    from crat_scenario.hardware import validate_profile
    from crat_server import lms_catalog, lms_http, lms_keys, sessions, staff_access
    from crat_server.demo_worker import process_one
    from crat_server.main import app

    for module in (lms_http, sessions, staff_access):
        monkeypatch.setattr(module, "staff_engine", lambda: engine)
    monkeypatch.setenv("CRAT_ARTIFACT_ROOT", str(tmp_path))
    lab, instance = DEMO_LAB_ID, uuid4()
    with engine.begin() as db:
        db.execute(text("INSERT INTO laboratories(id,name) VALUES (:id,'Demo')"), {"id": lab})
    _, deliveries = _deliveries(engine, uuid4(), lab=lab)
    (meta, _), (new, _) = deliveries
    login = Login(schema_version="1.0", username="teacher", password="private-2")
    with engine.begin() as db:
        teacher = sessions.create_user(db, login, "Teacher")
        db.execute(
            text("""
            INSERT INTO lab_members(lab_id,staff_id,roles)
            VALUES(:lab,:teacher,ARRAY['teacher'])
        """),
            {"lab": lab, "teacher": teacher},
        )
        secret = lms_keys.issue(db, instance)
        code = lms_catalog.issue_code(db, instance, teacher)
        for check in (meta, new):
            lms_catalog.publish_check(db, lab, check.check_version_id, "Lab")

    staff = "/api/v1/staff"
    listing = staff + f"/laboratories/{lab}/assignments"
    lms = "/api/v1/lms"
    with (
        TestClient(app, base_url="https://testserver") as user,
        TestClient(app, base_url="https://testserver") as moodle,
    ):
        moodle.headers.update({"Authorization": "Bearer " + secret})
        csrf = user.get(staff + "/session").json()["csrf_token"]

        def headers() -> dict[str, str]:
            return {"X-CSRF-Token": csrf, "Idempotency-Key": str(uuid4())}

        csrf = user.post(staff + "/session", json=login.model_dump(), headers=headers()).json()[
            "csrf_token"
        ]
        assert user.get(listing).json()["items"] == []
        link = moodle.post(
            lms + "/teacher-links", json={"schema_version": "1.0", "teacher_id": "11", "code": code}
        ).json()
        context = {
            "schema_version": "1.0",
            "teacher_id": "11",
            "course_id": meta.course_id,
            "assignment_id": meta.assignment_id,
            "link_id": link["id"],
        }
        bind = context | {
            "request_id": str(uuid4()),
            "check_version_id": str(meta.check_version_id),
            "previous_id": None,
        }
        binding = moodle.post(lms + "/bindings", json=bind).json()["id"]
        url = staff + "/assignments/" + binding + "/report-policy"
        (card,) = user.get(listing).json()["items"]
        assert card["id"] == binding and card["check"]["id"] == str(meta.check_version_id)
        initial = AssignmentReportPolicy.model_validate(user.get(url).json())
        assert initial.policy.mode == "minimal" and initial.effective_from is None
        assert "initialization" in {c.id for c in initial.criteria}
        assert next(t for t in initial.details if t.id == "boot_reply").criterion_ids == (
            "initialization",
        )
        minimal = initial.policy.model_dump(mode="json")
        publish = minimal | {
            "mode": "extended",
            "visible_criteria": ["initialization"],
            "visible_details": ["boot_reply"],
        }
        assert user.put(url, json=publish).status_code == 403
        for invalid in (
            {"visible_criteria": ["hidden"]},
            {"visible_criteria": ["switching"]},
            {"visible_criteria": ["initialization"] * 2},
            {"visible_details": ["boot_gpio"]},
            {"visible_details": ["boot_reply"] * 2},
            {"mode": "educational"},
        ):
            assert user.put(url, json=publish | invalid, headers=headers()).status_code == 422

        key = headers()
        saved = user.put(url, json=publish, headers=key)
        assert saved.json()["revision"] == 2
        assert user.put(url, json=publish, headers=key).json() == saved.json()
        assert user.put(url, json=publish, headers=headers()).status_code == 409
        active = AssignmentReportPolicy.model_validate(user.get(url).json())
        boundary = active.effective_from
        assert boundary is not None and boundary.microsecond == 0
        assert active.policy.expected_revision == 2
        profile = read_document(EXAMPLES / "profiles/bluepill_basic.yaml", HardwareProfile)
        image = samples(validate_profile(profile))[Firmware.REFERENCE]
        file = meta.firmware.model_copy(
            update={"size_bytes": len(image), "sha256": hashlib.sha256(image).hexdigest()}
        )

        def submit(request: MoodleSubmission) -> UUID:
            result = moodle.post(
                lms + "/attempts",
                files={
                    "metadata": (None, request.model_dump_json(), "application/json"),
                    "firmware": ("student.bin", image, "application/octet-stream"),
                },
            )
            return LmsAttempt.model_validate(result.json()).id

        on_time = meta.model_copy(
            update={"firmware": file, "binding_id": UUID(binding), "submitted_at": boundary}
        )
        delayed = on_time.model_copy(
            update={
                "external_attempt_id": str(uuid4()),
                "submitted_at": boundary - timedelta(microseconds=1),
            }
        )
        earlier, current = submit(delayed), submit(on_time)
        assert (
            user.put(url, json=minimal | {"expected_revision": 2}, headers=headers()).json()[
                "revision"
            ]
            == 3
        )
        assert submit(on_time) == current
        with engine.begin() as db:
            assert (
                db.scalar(text("SELECT count(*) FROM staff_audit WHERE action='setReportPolicy'"))
                == 2
            )
            db.execute(
                text("UPDATE moodle_firmware_access SET checked_at=now()-interval '5 minutes'")
            )
        assert user.get(listing).json()["items"] == []
        assert user.get(url).status_code == 404
        assert user.put(url, json=publish, headers=key).status_code == 404
        assert moodle.post(lms + "/check-catalog", json=context).is_success
        assert user.get(url).json()["policy"]["mode"] == "minimal"
        change = bind | {
            "request_id": str(uuid4()),
            "previous_id": binding,
            "check_version_id": str(new.check_version_id),
        }
        replacement = moodle.post(lms + "/bindings", json=change).json()["id"]
        assert user.get(url).status_code == 404
        assert user.get(listing).json()["items"][0]["revision"] == 1
        assert submit(delayed) == earlier

        for _ in range(2):
            done = process_one(engine, LocalFiles(tmp_path), profile, instance, lab)
            assert done and done["status"] == "COMPLETED"

        def report(attempt: UUID) -> StudentReport:
            address = {
                "course_id": meta.course_id,
                "assignment_id": meta.assignment_id,
                "student_id": meta.student_id,
            }
            res = moodle.get(lms + f"/attempts/{attempt}/report", params=address)
            return StudentReport.model_validate(res.json())

        assert report(earlier).mode == "minimal"
        extended = report(current)
        assert extended.mode == "extended"
        (criterion,) = extended.criteria
        (timing,) = extended.details
        assert criterion.name == "Инициализация" and criterion.actual is None
        assert timing.kind == "timing" and timing.name.endswith("boot_reply")
        assert timing.value.endswith(" нс")
        with engine.begin() as db:
            db.execute(text("UPDATE lab_members SET roles=ARRAY['admin']"))
        assert user.get(listing).status_code == 403
        assert user.get(url.replace(binding, replacement)).status_code == 403
        assert report(current) == extended


def test_moodle_catalog_and_binding_routes(engine: Engine, monkeypatch: pytest.MonkeyPatch) -> None:
    from fastapi.testclient import TestClient

    from crat_contracts.staff import Login
    from crat_server import lms_catalog, lms_http, lms_keys, sessions
    from crat_server.main import app

    monkeypatch.setattr(lms_http, "staff_engine", lambda: engine)
    instance = uuid4()
    _, deliveries = _deliveries(engine, uuid4())
    (old, _), (new, _) = deliveries
    lab = sessions.DEFAULT_LAB
    with engine.begin() as db:
        secret = lms_keys.issue(db, instance)
        foreign = lms_keys.issue(db, uuid4())
        login = Login(schema_version="1.0", username="teacher", password="private-2")
        teacher = sessions.create_user(db, login, "Teacher")
        db.execute(
            text("""
            INSERT INTO lab_members(lab_id,staff_id,roles)
            VALUES(:lab,:teacher,ARRAY['teacher'])
        """),
            {"lab": lab, "teacher": teacher},
        )
        code = lms_catalog.issue_code(db, instance, teacher)
        for meta in (old, new):
            lms_catalog.publish_check(
                db, lab, meta.check_version_id, "Lab", public_criteria=("initialization",)
            )
        assert (
            db.scalar(text("SELECT digest FROM lms_link_codes"))
            == hashlib.sha256(code.encode()).digest()
        )

    prefix = "/api/v1/lms"
    wire = {"schema_version": "1.0", "teacher_id": "12", "code": code}
    headers = {"Authorization": "Bearer " + secret}
    wrong = {"Authorization": "Bearer " + foreign}
    url = prefix + "/teacher-links"
    with TestClient(app, base_url="https://testserver") as client:
        assert client.post(url, json=wire).status_code == 401
        assert client.post(url, json=wire, headers=wrong).status_code == 401
        client.headers.update(headers)
        linked = client.post(url, json=wire)
        assert linked.status_code == 200 and code not in linked.text
        assert linked.headers["cache-control"] == "no-store"
        assert client.post(url, json=wire).json()["code"] == "invalid_link_code"
        with engine.begin() as db:
            expired = lms_catalog.issue_code(db, instance, teacher)
            db.execute(text("UPDATE lms_link_codes SET expires_at=now()"))
        assert client.post(url, json=wire | {"code": expired}).status_code == 401
        with engine.begin() as db:
            replacement = lms_catalog.issue_code(db, instance, teacher)
        assert client.post(url, json=wire | {"code": replacement}).json() == linked.json()

        context = {
            "schema_version": "1.0",
            "teacher_id": "12",
            "link_id": linked.json()["id"],
            "course_id": old.course_id,
            "assignment_id": old.assignment_id,
        }
        catalog = prefix + "/check-catalog"
        assert client.post(catalog, json=context, headers=wrong).status_code == 403
        assert client.post(catalog, json=context | {"teacher_id": "13"}).status_code == 403
        assert client.post(catalog, json=context | {"course_id": "\x00"}).status_code == 422
        assert {
            row["version"]["id"] for row in client.post(catalog, json=context).json()["items"]
        } == {str(old.check_version_id), str(new.check_version_id)}
        bindings = prefix + "/bindings"
        request = context | {
            "check_version_id": str(old.check_version_id),
            "request_id": str(uuid4()),
            "previous_id": None,
        }
        assert (
            client.post(bindings, json=request | {"check_version_id": str(uuid4())}).status_code
            == 403
        )
        bound = client.post(bindings, json=request)
        assert bound.status_code == 200
        change = request | {"check_version_id": str(new.check_version_id)}
        assert client.post(bindings, json=change).json()["code"] == "request_conflict"
        change["request_id"] = str(uuid4())
        assert client.post(bindings, json=change).json()["code"] == "binding_conflict"
        change["previous_id"] = bound.json()["id"]
        newer = client.post(bindings, json=change)
        assert newer.status_code == 200 and newer.json()["id"] != bound.json()["id"]
        assert client.post(bindings, json=request).json() == bound.json()
        assert client.post(bindings, json=change | {"request_id": str(uuid4())}).status_code == 409
        with engine.begin() as db:
            assert (
                str(db.scalar(text("SELECT binding_id FROM lms_current_bindings")))
                == newer.json()["id"]
            )
            db.execute(text("UPDATE lab_members SET roles=ARRAY['admin']"))
        assert client.post(catalog, json=context).json()["items"] == []
        assert client.post(bindings, json=change).status_code == 403


def test_moodle_public_results_and_delivery_routes(
    engine: Engine, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from fastapi.testclient import TestClient

    from crat_contracts.attempts import GradeRevision, GradeScale
    from crat_contracts.moodle import GradeAcknowledgement, StudentReport
    from crat_server import lms_http, lms_keys
    from crat_server.lms_results import save_result
    from crat_server.main import app

    monkeypatch.setattr(lms_http, "staff_engine", lambda: engine)
    monkeypatch.setenv("CRAT_ARTIFACT_ROOT", str(tmp_path))
    instance = uuid4()
    _, deliveries = _deliveries(engine, instance)
    original, image = deliveries[0]
    with engine.begin() as db:
        secret = lms_keys.issue(db, instance)
        wrong = {"Authorization": "Bearer " + lms_keys.issue(db, uuid4())}
    service = Attempts(engine, LocalFiles(tmp_path))
    attempt = service.submit(instance, original, image)
    address = {
        "course_id": original.course_id,
        "assignment_id": original.assignment_id,
        "student_id": original.student_id,
    }
    url = "/api/v1/lms/attempts/" + str(attempt.id)
    report_url = url + "/report"
    ack = url + "/acknowledgements"
    conflicts = url + "/conflicts"
    grade = GradeRevision(revision=1, value="85", scale=original.scale)
    report = StudentReport(schema_version="1.0", attempt_id=attempt.id, revision=1, mode="minimal")
    receipt = GradeAcknowledgement(
        schema_version="1.0", address=attempt.address, grade=grade
    ).model_dump(mode="json")
    with TestClient(
        app, base_url="https://testserver", headers={"Authorization": "Bearer " + secret}
    ) as client:
        assert client.get(report_url, params=address).status_code == 404
        assert client.post(ack, json=receipt).status_code == 409
        with engine.begin() as db:
            save_result(db, attempt.id, grade, report, "OK")
            save_result(db, attempt.id, grade, report, "OK")
            with pytest.raises(ApiProblem, match="409"):
                save_result(db, attempt.id, grade, report, "Changed")
        approved = service.submit(instance, original, image)
        assert (
            approved.status == "COMPLETED" and approved.grade == grade and approved.feedback == "OK"
        )
        assert client.get(url, params=address).json() == approved.model_dump(mode="json")
        assert client.get(report_url, params=address, headers=wrong).status_code == 404
        for field in address:
            assert client.get(report_url, params=address | {field: "other"}).status_code == 404
        assert (
            client.get(report_url, params=address | {"student_id": ["19", "20"]}).status_code == 400
        )
        public = client.get(report_url, params=address)
        assert (
            public.json() == report.model_dump(mode="json")
            and public.headers["cache-control"] == "no-store"
        )
        assert client.post(ack, json=receipt, headers=wrong).status_code == 404
        other = receipt | {"address": receipt["address"] | {"attempt_number": 42}}
        assert client.post(ack, json=other).status_code == 404
        altered = receipt | {"grade": receipt["grade"] | {"value": "87"}}
        assert client.post(ack, json=altered).status_code == 409
        conflict = receipt | {
            "reason": "scale_changed",
            "current_scale": {"maximum": "5"},
            "observed": None,
        }
        blocked = client.post(conflicts, json=conflict)
        assert blocked.status_code == 200 and blocked.json()["conflict_id"]
        assert client.post(conflicts, json=conflict).json() == blocked.json()
        assert client.post(ack, json=receipt).json()["code"] == "delivery_blocked"
        resolution = UUID(blocked.json()["conflict_id"])
        revised = GradeRevision(revision=2, value="4.25", scale=GradeScale(maximum="5"))
        updated = report.model_copy(update={"revision": 2})
        with engine.begin() as db:
            with pytest.raises(ApiProblem) as exc:
                save_result(db, attempt.id, revised, updated)
            assert exc.value.code == "delivery_blocked"
            with pytest.raises(ApiProblem) as exc:
                save_result(
                    db,
                    attempt.id,
                    grade.model_copy(update={"revision": 2}),
                    updated,
                    resolution_id=resolution,
                )
            assert exc.value.code == "scale_mismatch"
            save_result(db, attempt.id, revised, updated, resolution_id=resolution)
            save_result(db, attempt.id, grade, report, "OK")
        fresh = client.get(url, params=address).json()
        assert fresh["grade"] == revised.model_dump(mode="json") and fresh["resolution_id"] == str(
            resolution
        )
        assert client.get(report_url, params=address).json()["revision"] == 2
        assert client.post(conflicts, json=conflict).status_code == 409
        second = receipt | {"grade": fresh["grade"]}
        for msg in (second, second, receipt):
            confirmed = client.post(ack, json=msg)
            assert confirmed.json()["acknowledged_revision"] == 2
            assert confirmed.json()["conflict_id"] is None
        manual = second | {
            "reason": "manual_change",
            "current_scale": {"maximum": "5"},
            "observed": {"value": "4", "scale": {"maximum": "5"}},
        }
        late = client.post(conflicts, json=manual)
        assert late.status_code == 200 and late.json()["conflict_id"]
        assert late.json()["acknowledged_revision"] == 2
        assert client.post(conflicts, json=manual).json() == late.json()
        assert client.post(conflicts, json=conflict).status_code == 409
        with engine.begin() as db:
            assert db.scalar(text("SELECT count(*) FROM lms_results")) == 2


def test_dut_selection_after_rebinding(
    engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from struct import pack

    from fastapi.testclient import TestClient

    from crat_contracts.api import Claim, Heartbeat
    from crat_server import lms_http, lms_keys
    from crat_server.assignment_queue import select_attempt
    from crat_server.main import app
    from crat_server.sessions import DEFAULT_LAB

    instance = uuid4()
    f411 = (EXAMPLES / "scenarios/uart_gpio_control_f411.yaml").read_text("utf8")
    _, deliveries = _deliveries(engine, instance, lab=DEFAULT_LAB, first_scenario=f411)
    (old, _), (new, blue_image) = deliveries
    monkeypatch.setattr(lms_http, "staff_engine", lambda: engine)
    monkeypatch.setenv("CRAT_ARTIFACT_ROOT", str(tmp_path))
    with engine.begin() as db:
        token = lms_keys.issue(db, instance)

        def publish_profile(name: str) -> VersionRef:
            source = (EXAMPLES / "profiles" / (name + ".yaml")).read_text("utf8")
            content = Content(db)
            draft = content.create("hardware_profile", source)
            return content.publish(draft.item_id, expected_revision=1).reference()

        black = publish_profile("blackpill_basic")
        blue = publish_profile("bluepill_basic")

    # The old binding points to F411, the new one to F103. Deliver the newer attempt first.
    black_image = pack("<II", 0x20020000, 0x08000009) + bytes(65536 - 8)
    with TestClient(app, base_url="https://testserver") as client:

        def post(meta: MoodleSubmission, image: bytes, status: int = 200) -> LmsAttempt | None:
            file = meta.firmware.model_copy(
                update={"size_bytes": len(image), "sha256": hashlib.sha256(image).hexdigest()}
            )
            response = client.post(
                "/api/v1/lms/attempts",
                headers={"Authorization": "Bearer " + token},
                files={
                    "metadata": (
                        None,
                        meta.model_copy(update={"firmware": file}).model_dump_json(),
                        "application/json",
                    ),
                    "firmware": ("student.bin", image, "application/octet-stream"),
                },
            )
            assert response.status_code == status
            return LmsAttempt.model_validate(response.json()) if status == 200 else None

        rejected = post(new.model_copy(update={"external_attempt_id": "107"}), black_image)
        assert rejected and rejected.status == "REJECTED"
        blue_attempt = post(new, blue_image)
        assert blue_attempt and blue_attempt.status == "QUEUED"
        post(old, black_image + b"x", 413)
        post(old, b"", 422)
        post(old.model_copy(update={"check_version_id": new.check_version_id}), black_image, 409)
        black_attempt = post(old, black_image)
        assert black_attempt and black_attempt.status == "QUEUED"
        assert black_attempt.check_version_id == old.check_version_id
        assert post(old, black_image) == black_attempt

    runner = json.loads((EXAMPLES / "contracts/runner.json").read_bytes())
    claim = Claim.model_validate(runner["claim"])

    def ready(profile: VersionRef) -> Heartbeat:
        return Heartbeat.model_validate(runner["heartbeat"] | {"profile": profile})

    with engine.begin() as first, engine.begin() as second:
        assert select_attempt(first, uuid4(), black, ready(black), claim) is None
        with pytest.raises(ApiProblem) as error:
            select_attempt(first, DEFAULT_LAB, black, ready(blue), claim)
        assert error.value.code == "profile_mismatch"
        no_uart = claim.model_copy(update={"available_instruments": ("probe", "host_gpio")})
        assert select_attempt(first, DEFAULT_LAB, black, ready(black), no_uart) is None
        heartbeat = ready(black)
        no_pin = heartbeat.instruments[0].model_copy(update={"channels": ("BCM17",)})
        missing = heartbeat.model_copy(update={"instruments": (no_pin, *heartbeat.instruments[1:])})
        assert select_attempt(first, DEFAULT_LAB, black, missing, claim) is None
        # F103 skips the earlier F411 attempt. Another connection can select it concurrently.
        selected = select_attempt(first, DEFAULT_LAB, blue, ready(blue), claim)
        assert selected and selected.id == blue_attempt.id
        assert select_attempt(second, DEFAULT_LAB, blue, ready(blue), claim) is None
        delayed = select_attempt(second, DEFAULT_LAB, black, ready(black), claim)
        assert delayed and delayed.id == black_attempt.id
        assert delayed.submission.check_version_id == old.check_version_id
        assert select_attempt(first, DEFAULT_LAB, black, ready(black), claim) is None


def test_download_firmware(engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from fastapi.testclient import TestClient

    from crat_contracts.moodle import CourseAccess
    from crat_contracts.staff import Login
    from crat_server import lms_keys, sessions, staff_access
    from crat_server.attempts import record_firmware_access
    from crat_server.main import app

    monkeypatch.setattr(sessions, "staff_engine", lambda: engine)
    monkeypatch.setattr(staff_access, "staff_engine", lambda: engine)
    monkeypatch.setenv("CRAT_ARTIFACT_ROOT", str(tmp_path))
    instance, foreign = uuid4(), uuid4()
    lab = sessions.DEFAULT_LAB
    _, deliveries = _deliveries(engine, instance, lab=lab)
    _, old = _deliveries(engine, foreign)  # An old unscoped binding must stay closed.
    original, image = deliveries[0]
    service = Attempts(engine, LocalFiles(tmp_path))
    attempt = service.submit(instance, original, image)
    unscoped = service.submit(foreign, *old[0])
    access = CourseAccess(
        schema_version="1.0",
        link_id=uuid4(),
        teacher_id="42",
        course_id=original.course_id,
        assignment_id=original.assignment_id,
    )
    login = Login(schema_version="1.0", username="teacher", password="private-2")
    with engine.begin() as db:
        lms_keys.issue(db, instance)
        lms_keys.issue(db, foreign)
        teacher = sessions.create_user(db, login, "Teacher")
        other = sessions.create_user(db, login.model_copy(update={"username": "other"}), "Other")
        params = {"staff": teacher, "lab": lab}
        db.execute(
            text("""
            INSERT INTO lab_members(lab_id,staff_id,roles)
            VALUES (:lab,:staff,ARRAY['teacher'])
        """),
            params,
        )
        file = load_attempt(db, attempt.id).submission.firmware
        record_firmware_access(db, foreign, teacher, access, allowed=True)
        record_firmware_access(db, instance, other, access, allowed=True)
        for field in ("course_id", "assignment_id"):
            record_firmware_access(
                db, instance, teacher, access.model_copy(update={field: "other"}), allowed=True
            )

    prefix = "/api/v1/staff"
    path = prefix + f"/attempts/{attempt.id}/firmware"
    with TestClient(app) as insecure:
        assert insecure.get(path).status_code == 403
    with TestClient(app, base_url="https://testserver") as client:
        assert client.get(path).status_code == 401
        csrf = client.get(prefix + "/session").json()["csrf_token"]
        signed = client.post(
            prefix + "/session",
            json=login.model_dump(),
            headers={"X-CSRF-Token": csrf, "Idempotency-Key": str(uuid4())},
        )
        assert signed.status_code == 200
        assert client.get(path).status_code == 404
        assert client.get(prefix + f"/attempts/{unscoped.id}/firmware").status_code == 404
        with engine.begin() as db:
            record_firmware_access(db, instance, teacher, access, allowed=True)
        assert client.get(prefix + f"/attempts/{file.object_id}/firmware").status_code == 404
        for _ in range(2):
            response = client.get(path)
            assert response.status_code == 200 and response.content == image
            assert response.headers["Cache-Control"] == "no-store"
            assert response.headers["Content-Type"] == "application/octet-stream"
            assert int(response.headers["Content-Length"]) == len(image)
            assert response.headers["X-Content-SHA256"] == hashlib.sha256(image).hexdigest()
            assert response.headers["X-Request-ID"]

        with engine.begin() as db:
            rows = db.execute(
                text("""
                SELECT actor_id,lab_id,action,object_id,reason FROM staff_audit
            """)
            ).all()
            assert rows == [(teacher, lab, "downloadFirmware", attempt.id, str(file.object_id))] * 2
            db.execute(
                text("UPDATE moodle_firmware_access SET checked_at=now()-interval '5 minutes'")
            )
        assert client.get(path).status_code == 404
        with engine.begin() as db:
            record_firmware_access(db, instance, teacher, access, allowed=True)
            record_firmware_access(db, instance, teacher, access, allowed=False)
        assert client.get(path).status_code == 404
        with engine.begin() as db:
            record_firmware_access(db, instance, teacher, access, allowed=True)
        for roles, status in [(["engineer"], 403), (["admin"], 403), ([], 404)]:
            with engine.begin() as db:
                db.execute(
                    text("UPDATE lab_members SET roles=CAST(:roles AS text[])"), {"roles": roles}
                )
            assert client.get(path).status_code == status
        with engine.begin() as db:
            db.execute(text("UPDATE lab_members SET roles=ARRAY['teacher']"))
        blob = tmp_path / file.object_id.hex
        blob.write_bytes(bytes(len(image)))
        damaged = client.get(path)
        assert damaged.status_code == 503 and damaged.headers["Cache-Control"] == "no-store"
        blob.unlink()
        assert client.get(path).status_code == 503
        with engine.begin() as db:
            lms_keys.revoke(db, instance)
            assert db.scalar(text("SELECT count(*) FROM staff_audit")) == 2
        assert client.get(path).status_code == 404


def test_admission_snapshots_retry_conflicts_and_rejection(engine: Engine, tmp_path: Path) -> None:
    instance = uuid4()
    files = LocalFiles(tmp_path)
    service = Attempts(engine, files)
    initial_rubric, deliveries = _deliveries(engine, instance)
    # The first request arrives after the assignment has switched to a newer version.
    original, image = deliveries[0]
    with pytest.raises(ApiProblem) as error:
        service.submit(uuid4(), original, image)
    assert error.value.code == "binding_mismatch"
    with pytest.raises(ApiProblem) as error:
        service.submit(instance, original, bytes(len(image)))
    assert error.value.code == "checksum_mismatch"
    with pytest.raises(ApiProblem) as error:
        service.submit(instance, original, bytes(65537))
    assert error.value.code == "payload_too_large"
    assert not list(tmp_path.iterdir())

    gate = Barrier(2, timeout=15)

    def send() -> LmsAttempt:
        gate.wait()
        return service.submit(instance, original, image)

    with ThreadPoolExecutor(max_workers=2) as pool:
        a, b = pool.submit(send), pool.submit(send)
        first = a.result()
        assert b.result() == first
    second = service.submit(instance, *deliveries[1])
    assert first.id != second.id and first.status == second.status == "QUEUED"
    assert first.check_version_id != second.check_version_id
    context = dict(course_id="7", assignment_id="42", student_id="19")
    assert service.read(instance, first.id, **context) == first
    for actor, query in (
        (uuid4(), context),
        (instance, context | {"student_id": "77"}),
        (instance, context | {"course_id": "77"}),
        (instance, context | {"assignment_id": "77"}),
    ):
        with pytest.raises(ApiProblem) as error:
            service.read(actor, first.id, **query)
        assert error.value.status_code == 404

    other, other_image = deliveries[1]
    for changed, blob in (
        (original.model_copy(update={"scale": other.scale}), image),
        (original.model_copy(update={"firmware": other.firmware}), other_image),
    ):
        with pytest.raises(ApiProblem) as error:
            service.submit(instance, changed, blob)
        assert error.value.code == "submission_conflict"
    invalid = bytes(len(image))
    bad = original.model_copy(
        update={
            "external_attempt_id": "107",
            "attempt_number": 2,
            "firmware": original.firmware.model_copy(
                update={"object_id": uuid4(), "sha256": hashlib.sha256(invalid).hexdigest()}
            ),
        }
    )
    rejected = service.submit(instance, bad, invalid)
    assert rejected.status == "REJECTED" and rejected.feedback and not rejected.grade
    assert service.submit(instance, bad, invalid) == rejected
    assert len(list(tmp_path.iterdir())) == 3
    with engine.begin() as db:
        assert db.scalar(text("SELECT count(*) FROM submission_conflicts")) == 2
        assert db.scalar(text("SELECT count(*) FROM attempts WHERE status='QUEUED'")) == 2
        for result, (request, blob) in zip((first, second), deliveries, strict=True):
            attempt = load_attempt(db, result.id)
            saved = attempt.submission
            assert saved.scale == request.scale
            assert saved.submitted_at == request.submitted_at
            assert saved.check_version_id == request.check_version_id
            assert saved.firmware.object_id != request.firmware.object_id
            assert saved.firmware.sha256 == request.firmware.sha256
            with files.verified(saved.firmware) as source:
                assert source.read() == blob
        assert Content(db).check_version(first.check_version_id).rubric == initial_rubric
        db.execute(text("UPDATE attempts SET status='RUNNING' WHERE id=:id"), {"id": first.id})
    assert service.submit(instance, original, image).status == "RUNNING"
    with pytest.raises(ConstraintError, match="immutable"), engine.begin() as db:
        db.execute(text("UPDATE submission_inputs SET submitted_at=now()"))


def test_moodle_attempt_routes(
    engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fastapi import Request
    from fastapi.testclient import TestClient

    from crat_server import lms_http, lms_keys
    from crat_server.main import app

    instance, other = uuid4(), uuid4()
    _, deliveries = _deliveries(engine, instance)
    monkeypatch.setattr(lms_http, "staff_engine", lambda: engine)
    monkeypatch.setenv("CRAT_ARTIFACT_ROOT", str(tmp_path))
    with engine.begin() as db:
        token = lms_keys.issue(db, instance)
        foreign = lms_keys.issue(db, other)
        assert (
            db.scalar(text("SELECT digest FROM lms_keys WHERE instance_id=:id"), {"id": instance})
            == hashlib.sha256(token.encode()).digest()
        )

    path = "/api/v1/lms/attempts"
    bearer = {"Authorization": "Bearer " + token}
    wrong = {"Authorization": "Bearer " + foreign}
    original, image = deliveries[0]
    auth = {"Content-Type": "multipart/form-data; boundary=crat"} | bearer

    def form(meta: MoodleSubmission, firmware: bytes) -> bytes:
        return (
            b'--crat\r\nContent-Disposition: form-data; name="metadata"\r\n'
            b"Content-Type: application/json; charset=UTF-8\r\n\r\n"
            + meta.model_dump_json().encode()
            + b'\r\n--crat\r\nContent-Disposition: form-data; name="firmware"; '
            b'filename="../../outside.bin"\r\nContent-Type: application/octet-stream\r\n\r\n'
            + firmware
            + b"\r\n--crat--\r\n"
        )

    body = form(original, image)
    with TestClient(app) as insecure:
        assert insecure.post(path, headers=auth, content=body).status_code == 403
    with TestClient(app, base_url="https://testserver") as client:
        assert client.post(path, content=body).status_code == 401
        assert (
            client.post(path, headers=auth | wrong, content=body).json()["code"]
            == "binding_mismatch"
        )
        assert client.post(path, headers=bearer, content=b"{}").status_code == 415
        assert (
            client.post(path, headers=auth, content=form(original, b"x" * 65537)).status_code == 413
        )
        for invalid, status in (
            (body[:-10], 400),
            (body.replace(b"application/json", b"text/plain"), 415),
            (body.replace(b'name="firmware"', b'name="metadata"'), 400),
            (body.replace(b'name="metadata"', b'name="other"'), 400),
            (body.replace(b'"course_id"', b'"secret-field"'), 422),
            (form(original, bytes(len(image))), 422),
            (b"0" * 100000, 413),
        ):
            failure = client.post(path, headers=auth, content=invalid)
            assert failure.status_code == status
            assert token not in failure.text and "secret-field" not in failure.text
            assert failure.headers["cache-control"] == "no-store"
        assert not list(tmp_path.iterdir())

        reply = client.post(path, headers=auth, content=body)
        assert reply.status_code == 200
        assert reply.headers["cache-control"] == "no-store"
        assert reply.headers["x-request-id"]
        first = LmsAttempt.model_validate(reply.json())
        assert first.status == "QUEUED" and first.check_version_id == original.check_version_id
        assert client.post(path, headers=auth, content=body).json() == reply.json()
        changed = original.model_copy(update={"scale": deliveries[1][0].scale})
        conflict = client.post(path, headers=auth, content=form(changed, image))
        assert conflict.status_code == 409 and conflict.json()["code"] == "submission_conflict"
        second = client.post(path, headers=auth, content=form(*deliveries[1]))
        assert second.status_code == 200 and second.json()["id"] != str(first.id)
        assert len(list(tmp_path.iterdir())) == 2
        query = {
            "student_id": original.student_id,
            "course_id": original.course_id,
            "assignment_id": original.assignment_id,
        }
        target = path + "/" + str(first.id)
        assert client.get(target, headers=bearer, params=query).json() == reply.json()
        assert client.get(target, headers=wrong, params=query).status_code == 404
        assert client.get(target, headers=bearer).status_code == 422
        for key in query:
            assert (
                client.get(target, headers=bearer, params=query | {key: "other"}).status_code == 404
            )

        with engine.begin() as db:
            rotated = lms_keys.issue(db, instance)
            assert db.scalar(text("SELECT count(*) FROM submission_conflicts")) == 1
            db.execute(text("UPDATE attempts SET status='RUNNING' WHERE id=:id"), {"id": first.id})
        assert client.get(target, headers=bearer, params=query).status_code == 401
        refreshed = {"Authorization": "Bearer " + rotated}
        assert client.get(target, headers=refreshed, params=query).json()["status"] == "RUNNING"
        assert (
            client.post(path, headers=auth | refreshed, content=body).json()["status"] == "RUNNING"
        )

        parse = lms_http.read_submission

        async def revoke_during_upload(request: Request) -> tuple[MoodleSubmission, bytes]:
            fields = await parse(request)
            with engine.begin() as db:
                lms_keys.revoke(db, instance)
            return fields

        monkeypatch.setattr(lms_http, "read_submission", revoke_during_upload)
        assert client.post(path, headers=auth | refreshed, content=body).status_code == 401
        assert client.get(target, headers=refreshed, params=query).status_code == 401
        assert client.get(target, headers=wrong, params=query).status_code == 404


@pytest.mark.parametrize("engine_version", ["1.0.0", "1.1.0", "1.2.0"])
def test_network_runner_exchange(
    engine: Engine,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    certificate: tuple[Path, Path],
    engine_version: str,
) -> None:
    import socket
    import ssl
    from io import StringIO
    from threading import Thread
    from time import monotonic, sleep

    import httpx2
    import uvicorn

    from crat_contracts.moodle import GradeAcknowledgement, StudentReport
    from crat_contracts.staff import Login
    from crat_runner.cli import main
    from crat_runner.demo import samples
    from crat_scenario.hardware import get_platform
    from crat_server import (
        lms_catalog,
        lms_http,
        lms_keys,
        recalculations,
        runner_http,
        runner_store,
        sessions,
    )
    from crat_server.evaluation_worker import process_one, sweep
    from crat_server.main import app
    from crat_server.sessions import DEFAULT_LAB

    instance = uuid4()
    monkeypatch.setattr(runner_http, "staff_engine", lambda: engine)
    monkeypatch.setattr(lms_http, "staff_engine", lambda: engine)
    monkeypatch.setenv("CRAT_ARTIFACT_ROOT", str(tmp_path / "artifacts"))
    lab = (EXAMPLES / "scenarios/uart_gpio_control_f411.yaml").read_text("utf8")
    lab += "\nteardown: [{uart.flush: {interface: USART1}}]\n"
    _, deliveries = _deliveries(engine, instance, lab=DEFAULT_LAB, first_scenario=lab)
    original, _ = deliveries[0]
    image = samples(get_platform("stm32f411ceu6"))[Firmware.PARTIAL]
    firmware = original.firmware.model_copy(
        update={"size_bytes": len(image), "sha256": hashlib.sha256(image).hexdigest()}
    )
    metadata = original.model_copy(update={"firmware": firmware})
    with engine.begin() as db:
        secret = lms_keys.issue(db, instance)
        content = Content(db)
        source = (EXAMPLES / "profiles/blackpill_basic.yaml").read_text("utf8")
        draft = content.create("hardware_profile", source)
        profile = content.publish(draft.item_id, expected_revision=1)
        invite = runner_store.issue_invitation(db, uuid4(), DEFAULT_LAB, profile.id)
    cert, key = certificate
    server = uvicorn.Server(
        uvicorn.Config(
            app,
            ssl_certfile=str(cert),
            ssl_keyfile=str(key),
            log_config=None,
            access_log=False,
            proxy_headers=False,
            ws="none",
            lifespan="off",
        )
    )
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        origin = f"https://127.0.0.1:{listener.getsockname()[1]}"
        thread = Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        try:
            deadline = monotonic() + 10
            while not server.started:
                assert thread.is_alive() and monotonic() < deadline
                sleep(0.01)
            args = ["--state", str(tmp_path / "agent"), "--ca-file", str(cert)]
            monkeypatch.setattr("sys.stdin", StringIO(invite + "\n"))
            assert main(["register-virtual", "--origin", origin, *args]) == 0
            launch = ["serve-virtual", "--once", *args]
            assert main(launch) == 0
            with httpx2.Client(
                base_url=origin,
                verify=ssl.create_default_context(cafile=str(cert)),
                headers={"Authorization": "Bearer " + secret},
                trust_env=False,
            ) as client:
                path = "/api/v1/lms/attempts"
                submitted = client.post(
                    path,
                    files={
                        "metadata": (None, metadata.model_dump_json(), "application/json"),
                        "firmware": ("partial.bin", image, "application/octet-stream"),
                    },
                )
                attempt = LmsAttempt.model_validate(submitted.json())
                assert attempt.status == "QUEUED"
                # Simulate a result queued before the upgrade. Restore the current producer
                # before recovering the interrupted evaluation with the new worker.
                with monkeypatch.context() as producer:
                    if engine_version != "1.2.0":
                        producer.setattr("crat_server.jobs.ENGINE_VERSION", engine_version)
                    assert main(launch) == 0
                    assert main(launch) == 0
                with engine.begin() as db:
                    assert load_attempt(db, attempt.id).status == "EVALUATING"
                    assert (
                        db.scalar(text("SELECT count(*) FROM runner_runs WHERE status='COMPLETED'"))
                        == 1
                    )
                    assert db.scalar(text("SELECT count(*) FROM background_jobs")) == 1
                    assert db.scalar(text("SELECT protocol_version FROM runner_runs")) == "1.1"
                    # Lose a worker after assignment, then recover the same job
                    # without touching pending work for unrelated consumers.
                    lost = Jobs(db).claim(uuid4(), kind="evaluate")
                    assert lost and lost.token
                    _expire(db)
                    unrelated = Jobs(db).schedule("cleanup", every_seconds=60)
                assert sweep(engine) == 1
                with engine.begin() as db:
                    assert Jobs(db).get(lost.id).status == "RETRY_WAIT"
                    _ready(db)
                files = LocalFiles(tmp_path / "artifacts")
                job = process_one(engine, files)
                assert job and job.status == "SUCCEEDED" and job.id == lost.id and job.tries == 2
                assert process_one(engine, files) is None
                with engine.begin() as db:
                    assert (
                        db.scalar(
                            text("SELECT evaluation->'inputs'->>'engine_version' FROM evaluations")
                        )
                        == engine_version
                    )
                    assert Jobs(db).get(unrelated.id).status == "PENDING"
                    with pytest.raises(LeaseLost):
                        Jobs(db).complete(lost.id, lost.token, _unexpected)
                    assert db.scalar(text("SELECT count(*) FROM runner_runs")) == 1
                url = path + "/" + str(attempt.id)
                address = {
                    "course_id": metadata.course_id,
                    "assignment_id": metadata.assignment_id,
                    "student_id": metadata.student_id,
                }
                approved = LmsAttempt.model_validate(client.get(url, params=address).json())
                assert approved.status == "COMPLETED" and approved.grade
                assert approved.grade.value == "85.00" and approved.grade.revision == 1
                report = StudentReport.model_validate(
                    client.get(url + "/report", params=address).json()
                )
                assert report.mode == "minimal" and not report.criteria and not report.details
                receipt = GradeAcknowledgement(
                    schema_version="1.0", address=approved.address, grade=approved.grade
                ).model_dump(mode="json")
                for _ in range(2):
                    ack = client.post(url + "/acknowledgements", json=receipt)
                    assert ack.json()["acknowledged_revision"] == 1
                with engine.begin() as db:
                    assert db.scalar(text("SELECT count(*) FROM evaluations")) == 1
                    assert (
                        db.scalar(
                            text("SELECT jsonb_array_length(analysis->'metrics') FROM evaluations")
                        )
                        == 28
                    )
                    assert (
                        db.scalar(
                            text(
                                "SELECT count(*) FROM lms_results WHERE acknowledged_at IS NOT NULL"
                            )
                        )
                        == 1
                    )
                    teacher = sessions.create_user(
                        db,
                        Login(schema_version="1.0", username="u5", password="temporary"),
                        "Teacher",
                    )
                    db.execute(
                        text("""
                        INSERT INTO lab_members(lab_id,staff_id,roles)
                        VALUES(:lab,:teacher,ARRAY['teacher'])
                    """),
                        {"lab": DEFAULT_LAB, "teacher": teacher},
                    )
                    code = lms_catalog.issue_code(db, instance, teacher)
                    content = Content(db)
                    rubric = content.check_version(metadata.check_version_id).rubric
                    db.execute(
                        text("""
                        INSERT INTO staff_content(item_id,lab_id,author_id,name,visibility)
                        SELECT item_id,:lab,:actor,'Rubric','GLOBAL' FROM published_versions
                        WHERE id=:id
                    """),
                        {"lab": DEFAULT_LAB, "actor": teacher, "id": rubric.id},
                    )
                link = client.post(
                    "/api/v1/lms/teacher-links",
                    json={"schema_version": "1.0", "teacher_id": "42", "code": code},
                ).json()
                access = {
                    "schema_version": "1.0",
                    "teacher_id": "42",
                    "link_id": link["id"],
                    "assignment_id": metadata.assignment_id,
                    "course_id": metadata.course_id,
                }
                assert client.post("/api/v1/lms/check-catalog", json=access).is_success
                # A second HTTPS client must obtain its own staff session. The K4 key
                # does not substitute for current permissions on an assignment.
                measures = f"/api/v1/staff/attempts/{attempt.id}/measurements"
                monkeypatch.setattr("crat_server.staff_access.staff_engine", lambda: engine)
                monkeypatch.setattr(sessions, "staff_engine", lambda: engine)
                with httpx2.Client(
                    base_url=origin,
                    verify=ssl.create_default_context(cafile=str(cert)),
                    trust_env=False,
                ) as reader:
                    sign_in = "/api/v1/staff/session"
                    token = reader.get(sign_in).json()["csrf_token"]
                    assert reader.post(
                        sign_in,
                        json={"schema_version": "1.0", "username": "u5", "password": "temporary"},
                        headers={"X-CSRF-Token": token, "Idempotency-Key": str(uuid4())},
                    ).is_success
                    historical = reader.get(measures).json()
                    assert historical["available"], historical
                    old_fragment = historical["fragments"][0]["id"]
                    previous_page = measures + "/" + old_fragment
                    assert reader.get(previous_page).is_success
                    staff_cookies = reader.cookies
                actor = Principal("staff", teacher)
                with engine.begin() as db:
                    preview = recalculations.enqueue(
                        db, actor, DEFAULT_LAB, rubric.id, (attempt.id,)
                    )
                job = process_one(engine, files)
                assert job and job.status == "SUCCEEDED"
                with engine.begin() as db:
                    (row,) = recalculations.preview(db, actor, preview.id)[1].rows
                    assert row.evaluation_id and row.previous == row.proposed
                    recalculations.enqueue(
                        db,
                        actor,
                        DEFAULT_LAB,
                        rubric.id,
                        (attempt.id,),
                        preview_id=preview.id,
                        selected=(row.evaluation_id,),
                    )
                job = process_one(engine, files)
                assert job and job.status == "SUCCEEDED"
                updated = LmsAttempt.model_validate(client.get(url, params=address).json())
                assert updated.grade and updated.grade.revision == 2
                with httpx2.Client(
                    base_url=origin,
                    verify=ssl.create_default_context(cafile=str(cert)),
                    cookies=staff_cookies,
                    trust_env=False,
                ) as refreshed:
                    current = refreshed.get(measures).json()
                    assert current["available"] and current["run_id"] == historical["run_id"]
                    assert current["evaluation_id"] == str(row.evaluation_id)
                    assert refreshed.get(previous_page).status_code == 404
                    assert refreshed.get(measures + "/" + current["fragments"][0]["id"]).is_success
                with engine.begin() as db:
                    assert db.scalar(text("SELECT count(*) FROM runner_runs")) == 1
                    assert (
                        db.scalar(
                            text("""
                        SELECT count(*) FROM confirmed_recalculations c
                        JOIN recalculation_rows p USING(evaluation_id)
                        JOIN evaluations e ON e.run_id=p.run_id
                    """)
                        )
                        == 1
                    )
        finally:
            server.should_exit = True
            thread.join(timeout=10)
            assert not thread.is_alive()


def test_demo_worker_samples(tmp_path: Path) -> None:
    from crat_server.demo_worker import main

    profile = EXAMPLES / "profiles/blackpill_basic.yaml"
    args = ["samples", "--profile", str(profile), "--output", str(tmp_path)]
    main(args)
    main(args)
    names = {
        "reference.bin": "58b2c5c1c101c9905a364f688f96f9405a3174b22ee2d308110a32270fa4f2c2",
        "partial.bin": "d5b6782efff7692eb57b4b6de3a01b7cf9b44feed022f372218b3efcf96273de",
    }
    for name, digest in names.items():
        data = (tmp_path / name).read_bytes()
        assert b"SIMULATION ONLY" in data and hashlib.sha256(data).hexdigest() == digest
    existing = tmp_path / "reference.bin"
    existing.write_bytes(b"keep")
    with pytest.raises(SystemExit):
        main(args)
    assert existing.read_bytes() == b"keep"


def test_demo_worker(
    engine: Engine,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from unittest.mock import patch

    from crat_contracts.moodle import StudentReport
    from crat_scenario.hardware import validate_profile
    from crat_server.demo_worker import DEMO_LAB_ID, main, process_one, samples
    from crat_server.sessions import DEFAULT_LAB

    instance = uuid4()
    with engine.begin() as db:
        db.execute(
            text("INSERT INTO laboratories(id, name) VALUES (:id, 'demo')"),
            {"id": DEMO_LAB_ID},
        )
    f411 = (EXAMPLES / "scenarios/uart_gpio_control_f411.yaml").read_text("utf8")
    _, deliveries = _deliveries(engine, instance, lab=DEMO_LAB_ID, first_scenario=f411)
    (old, _), (new, _) = deliveries
    with engine.begin() as db:
        db.execute(
            text("""
                INSERT INTO lms_checks(check_version_id,lab_id,name,report_mode,public_criteria)
                VALUES (:id,:lab,'demo','educational',ARRAY['initialization'])
            """),
            {"id": old.check_version_id, "lab": DEMO_LAB_ID},
        )
    files = LocalFiles(tmp_path)
    black = read_document(EXAMPLES / "profiles/blackpill_basic.yaml", HardwareProfile)
    blue = read_document(EXAMPLES / "profiles/bluepill_basic.yaml", HardwareProfile)
    images = samples(validate_profile(black))
    attempts = Attempts(engine, files)

    def submit(request: MoodleSubmission, image: bytes) -> UUID:
        file = request.firmware.model_copy(
            update={"size_bytes": len(image), "sha256": hashlib.sha256(image).hexdigest()}
        )
        meta = request.model_copy(update={"firmware": file, "external_attempt_id": str(uuid4())})
        attempt = attempts.submit(instance, meta, image)
        assert attempt.status == "QUEUED"
        return attempt.id

    def run() -> dict[str, str] | None:
        return process_one(engine, files, black, instance, DEMO_LAB_ID)

    ordinary = AssignmentBinding(
        schema_version="1.0",
        id=uuid4(),
        check_version_id=old.check_version_id,
        course_id=old.course_id,
        assignment_id="ordinary",
    )
    with engine.begin() as db:
        record_binding(db, instance, ordinary, lab_id=DEFAULT_LAB)
    outside = submit(
        old.model_copy(update={"binding_id": ordinary.id, "assignment_id": ordinary.assignment_id}),
        images[Firmware.REFERENCE],
    )
    unknown = submit(old, images[Firmware.REFERENCE] + b"x")
    assert run() is None
    broken = submit(old, images[Firmware.REFERENCE])
    with engine.begin() as db:
        file = load_attempt(db, broken).submission.firmware
        (tmp_path / file.object_id.hex).write_bytes(bytes(file.size_bytes))
    reference = submit(old, images[Firmware.REFERENCE])
    partial = submit(old, images[Firmware.PARTIAL])
    rebound = submit(new, samples(validate_profile(blue))[Firmware.PARTIAL])
    with pytest.raises(ValueError):
        process_one(engine, files, black, instance, uuid4())
    assert process_one(engine, files, black, uuid4(), DEMO_LAB_ID) is None
    incomplete = black.model_copy(deep=True)
    del incomplete.connections["PA1"]
    assert process_one(engine, files, incomplete, instance, DEMO_LAB_ID) is None
    assert run() == {"id": str(broken), "status": "TECHNICAL_ERROR"}

    with patch("crat_server.demo_worker.save_result", side_effect=RuntimeError("crash")):
        with pytest.raises(RuntimeError, match="crash"):
            run()
    engine.dispose()
    with engine.begin() as db:
        assert db.scalar(text("SELECT count(*) FROM virtual_runs")) == 0
        assert db.scalar(text("SELECT count(*) FROM lms_results")) == 0
        assert load_attempt(db, reference).status == "QUEUED"
        db.execute(text("SELECT id FROM attempts WHERE id=:id FOR UPDATE"), {"id": reference})
        assert run() == {"id": str(partial), "status": "COMPLETED"}
        assert run() is None
    args = [
        "run",
        "--once",
        "--profile",
        str(EXAMPLES / "profiles/blackpill_basic.yaml"),
        "--lab-id",
        str(DEMO_LAB_ID),
        "--instance-id",
        str(instance),
    ]
    monkeypatch.setenv("CRAT_ARTIFACT_ROOT", str(tmp_path))
    monkeypatch.setenv("CRAT_DATABASE_URL", engine.url.render_as_string(hide_password=False))
    main(args)
    assert json.loads(capsys.readouterr().out) == {"id": str(reference), "status": "COMPLETED"}
    main(args)
    assert json.loads(capsys.readouterr().out) is None
    with engine.begin() as db:
        assert load_attempt(db, rebound).status == "QUEUED"
        assert load_attempt(db, unknown).status == "QUEUED"
        assert load_attempt(db, outside).status == "QUEUED"
        assert load_attempt(db, broken).grade is None

    assert process_one(engine, files, blue, instance, DEMO_LAB_ID) == {
        "id": str(rebound),
        "status": "COMPLETED",
    }
    with engine.begin() as db:
        assert db.scalar(text("SELECT count(*) FROM lms_results")) == 3
        for aid, expected in ((reference, "100.00"), (partial, "85.00"), (rebound, "4.25")):
            attempt = load_attempt(db, aid)
            assert attempt.grade and attempt.grade.value == expected and attempt.grade.revision == 1
            row = db.execute(
                text("""
                    SELECT * FROM virtual_runs v JOIN lms_results r USING(attempt_id)
                    WHERE attempt_id=:id
                """),
                {"id": aid},
            ).one()
            assert row.journal["image_sha256"] == attempt.submission.firmware.sha256
            assert len(row.analysis["metrics"]) == 28
            assert row.evaluation["grade"]["value"] == expected
            assert "виртуальном" in row.feedback
            public = StudentReport.model_validate(row.report)
            assert public.details == ()
            if aid == rebound:
                assert public.mode == "minimal" and not public.criteria
            else:
                assert public.mode == "educational"
                assert [c.name for c in public.criteria] == ["Инициализация"]


@pytest.mark.parametrize("phases", [False, True])
def test_live_runner(
    engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, phases: bool
) -> None:
    from fastapi.testclient import TestClient
    from httpx2 import Response

    from crat_contracts.api import Receipt
    from crat_runner.demo import DEMO_LAB_ID, samples
    from crat_scenario.hardware import validate_profile
    from crat_server import runner_http, runner_store
    from crat_server.main import app
    from crat_server.runner_results import accepted_bundle
    from crat_server.sessions import DEFAULT_LAB

    instance = uuid4()
    source = LAB + "\nsetup: [{uart.flush: {interface: USART1}}]\n" if phases else LAB
    _, deliveries = _deliveries(engine, instance, lab=DEFAULT_LAB, first_scenario=source)
    (old, other_image), (new, _) = deliveries
    profile_file = EXAMPLES / "profiles/bluepill_basic.yaml"
    profile = read_document(profile_file, HardwareProfile)
    image = samples(validate_profile(profile))[Firmware.PARTIAL]
    files = LocalFiles(tmp_path)
    attempts = Attempts(engine, files)
    unknown = attempts.submit(instance, old.model_copy(update={"student_id": "11358"}), other_image)
    assert unknown.status == "QUEUED"
    firmware = old.firmware.model_copy(
        update={"size_bytes": len(image), "sha256": hashlib.sha256(image).hexdigest()}
    )
    first, second = (
        attempts.submit(instance, m.model_copy(update={"firmware": firmware}), image)
        for m in (old, new)
    )
    assert first.status == second.status == "QUEUED"
    monkeypatch.setattr(runner_http, "staff_engine", lambda: engine)
    monkeypatch.setenv("CRAT_ARTIFACT_ROOT", str(tmp_path))
    example = json.loads((EXAMPLES / "contracts/runner.json").read_bytes())
    foreign = uuid4()
    with engine.begin() as db:
        db.execute(text("INSERT INTO laboratories(id,name) VALUES(:id,'foreign')"), {"id": foreign})
        content = Content(db)
        draft = content.create("hardware_profile", profile_file.read_text("utf8"))
        version = content.publish(draft.item_id, expected_revision=1)
        with pytest.raises(ValueError):
            runner_store.issue_invitation(db, uuid4(), DEMO_LAB_ID, version.id)
    heartbeat = example["heartbeat"] | {"profile": version.reference().model_dump(mode="json")}
    claim = example["claim"]
    base = "/api/v1/runner"
    with TestClient(app, base_url="https://testserver") as client:

        def enroll(lab: UUID = DEFAULT_LAB, *, modern: bool = False) -> dict[str, str]:
            with engine.begin() as db:
                token = runner_store.issue_invitation(db, uuid4(), lab, version.id)
            registration = {
                "schema_version": "1.0",
                "token": token,
                "runner_version": "0.1.0",
                "supported_schemas": ["1.0"],
                "supported_protocols": ["1.0"],
            }
            if modern:
                registration["supported_protocols"] = ["1.0", "1.1"]
            path = base + "/registrations"
            assert (
                client.post(path, json=registration | {"supported_protocols": ["2.0"]}).status_code
                == 409
            )
            response = client.post(path, json=registration)
            assert response.status_code == 200 and response.headers["Cache-Control"] == "no-store"
            assert client.post(path, json=registration).status_code == 401
            protocol = "1.1" if modern else "1.0"
            assert response.json()["protocol_version"] == protocol
            headers = {
                "Authorization": "Bearer " + response.json()["token"],
                "X-Runner-Protocol": protocol,
            }
            assert client.post(base + "/claims", headers=headers, json=claim).status_code == 409
            other = "1.0" if modern else "1.1"
            incompatible = heartbeat | {"supported_protocols": [other]}
            assert (
                client.post(base + "/heartbeats", headers=headers, json=incompatible).status_code
                == 409
            )
            wrong = headers | {"X-Runner-Protocol": other}
            both = heartbeat | {"supported_protocols": ["1.0", "1.1"]}
            assert client.post(base + "/heartbeats", headers=wrong, json=both).status_code == 409
            ack = client.post(base + "/heartbeats", headers=headers, json=both)
            assert ack.json()["protocol_version"] == protocol
            assert ack.json()["action"] == "CONTINUE"
            return headers

        def poll(headers: dict[str, str]) -> Response:
            return client.post(base + "/claims", headers=headers, json=claim)

        outsider = enroll(foreign)
        assert poll(outsider).status_code == 204
        if phases:
            legacy = enroll()
            assert poll(legacy).status_code == 204
            with engine.begin() as db:
                capacity = runner_store.Capacity(db, {DEFAULT_LAB})
                requirements = parse_scenario(source).requirements
                assert capacity.counts(DEFAULT_LAB, requirements, phase_journal=True) == (0, 0)
                assert capacity.counts(DEFAULT_LAB, requirements) == (1, 1)
        benches = [enroll(modern=phases), enroll(modern=phases)]
        with ThreadPoolExecutor(2) as pool:
            outcomes = list(pool.map(poll, benches))
        assert sorted(o.status_code for o in outcomes) == [200, 204]
        with engine.begin() as db:
            capacity = runner_store.Capacity(db, {DEFAULT_LAB})
            assert capacity.counts(
                DEFAULT_LAB, parse_scenario(source).requirements, phase_journal=phases
            ) == (2, 1)
        winner = next(i for i, o in enumerate(outcomes) if o.status_code == 200)
        auth = benches[winner]
        spare = benches[1 - winner]
        assignment = Assignment.model_validate(outcomes[winner].json())
        assert (
            assignment.run.origin.type == "STUDENT" and assignment.run.origin.attempt_id == first.id
        )
        run = base + "/runs/" + str(assignment.run.id)
        assert poll(auth).json()["run"] == outcomes[winner].json()["run"]
        assert poll(spare).status_code == 204
        assert client.get(run, headers=spare).status_code == 404
        assert client.get(run, headers=outsider).status_code == 404
        assert client.get(run).status_code == 401
        assert client.get(run, headers=auth | {"X-Runner-Protocol": "9.0"}).status_code == 409
        assert (
            client.post(
                base + "/claims", headers=auth, json=claim | {"request_id": str(uuid4())}
            ).status_code
            == 409
        )
        lease = {"schema_version": "1.0", "lease_id": str(assignment.lease.lease_id)}
        headers = auth | {"X-Lease-ID": lease["lease_id"]}
        assert client.get(run + "/files/firmware", headers=auth).status_code == 409
        assert (
            client.get(base + f"/profiles/{version.id}", headers=auth).content
            == version.source_yaml.encode()
        )
        for kind, data in (
            ("scenario", source.encode()),
            ("firmware", image),
            ("profile", version.source_yaml.encode()),
        ):
            response = client.get(run + "/files/" + kind, headers=headers)
            assert (
                response.content == data
                and response.headers["X-Content-SHA256"] == hashlib.sha256(data).hexdigest()
            )
        renewal = lease | {"request_id": str(uuid4())}
        deadline = client.post(run + "/renewals", headers=auth, json=renewal).json()["expires_at"]
        assert (
            client.post(run + "/renewals", headers=auth, json=renewal).json()["expires_at"]
            == deadline
        )
        assert client.post(run + "/flashing", headers=auth, json=lease).status_code == 409
        for index, state in enumerate(("PREPARING", "EXECUTING", "UPLOADING"), 1):
            progress = lease | {"sequence": index, "status": state}
            for _ in range(2):
                assert client.put(run + "/progress", headers=auth, json=progress).status_code == 204
            if index == 1:
                for _ in range(2):
                    assert (
                        client.post(run + "/flashing", headers=auth, json=lease).status_code == 200
                    )
        lab = parse_scenario(source)
        bench = VirtualBench(profile, lab.requirements, Simulation(firmware=Firmware.PARTIAL))
        report = execute(lab, bench, image, sha256=assignment.firmware.sha256)
        bundle = pack_report(report, assignment, phase_journal=phases)

        def upload(path: str, data: bytes, *, digest: str | None = None) -> Response:
            return client.put(
                run + path,
                headers=headers
                | {
                    "Content-Type": "application/json"
                    if path == "/manifest"
                    else "application/octet-stream",
                    "X-Content-SHA256": digest or hashlib.sha256(data).hexdigest(),
                },
                content=data,
            )

        completion = lease | {"manifest_sha256": hashlib.sha256(bundle.manifest).hexdigest()}
        assert upload("/manifest", bundle.manifest, digest="0" * 64).status_code == 422
        assert upload("/manifest", bundle.manifest.replace(b"virtual.", b"")).status_code == 409
        expected = str(journal_id(assignment.run.id, phase_journal=phases)).encode()
        wrong_key = str(journal_id(assignment.run.id, phase_journal=not phases)).encode()
        assert upload("/manifest", bundle.manifest.replace(expected, wrong_key)).status_code == 409
        assert upload("/manifest", bundle.manifest).json()["missing"]
        assert upload("/manifest", bundle.manifest + b" ").status_code == 409
        assert client.post(run + "/complete", headers=auth, json=completion).status_code == 409
        for key, data in bundle.objects.items():
            if not data:
                continue
            path = f"/objects/{key}/parts/0"
            assert upload(path, data[:-1]).status_code == 422
            assert upload(path, data).status_code == 204
            assert upload(path, data).status_code == 204
            assert upload(path, bytes([data[0] ^ 1]) + data[1:]).status_code == 409
        engine.dispose()
        assert upload("/manifest", bundle.manifest).json()["missing"] == []
        receipt = Receipt.model_validate(
            client.post(run + "/complete", headers=auth, json=completion).json()
        )
        with engine.begin() as db:
            assert accepted_bundle(db, files, receipt) == bundle
            with pytest.raises(ValueError):
                accepted_bundle(db, files, receipt.model_copy(update={"manifest_sha256": "0" * 64}))
            assert db.scalar(text("SELECT count(*) FROM background_jobs")) == 1
            assert (
                db.scalar(text("SELECT flash_count FROM attempts WHERE id=:id"), {"id": first.id})
                == 1
            )
            assert load_attempt(db, first.id).status == "EVALUATING"
            assert load_attempt(db, second.id).status == "QUEUED"
            assert load_attempt(db, unknown.id).status == "QUEUED"
            db.execute(text("UPDATE runner_runs SET expires_at=clock_timestamp()"))
        assert (
            Receipt.model_validate(
                client.post(run + "/complete", headers=auth, json=completion).json()
            )
            == receipt
        )
        assert (
            client.post(
                run + "/complete", headers=auth, json=completion | {"manifest_sha256": "0" * 64}
            ).status_code
            == 409
        )
        assert client.get(run, headers=auth).json()["run"]["status"] == "COMPLETED"
        assert (
            client.post(
                base + "/claims", headers=spare, json=claim | {"request_id": str(uuid4())}
            ).status_code
            == 204
        )
        with engine.begin() as db:
            runner_store.revoke(db, assignment.run.bench_id)
        assert client.get(run, headers=auth).status_code == 401


def journal_samples(
    engine: Engine, instance: UUID, lab: UUID, tmp_path: Path
) -> tuple[MoodleSubmission, list[str]]:
    from crat_scenario.hardware import validate_profile
    from crat_server import lms_catalog
    from crat_server.demo_worker import process_one, samples

    _, deliveries = _deliveries(engine, instance, lab=lab)
    original, _ = deliveries[0]

    with engine.begin() as db:
        lms_catalog.publish_check(
            db,
            lab,
            original.check_version_id,
            "Lab",
            public_criteria=("initialization", "switching"),
        )
    files = LocalFiles(tmp_path)
    attempts = Attempts(engine, files)
    profile = read_document(EXAMPLES / "profiles/bluepill_basic.yaml", HardwareProfile)
    ids: list[str] = []
    for number, image in enumerate(samples(validate_profile(profile)).values()):
        file = original.firmware.model_copy(
            update={
                "sha256": hashlib.sha256(image).hexdigest(),
                "size_bytes": len(image),
                "object_id": uuid4(),
            }
        )
        item = original.model_copy(
            update={"external_attempt_id": str(number), "attempt_number": number, "firmware": file}
        )
        saved = attempts.submit(instance, item, image)
        result = process_one(engine, files, profile, instance, lab)
        assert result and result["status"] == "COMPLETED"
        ids.append(str(saved.id))

    return original, ids


def test_recalculation(engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from fastapi.testclient import TestClient

    from crat_contracts.staff import Login, RecalculationPreview
    from crat_server import lms_catalog, lms_http, lms_keys, sessions, staff_access
    from crat_server.demo_worker import DEMO_LAB_ID
    from crat_server.evaluation_worker import process_one
    from crat_server.main import app

    for module in (sessions, lms_http, staff_access):
        monkeypatch.setattr(module, "staff_engine", lambda: engine)
    instance, foreign = uuid4(), uuid4()
    lab = DEMO_LAB_ID
    login = Login(schema_version="1.0", username="teacher", password="test-only")
    with engine.begin() as db:
        secret = lms_keys.issue(db, instance)
        teacher = sessions.create_user(db, login, "Teacher")
        db.execute(text("INSERT INTO laboratories(id,name) VALUES(:id,'demo')"), {"id": lab})
        db.execute(
            text("""INSERT INTO lab_members(lab_id,staff_id,roles)
          VALUES (:lab,:teacher,ARRAY['teacher'])"""),
            {"lab": lab, "teacher": teacher},
        )
        code = lms_catalog.issue_code(db, instance, teacher)

    monkeypatch.setenv("CRAT_ARTIFACT_ROOT", str(tmp_path))
    original, ids = journal_samples(engine, instance, lab, tmp_path)
    _, others = _deliveries(engine, foreign, lab=lab)
    hidden = Attempts(engine, LocalFiles(tmp_path)).submit(foreign, *others[0])

    pending = Attempts(engine, LocalFiles(tmp_path)).submit(instance, original, others[0][1])
    with engine.begin() as db:
        content = Content(db)
        source = (EXAMPLES / "rubrics/uart_gpio_points.yaml").read_text("utf8")
        draft = content.create("rubric", source.replace("points: 10", "points: 20", 1))
        version = content.publish(draft.item_id, expected_revision=1)
        db.execute(
            text("""
            INSERT INTO staff_content(item_id,lab_id,author_id,name,visibility)
            VALUES(:id,:lab,:teacher,'Rubric','PRIVATE')
        """),
            {"id": draft.item_id, "lab": lab, "teacher": teacher},
        )

    base = "/api/v1/staff"
    url = base + "/recalculations"
    operations = base + "/operations/"
    detail = base + "/attempts/" + ids[1]
    lms = "/api/v1/lms"
    headers = {"Authorization": "Bearer " + secret}
    with TestClient(app, base_url="https://testserver") as client:
        csrf = client.get(base + "/session").json()["csrf_token"]

        def auth() -> dict[str, str]:
            return {"X-CSRF-Token": csrf, "Idempotency-Key": str(uuid4())}

        csrf = client.post(base + "/session", json=login.model_dump(), headers=auth()).json()[
            "csrf_token"
        ]
        link = client.post(
            lms + "/teacher-links",
            headers=headers,
            json={"schema_version": "1.0", "teacher_id": "42", "code": code},
        ).json()
        access = {
            "schema_version": "1.0",
            "teacher_id": "42",
            "link_id": link["id"],
            "assignment_id": original.assignment_id,
            "course_id": original.course_id,
        }
        query = {
            "schema_version": "1.0",
            "attempt_ids": ids + [str(pending.id)],
            "rubric_version_id": str(version.id),
        }
        assert client.post(url, json=query, headers=auth()).status_code == 404
        assert client.post(lms + "/check-catalog", headers=headers, json=access).is_success
        assert client.post(url, json=query, headers=auth()).status_code == 404
        with engine.begin() as db:
            db.execute(text("UPDATE staff_content SET visibility='LABORATORY'"))
        assert client.post(url, json=query).status_code == 403
        assert (
            client.post(
                url, json=query | {"attempt_ids": ids + [str(hidden.id)]}, headers=auth()
            ).status_code
            == 404
        )
        assert (
            client.post(url, json=query | {"attempt_ids": ids * 2}, headers=auth()).status_code
            == 422
        )
        key = auth()
        queued = client.post(url, json=query, headers=key)
        assert queued.status_code == 202 and queued.json()["status"] == "PENDING"
        preview_id = queued.json()["id"]
        preview_url = url + "/" + preview_id
        assert client.post(url, json=query, headers=key).json() == queued.json()
        assert client.get(preview_url).status_code == 409

        def work(operation: str, error: str | None = None) -> None:
            job = process_one(engine, LocalFiles(tmp_path))
            assert job and job.last_error == error
            status = client.get(operations + operation).json()
            if error:
                assert status["status"] == "FAILED" and status["errors"][0]["code"] == error
            else:
                assert status["status"] == "SUCCEEDED" and status["processed"] == status["total"]

        work(preview_id)
        preview = RecalculationPreview.model_validate(client.get(preview_url).json())
        one, two, missing = preview.rows
        assert missing.excluded == "insufficient_data" and missing.evaluation_id is None
        assert one.evaluation_id and two.evaluation_id and two.previous and two.proposed
        assert two.previous.value == "85.00" and two.proposed.value == "86.36"
        assert len(client.get(detail).json()["grades"]) == 1
        confirm = preview_url + "/confirm"
        all_ids = [str(one.evaluation_id), str(two.evaluation_id)]
        batch = {"schema_version": "1.0", "evaluation_ids": all_ids}
        assert (
            client.post(
                confirm, json=batch | {"evaluation_ids": [str(uuid4())]}, headers=auth()
            ).status_code
            == 422
        )
        partial = batch | {"evaluation_ids": all_ids[1:]}
        key = auth()
        first = client.post(confirm, json=partial, headers=key)
        assert first.status_code == 202
        stale = client.post(confirm, json=batch, headers=auth())
        assert stale.status_code == 202
        work(first.json()["id"])
        work(stale.json()["id"], "revision_conflict")
        assert client.post(confirm, json=partial, headers=key).json() == first.json()
        assert client.post(confirm, json=batch, headers=auth()).status_code == 409
        assert len(client.get(base + "/attempts/" + ids[0]).json()["grades"]) == 1
        current = client.get(detail).json()
        assert [g["value"] for g in current["grades"]] == ["85.00", "86.36"]
        report = client.get(detail + "/report").json()
        assert report["evaluation_id"] == str(two.evaluation_id)
        assert report["delivery"] == "pending"
        address = {
            "course_id": original.course_id,
            "assignment_id": original.assignment_id,
            "student_id": original.student_id,
        }
        public = lms + "/attempts/" + ids[1]
        published = LmsAttempt.model_validate(
            client.get(public, params=address, headers=headers).json()
        )
        assert (
            published.grade and published.grade.revision == 2 and published.grade.value == "86.36"
        )
        visible = client.get(public + "/report", params=address, headers=headers).json()
        assert [row["name"] for row in visible["criteria"]] == [
            "Физическое переключение выхода GPIO"
        ]
        ack = {
            "schema_version": "1.0",
            "address": published.address.model_dump(mode="json"),
            "grade": published.grade.model_dump(mode="json"),
        }
        for grade in reversed(current["grades"]):
            receipt = client.post(
                public + "/acknowledgements", json=ack | {"grade": grade}, headers=headers
            )
            assert receipt.json()["acknowledged_revision"] == 2

        single = query | {"attempt_ids": [ids[1]]}
        revoked = client.post(url, json=single, headers=auth()).json()["id"]
        with engine.begin() as db:
            db.execute(text("UPDATE lab_members SET roles=ARRAY['admin']"))
        assert client.get(preview_url).status_code == 403
        assert client.get(operations + revoked).status_code == 403
        assert client.post(confirm, json=partial, headers=key).status_code == 403
        failed = process_one(engine, LocalFiles(tmp_path))
        assert failed and failed.last_error == "forbidden"
        with engine.begin() as db:
            db.execute(text("UPDATE lab_members SET roles=ARRAY['teacher']"))
            assert db.scalar(text("SELECT count(*) FROM virtual_runs")) == 2
            assert db.scalar(text("SELECT count(*) FROM confirmed_recalculations")) == 1
        # 95/110 → 863.64. Rescaling the rounded 86.36 would incorrectly publish 863.60.
        scale = {"maximum": "1000"}
        observation = ack | {
            "reason": "scale_changed",
            "current_scale": scale,
            "observed": {"value": "75", "scale": scale},
        }
        cid = client.post(public + "/conflicts", json=observation, headers=headers).json()[
            "conflict_id"
        ]
        view = detail + "/grade-conflict"
        approve = lms + "/resolution-approvals"
        resolve = detail + "/grade-resolutions"
        options = client.get(view).json()
        assert options["automatic_proposal"] == {"value": "863.64", "scale": scale}
        assert options["approved_action"] is None and options["conflict_id"] == cid
        decision = {
            "schema_version": "1.0",
            "conflict_id": cid,
            "action": "rescale_auto",
            "grade": options["automatic_proposal"],
            "expected_revision": 2,
        }
        request = decision | {"attempt_id": ids[1], "access": access}
        reason = {"reason": "Шкала изменена в Moodle"}
        assert client.post(resolve, json=decision | reason, headers=auth()).status_code == 403
        wrong = request | {"grade": {"value": "863.60", "scale": scale}}
        assert client.post(approve, json=wrong, headers=headers).status_code == 409
        assert client.post(approve, json=request, headers=headers).is_success
        assert client.get(view).json()["approved_action"] == "rescale_auto"
        # A subsequent edit, even before a decision, invalidates the exact old grant.
        newer = observation | {
            "previous_conflict_id": cid,
            "observed": {"value": "74", "scale": scale},
        }
        refresh = public + "/conflict-observations"
        updated = client.post(refresh, json=newer, headers=headers).json()
        assert client.post(refresh, json=newer, headers=headers).json() == updated
        fresh = updated["conflict_id"]
        assert fresh != cid and client.get(view).json()["approved_action"] is None
        assert client.post(resolve, json=decision | reason, headers=auth()).status_code == 409
        request["conflict_id"] = fresh
        decision["conflict_id"] = fresh
        assert client.post(approve, json=request, headers=headers).is_success
        key = auth()
        assert (
            client.post(
                resolve, json=decision | reason | {"action": "manual"}, headers=auth()
            ).status_code
            == 403
        )
        approved = client.post(resolve, json=decision | reason, headers=key)
        assert approved.json() == options["automatic_proposal"] | {"revision": 3}
        assert client.post(resolve, json=decision | reason, headers=key).json() == approved.json()
        assert client.get(view).status_code == 404
        received = client.get(public, params=address, headers=headers).json()
        assert received["resolution_id"] == fresh and received["grade"] == approved.json()
        assert client.get(public + "/report", params=address, headers=headers).json() == visible | {
            "revision": 3
        }
        ack["grade"] = received["grade"]
        assert client.post(public + "/acknowledgements", json=ack, headers=headers).is_success
        recalculated = client.post(url, json=single, headers=auth()).json()["id"]
        work(recalculated)
        proposal = client.get(url + "/" + recalculated).json()["rows"][0]
        assert proposal["proposed"] == options["automatic_proposal"]
        with engine.begin() as db:
            assert db.scalar(text("SELECT count(*) FROM replaced_grade_conflicts")) == 1
            assert db.scalar(text("SELECT source_revision FROM grade_decisions")) == 2
        conflict = ack | {
            "reason": "manual_change",
            "current_scale": scale,
            "observed": {"value": "75", "scale": scale},
        }
        current_conflict = client.post(
            public + "/conflicts", json=conflict, headers=headers
        ).json()["conflict_id"]
        manual = client.post(url, json=single, headers=auth()).json()["id"]
        work(manual)
        assert client.get(url + "/" + manual).json()["rows"][0]["excluded"] == "manual_override"
        observed = {"value": "75", "scale": scale}
        adoption = decision | {
            "action": "accept_moodle",
            "expected_revision": 3,
            "conflict_id": current_conflict,
            "grade": observed,
        }
        grant = adoption | {"attempt_id": ids[1], "access": access}
        assert client.post(approve, json=grant, headers=headers).is_success
        adopted = client.post(resolve, json=adoption | reason, headers=auth()).json()
        assert adopted == observed | {"revision": 4}
        assert (
            client.get(public + "/report", params=address, headers=headers).json()["mode"]
            == "minimal"
        )
        locked = client.post(url, json=single, headers=auth()).json()["id"]
        work(locked)
        assert client.get(url + "/" + locked).json()["rows"][0]["excluded"] == "manual_override"


def test_staff_attempt_journal(
    engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fastapi.testclient import TestClient

    from crat_contracts.staff import Login
    from crat_server import lms_catalog, lms_http, lms_keys, sessions, staff_access
    from crat_server.demo_worker import DEMO_LAB_ID
    from crat_server.main import app

    for module in (sessions, lms_http, staff_access):
        monkeypatch.setattr(module, "staff_engine", lambda: engine)
    instance, foreign = uuid4(), uuid4()
    lab = DEMO_LAB_ID
    login = Login(schema_version="1.0", username="teacher", password="test-only")
    with engine.begin() as db:
        secret = lms_keys.issue(db, instance)
        teacher = sessions.create_user(db, login, "Teacher")
        db.execute(text("INSERT INTO laboratories(id,name) VALUES(:id,'demo')"), {"id": lab})
        db.execute(
            text("""INSERT INTO lab_members(lab_id,staff_id,roles)
          VALUES (:lab,:teacher,ARRAY['teacher'])"""),
            {"lab": lab, "teacher": teacher},
        )
        code = lms_catalog.issue_code(db, instance, teacher)

    original, ids = journal_samples(engine, instance, lab, tmp_path)
    _, others = _deliveries(engine, foreign, lab=lab)
    hidden = Attempts(engine, LocalFiles(tmp_path)).submit(foreign, *others[0])

    prefix = "/api/v1/staff"
    path = f"{prefix}/laboratories/{lab}/attempts"
    detail = f"{prefix}/attempts/{ids[1]}"
    with TestClient(app, base_url="https://testserver") as client:
        assert client.get(path).status_code == 401
        csrf = client.get(prefix + "/session").json()["csrf_token"]
        signed = client.post(
            prefix + "/session",
            json=login.model_dump(),
            headers={"X-CSRF-Token": csrf, "Idempotency-Key": str(uuid4())},
        )
        assert signed.status_code == 200
        assert client.get(path).json()["items"] == []
        assert client.get(detail).status_code == 404
        headers = {"Authorization": "Bearer " + secret}
        linked = client.post(
            "/api/v1/lms/teacher-links",
            headers=headers,
            json={"schema_version": "1.0", "teacher_id": "42", "code": code},
        )
        assert linked.status_code == 200
        access = {
            "schema_version": "1.0",
            "teacher_id": "42",
            "link_id": linked.json()["id"],
            "assignment_id": original.assignment_id,
            "course_id": original.course_id,
        }
        assert (
            client.post("/api/v1/lms/check-catalog", json=access, headers=headers).status_code
            == 200
        )
        for suffix in ("", "/report", "/evidence", "/measurements"):
            assert client.get(f"{prefix}/attempts/{hidden.id}" + suffix).status_code == 404
        first = client.get(path, params={"limit": 1}).json()
        assert len(first["items"]) == 1 and first["next_cursor"]
        after = {"cursor": first["next_cursor"]}
        assert client.get(path, params=after | {"search": "42"}).status_code == 400
        second = client.get(path, params=after).json()
        assert {i["id"] for i in first["items"] + second["items"]} == set(ids)
        filtered = {
            "assignment_id": str(original.binding_id),
            "status": "COMPLETED",
            "search": original.student_id,
        }
        assert len(client.get(path, params=filtered).json()["items"]) == 2
        assert not client.get(path, params={"search": "%"}).json()["items"]
        data = client.get(detail).json()
        assert data["attempt"]["id"] == ids[1] and data["grades"][0]["value"] == "85.00"
        report = client.get(detail + "/report")
        assert report.headers["Cache-Control"] == "no-store"
        assert report.json()["delivery"] == "pending" and report.json()["criteria"]
        measurements = detail + "/measurements"
        listing = client.get(measurements)
        assert listing.status_code == 200 and listing.headers["Cache-Control"] == "no-store"
        index = listing.json()
        assert index["available"] and index["reason"] is None
        assert index["attempt_id"] == ids[1] and index["test_id"] is None
        assert index["run_id"] == report.json()["run_id"]
        assert index["evaluation_id"] == report.json()["evaluation_id"]
        evidence = client.get(detail + "/evidence").json()
        assert evidence["run_id"] == index["run_id"]
        assert evidence["evaluation_id"] == index["evaluation_id"]
        assert [run["mode"] for run in evidence["runs"]] == ["demo"]
        assert evidence["runs"][0]["manifest_sha256"] is None
        assert index["scenario_sha256"] == hashlib.sha256(LAB.encode()).hexdigest()
        assert "object_id" not in listing.text
        entries = {item["measurement"]: item for item in index["fragments"]}
        gpio = entries["first_on.trace"]
        assert gpio["channels"] == ["PA5"] and "switching" in gpio["criteria_ids"]
        assert any(item["quantity"] == "rose" and item["value"] for item in gpio["metrics"])
        assert gpio["limits"][0]["quantity"] == "stable_window"
        address = measurements + "/" + gpio["id"]
        raw = client.get(address).json()
        channel = raw["channels"][0]
        assert channel["name"] == "PA5" and channel["initial"] is False
        edge = channel["edges"][0]
        assert edge["value"] is True
        instant = client.get(
            address, params={"from_ns": edge["at_ns"], "to_ns": edge["at_ns"]}
        ).json()
        assert instant["channels"][0]["edges"] == [edge]
        cropped = client.get(address, params={"from_ns": edge["at_ns"] + 1}).json()
        assert cropped["channels"][0] == {"name": "PA5", "initial": True, "edges": []}
        assert client.get(address, params={"to_ns": 0}).status_code == 422
        assert client.get(address, params={"object_id": str(uuid4())}).status_code == 422
        assert client.get(measurements + "/" + str(uuid4())).status_code == 404
        assert client.get(address.replace(ids[1], ids[0])).status_code == 404
        reply = entries["boot.reply"]
        assert reply["limits"][0]["max_ns"] == 500_000_000
        assert any(metric["quantity"] == "elapsed_ns" for metric in reply["metrics"])
        reply_url = measurements + "/" + reply["id"]
        original_uart = client.get(reply_url).json()["uart"]
        assert (
            bytes.fromhex("".join(e["hex"] for e in original_uart if e["direction"] == "rx"))
            == b"OFF\r\n"
        )
        with monkeypatch.context() as small_pages:
            small_pages.setattr("crat_server.measurements.PAGE_SIZE", 2)
            page = client.get(reply_url).json()
            events = page["uart"]
            assert len(events) == 2 and page["next_cursor"]
            params = {"cursor": page["next_cursor"]}
            assert client.get(address, params=params).status_code == 400
            assert client.get(reply_url, params=params | {"from_ns": 0}).status_code == 400
            while page["next_cursor"]:
                page = client.get(reply_url, params={"cursor": page["next_cursor"]}).json()
                events.extend(page["uart"])
            assert events == original_uart
        with engine.begin() as db:
            db.execute(
                text("UPDATE virtual_runs SET journal='{}' WHERE attempt_id=:id"), {"id": ids[0]}
            )
        corrupt = client.get(measurements.replace(ids[1], ids[0])).json()
        assert not corrupt["available"] and corrupt["reason"] and not corrupt["fragments"]
        context = {
            k: data["attempt"]["submission"][k]
            for k in (
                "assignment_id",
                "course_id",
                "student_id",
                "external_attempt_id",
                "attempt_number",
            )
        }
        observed = {"value": "72", "scale": {"maximum": "100"}}
        ack = {"schema_version": "1.0", "address": context, "grade": data["grades"][0]}
        lms = f"/api/v1/lms/attempts/{ids[1]}"
        assert client.post(lms + "/acknowledgements", headers=headers, json=ack).status_code == 200
        assert client.get(detail + "/report").json()["delivery"] == "confirmed"
        conflict = client.post(
            lms + "/conflicts",
            headers=headers,
            json=ack
            | {
                "reason": "manual_change",
                "current_scale": {"maximum": "100"},
                "observed": observed,
            },
        )
        assert conflict.status_code == 200
        assert client.get(detail + "/report").json()["delivery"] == "blocked"
        approve = {
            "schema_version": "1.0",
            "access": access,
            "grade": observed,
            "expected_revision": 1,
            "attempt_id": ids[1],
            "conflict_id": conflict.json()["conflict_id"],
        }
        grant = "/api/v1/lms/grade-approvals"
        command = detail + "/manual-grades"
        auth = {"Idempotency-Key": str(uuid4()), "X-CSRF-Token": signed.json()["csrf_token"]}
        manual = {"schema_version": "1.0", "expected_revision": 1, "reason": "verified", **observed}
        assert client.post(command, json=manual, headers=auth).status_code == 403
        wrong = approve | {"attempt_id": ids[0]}
        assert client.post(grant, json=wrong, headers=headers).status_code == 403
        assert client.post(grant, json=approve, headers=headers).status_code == 200
        assert client.post(command, json=manual | {"value": "74"}, headers=auth).status_code == 403
        with engine.begin() as db:
            db.execute(text("UPDATE moodle_grade_approvals SET expires_at=clock_timestamp()"))
        assert client.post(command, json=manual, headers=auth).status_code == 403
        assert client.post(grant, json=approve, headers=headers).status_code == 200
        revoke = {"schema_version": "1.0", "teacher_id": "42"}
        assert (
            client.post("/api/v1/lms/access-revocations", headers=headers, json=revoke).status_code
            == 200
        )
        assert client.get(detail).status_code == 404
        assert (
            client.post("/api/v1/lms/check-catalog", json=access, headers=headers).status_code
            == 200
        )
        assert client.post(command, json=manual, headers=auth).status_code == 403
        assert client.post(grant, json=approve, headers=headers).status_code == 200
        for _ in range(2):
            revision = client.post(command, json=manual, headers=auth)
            assert revision.status_code == 200 and revision.json() == observed | {"revision": 2}
        assert client.get(detail + "/report").json()["delivery"] == "pending"
        assert client.post(grant, json=approve, headers=headers).status_code == 403
        with engine.begin() as db:
            assert db.scalar(text("SELECT count(*) FROM moodle_grade_approvals")) == 0
            assert (
                db.scalar(text("SELECT count(*) FROM staff_audit WHERE action='setManualGrade'"))
                == 1
            )
        assert (
            client.post(
                lms + "/acknowledgements",
                headers=headers,
                json=ack | {"grade": observed | {"revision": 2}},
            ).status_code
            == 200
        )
        assert client.get(detail + "/report").json()["delivery"] == "confirmed"
        with engine.begin() as db:
            db.execute(text("UPDATE lab_members SET roles=ARRAY['admin']"))
        assert client.get(path).status_code == 403
        assert client.get(detail).status_code == 403
        with engine.begin() as db:
            db.execute(text("UPDATE lab_members SET roles=ARRAY['teacher']"))
            db.execute(
                text("UPDATE moodle_firmware_access SET checked_at=now()-interval '5 minutes'")
            )
        assert client.get(path).json()["items"] == []
        assert client.get(detail + "/report").status_code == 404
        assert client.get(measurements).status_code == 404
        assert client.get(address).status_code == 404


def test_staff_bench_control(
    engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fastapi.testclient import TestClient
    from httpx2 import Response

    from crat_contracts.staff import Bench, Login
    from crat_runner.demo import samples
    from crat_scenario.hardware import get_platform
    from crat_server import runner_http, runner_store, sessions, staff_access
    from crat_server.main import app

    for module in (runner_http, sessions, staff_access):
        monkeypatch.setattr(module, "staff_engine", lambda: engine)
    lab = sessions.DEFAULT_LAB
    other = uuid4()
    engineer = Login(schema_version="1.0", username="engineer", password="testing")
    with engine.begin() as db:
        actor = sessions.create_user(db, engineer, "Engineer")
        db.execute(
            text("INSERT INTO laboratories(id,name) VALUES(:other,'Other')"), {"other": other}
        )
        db.execute(
            text("""
            INSERT INTO lab_members(lab_id,staff_id,roles)
            VALUES (:lab,:actor,ARRAY['engineer']),(:other,:actor,ARRAY['teacher'])
        """),
            {"lab": lab, "actor": actor, "other": other},
        )
    prefix = "/api/v1/staff"
    k2 = "/api/v1/runner"
    benches = prefix + f"/laboratories/{lab}/benches"
    template = {"schema_version": "1.0"}
    with (
        TestClient(app, base_url="https://testserver") as user,
        TestClient(app, base_url="https://testserver") as runner,
    ):
        assert user.get(benches).status_code == 401
        session = prefix + "/session"
        csrf = user.get(session).json()["csrf_token"]

        def command() -> dict[str, str]:
            return {"X-CSRF-Token": csrf, "Idempotency-Key": str(uuid4())}

        csrf = user.post(session, json=engineer.model_dump(), headers=command()).json()[
            "csrf_token"
        ]

        def profile(name: str, visibility: str = "LABORATORY") -> str:
            body = template | {
                "kind": "hardware_profile",
                "name": name,
                "visibility": visibility,
                "source_yaml": (EXAMPLES / "profiles" / (name + ".yaml")).read_text("utf8"),
            }
            item = user.post(
                prefix + f"/laboratories/{lab}/content", json=body, headers=command()
            ).json()
            version = user.post(
                prefix + "/content/" + item["item_id"] + "/versions",
                json=template | {"expected_revision": 1, "comment": "test"},
                headers=command(),
            ).json()
            return version["reference"]["id"]

        blue = profile("bluepill_basic")
        black = profile("blackpill_basic")
        private = profile("bluepill_basic", "PRIVATE")
        config = template | {"name": "Virtual one", "profile_version_id": blue}
        assert user.post(benches, json=config).status_code == 403
        assert (
            user.post(
                benches, json=config | {"profile_version_id": private}, headers=command()
            ).status_code
            == 404
        )
        foreign = prefix + f"/laboratories/{other}/benches"
        assert user.post(foreign, json=config, headers=command()).status_code == 403
        key = command()
        created = Bench.model_validate(user.post(benches, json=config, headers=key).json())
        assert Bench.model_validate(user.post(benches, json=config, headers=key).json()) == created
        assert created.state == "UNREGISTERED" and created.revision == 1
        bench = prefix + f"/benches/{created.id}"

        def current() -> Bench:
            page = user.get(benches).json()
            assert len(page["items"]) == 1
            return Bench.model_validate(page["items"][0])

        def revision() -> dict[str, object]:
            return {"schema_version": "1.0", "expected_revision": current().revision}

        def change(action: str) -> Response:
            return user.post(
                bench + "/commands",
                headers=command(),
                json=revision() | {"action": action, "reason": "test bench"},
            )

        def status(response: Response) -> str:
            assert response.status_code == 202
            return user.get(prefix + "/operations/" + response.json()["id"]).json()["status"]

        assert user.get(foreign).json()["items"] == []
        assert change("self_test").status_code == 409
        update = config | revision() | {"name": "Updated"}
        assert user.put(bench, json=update, headers=command()).json()["revision"] == 2
        assert user.put(bench, json=update, headers=command()).status_code == 409
        assert (
            user.put(
                bench, json=update | revision() | {"lab_id": str(other)}, headers=command()
            ).status_code
            == 422
        )
        invitations = bench + "/registration-tokens"
        body = revision()
        barrier = Barrier(2)

        def invite(key: dict[str, str]) -> Response:
            barrier.wait()
            return user.post(invitations, headers=key, json=body)

        keys = [command(), command()]
        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(invite, keys))
        assert sorted(r.status_code for r in results) == [200, 409]
        winner = next(i for i, r in enumerate(results) if r.is_success)
        first = results[winner].json()["token"]
        retry = user.post(invitations, headers=keys[winner], json=body)
        assert retry.status_code == 409 and first not in retry.text
        assert user.post(invitations, headers=command(), json=revision()).status_code == 409
        assert first not in user.get(benches).text and current().problem
        with engine.begin() as db:
            with pytest.raises(ValueError):
                runner_store.issue_invitation(db, created.id, lab, UUID(blue))
            assert (
                db.scalar(
                    text("""
                SELECT response FROM staff_command_results WHERE operation='issueRegistrationToken'
            """)
                )
                == {}
            )
            assert first not in str(db.execute(text("SELECT * FROM staff_audit")).all())
            db.execute(text("UPDATE runner_benches SET invite_expires=clock_timestamp()"))
        registration = template | {
            "token": first,
            "runner_version": "0.1.0",
            "supported_schemas": ["1.0"],
            "supported_protocols": ["1.0"],
        }
        assert runner.post(k2 + "/registrations", json=registration).status_code == 401
        issued = user.post(invitations, headers=command(), json=revision()).json()
        registration["token"] = issued["token"]
        credentials = runner.post(k2 + "/registrations", json=registration).json()
        auth = {"X-Runner-Protocol": "1.0", "Authorization": "Bearer " + credentials["token"]}
        assert current().state == "INITIALIZING"
        example = json.loads((EXAMPLES / "contracts/runner.json").read_bytes())
        health = example["heartbeat"] | {"profile": credentials["profile"]}
        pulse = k2 + "/heartbeats"

        def heartbeat() -> str:
            return runner.post(pulse, json=health, headers=auth).json()["action"]

        def poll() -> Response:
            return runner.post(
                k2 + "/claims", headers=auth, json=example["claim"] | {"request_id": str(uuid4())}
            )

        assert heartbeat() == "CONTINUE" and current().state == "READY"
        with engine.begin() as db:
            db.execute(text("UPDATE runner_benches SET heartbeat_at=now()-interval '60 seconds'"))
        assert current().state == "OFFLINE"
        assert heartbeat() == "CONTINUE"
        assert user.post(invitations, headers=command(), json=revision()).status_code == 409
        changed = config | {"profile_version_id": black}
        assert user.put(bench, headers=command(), json=changed | revision()).status_code == 409
        service_key = command()
        service = revision() | {"action": "maintenance", "reason": "test maintenance"}
        response = user.post(bench + "/commands", headers=service_key, json=service)
        assert status(response) == "SUCCEEDED"
        assert (
            user.post(bench + "/commands", headers=service_key, json=service).json()
            == response.json()
        )
        assert user.post(bench + "/commands", headers=command(), json=service).status_code == 409
        with engine.begin() as db:
            assert db.scalar(text("SELECT count(*) FROM bench_operations")) == 1
            assert (
                db.scalar(text("SELECT reason FROM staff_audit WHERE action='commandBench'"))
                == "maintenance test maintenance"
            )
        assert current().state == "MAINTENANCE" and heartbeat() == "MAINTENANCE"
        assert poll().json()["code"] == "bench_not_ready"
        assert user.put(bench, headers=command(), json=changed | revision()).status_code == 200
        assert runner.get(k2 + "/profiles/" + blue, headers=auth).status_code == 404
        ack = runner.post(
            pulse,
            json=health | {"state": "INITIALIZING", "self_test": "PENDING", "instruments": []},
            headers=auth,
        ).json()
        assert ack["action"] == "RELOAD_PROFILE" and ack["profile"]["id"] == black
        health["profile"] = ack["profile"]
        assert heartbeat() == "MAINTENANCE"
        resume = change("resume")
        assert status(resume) == "PENDING" and poll().status_code == 409
        assert (
            heartbeat() == "SELF_TEST" and status(resume) == "RUNNING" and poll().status_code == 409
        )
        assert heartbeat() == "CONTINUE" and status(resume) == "SUCCEEDED"
        test = change("self_test")
        assert heartbeat() == "SELF_TEST"
        runner.post(pulse, headers=auth, json=health | {"state": "FAULTED", "self_test": "FAILED"})
        assert status(test) == "FAILED" and current().state == "FAULTED"
        recover = change("recover")
        assert current().state == "RECOVERING" and heartbeat() == "SELF_TEST"
        assert heartbeat() == "CONTINUE" and status(recover) == "SUCCEEDED"

        instance = uuid4()
        source = (EXAMPLES / "scenarios/uart_gpio_control_f411.yaml").read_text("utf8")
        _, deliveries = _deliveries(engine, instance, lab=lab, first_scenario=source)
        meta = deliveries[0][0]
        image = samples(get_platform("stm32f411ceu6"))[Firmware.PARTIAL]
        firmware = meta.firmware.model_copy(
            update={"sha256": hashlib.sha256(image).hexdigest(), "size_bytes": len(image)}
        )
        Attempts(engine, LocalFiles(tmp_path)).submit(
            instance, meta.model_copy(update={"firmware": firmware}), image
        )
        assert poll().status_code == 200 and current().state == "BUSY"
        assert change("maintenance").status_code == 409
        assert user.put(bench, headers=command(), json=changed | revision()).status_code == 409
        with engine.begin() as db:
            db.execute(text("UPDATE lab_members SET roles=ARRAY['teacher']"))
        assert current().state == "BUSY"
        assert user.post(benches, json=config, headers=key).status_code == 403
        assert user.get(prefix + "/operations/" + resume.json()["id"]).status_code == 403


def test_virtual_test_run(engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from fastapi.testclient import TestClient
    from httpx2 import Response

    from crat_contracts import api
    from crat_contracts.staff import Login
    from crat_runner.demo import samples
    from crat_scenario.hardware import validate_profile
    from crat_server import runner_http, runner_store, sessions, staff_access
    from crat_server.main import app
    from crat_server.runner_results import accepted_bundle

    for module in (runner_http, sessions, staff_access):
        monkeypatch.setattr(module, "staff_engine", lambda: engine)
    monkeypatch.setenv("CRAT_ARTIFACT_ROOT", str(tmp_path))
    monkeypatch.setenv("CRAT_MAX_PRIORITY_STREAK", "1")
    lab, bench, instance = sessions.DEFAULT_LAB, uuid4(), uuid4()
    _, deliveries = _deliveries(engine, instance, lab=lab)
    meta, _ = deliveries[0]
    profile_path = EXAMPLES / "profiles/bluepill_basic.yaml"
    hardware = read_document(profile_path, HardwareProfile)
    image = samples(validate_profile(hardware))[Firmware.REFERENCE]
    login = Login(schema_version="1.0", username="tester", password="testing")
    with engine.begin() as db:
        actor = sessions.create_user(db, login, "Tester", bootstrap=True)
        content = Content(db)
        draft = content.create("scenario", LAB)
        version = content.publish(draft.item_id, expected_revision=1)
        rubric = content.publish(
            content.create(
                "rubric", (EXAMPLES / "rubrics/uart_gpio_models.yaml").read_text("utf8")
            ).item_id,
            expected_revision=1,
        )
        phases = content.create("scenario", LAB + "\nsetup: [{uart.flush: {interface: USART1}}]\n")
        other_dut = content.create(
            "scenario", (EXAMPLES / "scenarios/uart_gpio_control_f411.yaml").read_text("utf8")
        )
        for item in (draft.item_id, rubric.item_id, phases.item_id, other_dut.item_id):
            db.execute(
                text("""
                INSERT INTO staff_content(item_id,lab_id,author_id,name,visibility)
                VALUES(:id,:lab,:actor,'Test','PRIVATE')
            """),
                {"id": item, "lab": lab, "actor": actor},
            )
        profile = content.publish(
            content.create("hardware_profile", profile_path.read_text("utf8")).item_id,
            expected_revision=1,
        )
        credentials = runner_store.register(
            db,
            api.Registration(
                schema_version="1.0",
                runner_version="0.1.0",
                supported_schemas=("1.0",),
                supported_protocols=("1.0",),
                token=runner_store.issue_invitation(db, bench, lab, profile.id),
            ),
        )
    auth = {"Authorization": "Bearer " + credentials.token, "X-Runner-Protocol": "1.0"}
    example = json.loads((EXAMPLES / "contracts/runner.json").read_bytes())
    heartbeat = example["heartbeat"] | {"profile": profile.reference().model_dump(mode="json")}
    checksum = hashlib.sha256(image).hexdigest()
    firmware = {"object_id": str(uuid4()), "size_bytes": len(image), "sha256": checksum}
    base = "/api/v1/staff"
    endpoint = base + f"/laboratories/{lab}/test-runs"
    k2 = "/api/v1/runner"
    with (
        TestClient(app, base_url="https://testserver") as user,
        TestClient(app, base_url="https://testserver") as runner,
    ):
        csrf = user.get(base + "/session").json()["csrf_token"]

        def headers() -> dict[str, str]:
            return {"X-CSRF-Token": csrf, "Idempotency-Key": str(uuid4())}

        csrf = user.post(base + "/session", json=login.model_dump(), headers=headers()).json()[
            "csrf_token"
        ]

        def launch(
            body: dict[str, object], key: dict[str, str] | None = None, data: bytes = image
        ) -> Response:
            return user.post(
                endpoint,
                headers=key or headers(),
                files={
                    "metadata": ("test.json", json.dumps(body), "application/json"),
                    "firmware": ("test.bin", data, "application/octet-stream"),
                },
            )

        def ready() -> None:
            assert runner.post(k2 + "/heartbeats", headers=auth, json=heartbeat).status_code == 200

        def claim() -> Response:
            return runner.post(
                k2 + "/claims", headers=auth, json=example["claim"] | {"request_id": str(uuid4())}
            )

        body: dict[str, object] = {
            "schema_version": "1.0",
            "draft_item_id": str(draft.item_id),
            "draft_revision": 1,
            "bench_id": str(bench),
            "firmware": firmware,
            "rubric_version_id": str(rubric.id),
        }
        assert launch(body, headers() | {"X-CSRF-Token": "no"}).status_code == 403
        assert launch(body | {"draft_revision": 2}).status_code == 409
        assert launch(body | {"bench_id": str(uuid4())}).status_code == 404
        assert launch(body | {"rubric_version_id": str(version.id)}).status_code == 404
        assert launch(body | {"draft_item_id": str(phases.item_id)}).status_code == 409
        assert launch(body | {"draft_item_id": str(other_dut.item_id)}).status_code == 422
        assert launch(body, data=image + b"!").status_code == 422
        assert launch(body, data=bytes(65537)).status_code == 413
        with engine.begin() as db:
            # An old registration can point to a new publication with stale YAML version.
            content = Content(db)
            content.save(profile.item_id, profile.source_yaml + "\n# v2", expected_revision=1)
            stale = content.publish(profile.item_id, expected_revision=2)
            db.execute(text("UPDATE runner_benches SET profile_id=:id"), {"id": stale.id})
        assert launch(body).json()["code"] == "profile_mismatch"
        with engine.begin() as db:
            db.execute(text("UPDATE runner_benches SET profile_id=:id"), {"id": profile.id})
        unknown = image[:-1] + bytes([image[-1] ^ 1])
        assert (
            launch(
                body | {"firmware": firmware | {"sha256": hashlib.sha256(unknown).hexdigest()}},
                data=unknown,
            ).status_code
            == 422
        )

        key = headers()
        response = launch(body, key)
        assert response.status_code == 202, response.text
        test_id = response.json()["id"]
        operation = base + "/operations/" + test_id
        path = base + "/test-runs/" + test_id
        assert user.get(operation).json()["status"] == "PENDING"
        assert user.get(path + "/score").status_code == 409
        assert user.get(path).status_code == 404
        with TestClient(app, base_url="https://testserver") as peer:
            other_login = login.model_copy(update={"username": "other"})
            with engine.begin() as db:
                sessions.create_user(db, other_login, "Other", bootstrap=True)
            peer_headers = headers() | {
                "X-CSRF-Token": peer.get(base + "/session").json()["csrf_token"]
            }
            peer_token = peer.post(
                base + "/session", json=other_login.model_dump(), headers=peer_headers
            ).json()["csrf_token"]
            assert peer.get(operation).status_code == 404
            assert peer.get(path + "/score").status_code == 404
            assert (
                peer.post(
                    endpoint,
                    headers=headers() | {"X-CSRF-Token": peer_token},
                    files={
                        "metadata": ("test.json", json.dumps(body), "application/json"),
                        "firmware": ("test.bin", image, "application/octet-stream"),
                    },
                ).status_code
                == 404
            )
        with engine.begin() as db:
            Content(db).save(draft.item_id, "invalid", expected_revision=1)
        assert launch(body, key).json() == response.json()
        assert launch(body, key, data=image + b"!").status_code == 422
        assert launch(body | {"draft_revision": 2}, key).status_code == 409
        assert launch(body | {"draft_revision": 2}).status_code == 422
        published: dict[str, object] = {
            "schema_version": "1.0",
            "scenario_version_id": str(version.id),
            "profile_version_id": str(profile.id),
            "firmware": firmware,
        }
        second = launch(published).json()["id"]
        student = Attempts(engine, LocalFiles(tmp_path)).submit(
            instance,
            meta.model_copy(
                update={
                    "firmware": meta.firmware.model_copy(
                        update={"size_bytes": len(image), "sha256": checksum}
                    )
                }
            ),
            image,
        )
        ready()
        limited = example["claim"] | {
            "request_id": str(uuid4()),
            "available_instruments": ["probe"],
        }
        assert runner.post(k2 + "/claims", headers=auth, json=limited).status_code == 204
        assignment = Assignment.model_validate(claim().json())
        assert str(assignment.run.id) == test_id
        assert (
            assignment.run.origin.type == "TEST"
            and assignment.run.origin.request_id == assignment.run.id
        )
        assert assignment.firmware.object_id != UUID(str(firmware["object_id"]))
        assert user.get(operation).json()["status"] == "RUNNING"
        assert user.get(path).json() == assignment.run.model_dump(mode="json")
        run = k2 + "/runs/" + test_id
        lease = {"schema_version": "1.0", "lease_id": str(assignment.lease.lease_id)}
        authorized = auth | {"X-Lease-ID": lease["lease_id"]}
        assert runner.get(run + "/files/scenario", headers=auth).status_code == 409
        assert runner.get(run + "/files/scenario", headers=authorized).content == LAB.encode()
        assert runner.get(run + "/files/firmware", headers=authorized).content == image
        for index, status in enumerate(("PREPARING", "EXECUTING", "UPLOADING"), 1):
            progress = lease | {"sequence": index, "status": status}
            assert runner.put(run + "/progress", headers=auth, json=progress).status_code == 204
            if index == 1:
                assert runner.post(run + "/flashing", headers=auth, json=lease).status_code == 200

        scenario = parse_scenario(LAB)
        virtual = VirtualBench(
            hardware, scenario.requirements, Simulation(firmware=Firmware.REFERENCE)
        )
        bundle = pack_report(execute(scenario, virtual, image, sha256=checksum), assignment)

        def upload(suffix: str, data: bytes, mime: str) -> Response:
            return runner.put(
                run + suffix,
                content=data,
                headers=authorized
                | {"X-Content-SHA256": hashlib.sha256(data).hexdigest(), "Content-Type": mime},
            )

        assert upload("/manifest", bundle.manifest, "application/json").status_code == 200
        for obj, data in bundle.objects.items():
            if data:
                assert (
                    upload(f"/objects/{obj}/parts/0", data, "application/octet-stream").status_code
                    == 204
                )
        completion = lease | {"manifest_sha256": hashlib.sha256(bundle.manifest).hexdigest()}
        result = runner.post(run + "/complete", headers=auth, json=completion)
        assert result.status_code == 200, result.text
        assert runner.post(run + "/complete", headers=auth, json=completion).json() == result.json()
        assert user.get(operation).json()["status"] == "SUCCEEDED"
        assert user.get(path).json()["status"] == "COMPLETED"
        preview = user.get(path + "/score")
        assert preview.status_code == 200, preview.text
        score = preview.json()
        assert score["test_id"] == test_id and score["rubric"]["id"] == str(rubric.id)
        assert score["status"] == "COMPLETED" and score["grade"]["value"] == "100.00"
        assert score["criteria"] and not any(c["visible"] for c in score["criteria"])
        assert user.get(path + "/score").json() == score
        measurement_url = path + "/measurements"
        index = user.get(measurement_url).json()
        assert index["available"] and index["test_id"] == index["run_id"] == test_id
        assert index["attempt_id"] is None and index["evaluation_id"] is None
        fragment = next(f for f in index["fragments"] if f["measurement"] == "first_on.trace")
        assert "output" in fragment["criteria_ids"]
        limits = {
            (limit["criterion_id"], limit["quantity"], limit["max_ns"])
            for f in index["fragments"]
            for limit in f["limits"]
            if limit["criterion_id"]
        }
        assert limits == {
            ("boot_time", "up_to", 10_000_000),
            ("boot_time", "up_to", 20_000_000),
            ("on_time", "full_at", 10_000_000),
            ("on_time", "zero_at", 50_000_000),
        }
        trace_url = measurement_url + "/" + fragment["id"]
        assert user.get(trace_url).json()["channels"][0]["edges"]
        assert (
            user.get(measurement_url + "/" + str(assignment.firmware.object_id)).status_code == 404
        )
        with TestClient(app, base_url="https://testserver") as stranger:
            peer_headers = headers() | {
                "X-CSRF-Token": stranger.get(base + "/session").json()["csrf_token"]
            }
            assert (
                stranger.post(
                    base + "/session", json=other_login.model_dump(), headers=peer_headers
                ).status_code
                == 200
            )
            assert stranger.get(path + "/score").status_code == 404
            assert stranger.get(measurement_url).status_code == 404
            assert stranger.get(trace_url).status_code == 404
        with engine.begin() as db:
            assert (
                accepted_bundle(db, LocalFiles(tmp_path), api.Receipt.model_validate(result.json()))
                == bundle
            )
            assert (
                db.scalar(text("SELECT count(*) FROM staff_audit WHERE action='launchTest'")) == 2
            )
            assert db.scalar(text("SELECT count(*) FROM attempts")) == 1
            assert load_attempt(db, student.id).status == "QUEUED"
            assert db.scalar(text("SELECT sum(flash_count) FROM attempts")) == 0
            assert db.scalar(text("SELECT count(*) FROM background_jobs")) == 0
            assert db.scalar(text("SELECT count(*) FROM lms_results")) == 0
        ready()
        # One competing TEST used the quota. The student wins the next claim.
        next_run = Assignment.model_validate(claim().json()).run
        assert next_run.origin.type == "STUDENT" and next_run.origin.attempt_id == student.id
        with engine.begin() as db:
            db.execute(text("UPDATE runner_runs SET expires_at=clock_timestamp()"))
            assert runner_store.expire_runs(db) == 1
        ready()
        assert claim().json()["run"]["id"] == second
        with engine.begin() as db:
            db.execute(text("UPDATE runner_runs SET expires_at=clock_timestamp()"))
            assert runner_store.expire_runs(db) == 1
        assert user.get(base + "/operations/" + second).json()["status"] == "FAILED"
        assert user.get(base + "/test-runs/" + second).json()["status"] == "EXPIRED"
        pending = launch(published).json()["id"]
        with engine.begin() as db:
            db.execute(
                text("UPDATE lab_members SET roles='{}' WHERE staff_id=:actor"), {"actor": actor}
            )
            db.execute(text("UPDATE attempts SET available_at='infinity'"))
        assert user.get(path).status_code == 404
        assert user.get(path + "/score").status_code == 404
        assert user.get(operation).status_code == 404
        assert user.get(measurement_url).status_code == 404
        assert user.get(trace_url).status_code == 404
        assert launch(body, key).status_code == 404
        ready()
        assert claim().status_code == 204
        with engine.begin() as db:
            runner_store.expire_runs(db)
            assert (
                db.scalar(text("SELECT status FROM test_requests WHERE id=:id"), {"id": pending})
                == "FAILED"
            )


def test_concurrent_queue(engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from fastapi.testclient import TestClient

    from crat_contracts import api
    from crat_contracts.staff import Login
    from crat_runner.demo import samples
    from crat_scenario.hardware import validate_profile
    from crat_server import lms_catalog, queue_tags, runner_http, runner_store, sessions
    from crat_server.main import app

    monkeypatch.setattr(runner_http, "staff_engine", lambda: engine)
    lab, instance = sessions.DEFAULT_LAB, uuid4()
    _, deliveries = _deliveries(engine, instance, lab=lab)
    (basic, _), (special, _) = deliveries
    path = EXAMPLES / "profiles/bluepill_basic.yaml"
    sample = samples(validate_profile(read_document(path, HardwareProfile)))[Firmware.REFERENCE]
    example = json.loads((EXAMPLES / "contracts/runner.json").read_bytes())
    bench1, bench2 = uuid4(), uuid4()
    credentials: dict[UUID, api.RunnerCredentials] = {}
    with engine.begin() as db:
        content = Content(db)
        profile = content.publish(
            content.create("hardware_profile", path.read_text("utf8")).item_id, expected_revision=1
        )
        actor = Principal(
            "staff",
            sessions.create_user(
                db,
                Login(schema_version="1.0", username="queue", password="private"),
                "queue",
                bootstrap=True,
            ),
        )
        for meta in (basic, special):
            lms_catalog.publish_check(db, lab, meta.check_version_id, "Lab")
        for bench in (bench1, bench2):
            token = runner_store.issue_invitation(db, bench, lab, profile.id)
            credentials[bench] = runner_store.register(
                db,
                api.Registration(
                    schema_version="1.0",
                    runner_version="0.1.0",
                    supported_schemas=("1.0",),
                    supported_protocols=("1.0",),
                    token=token,
                ),
            )
        with pytest.raises(ApiProblem):
            queue_tags.configure(db, actor, lab, "bench", uuid4(), ("rdc2",))
        queue_tags.configure(db, actor, lab, "bench", bench2, ("rdc2",))
        queue_tags.configure(db, actor, lab, "check", special.check_version_id, ("rdc2",))
        assert (
            db.scalar(text("SELECT count(*) FROM staff_audit WHERE action='configureQueueTags'"))
            == 2
        )

    def submit(meta: MoodleSubmission, student: str) -> UUID:
        image = meta.firmware.model_copy(
            update={"size_bytes": len(sample), "sha256": hashlib.sha256(sample).hexdigest()}
        )
        request = meta.model_copy(
            update={
                "firmware": image,
                "external_attempt_id": str(uuid4()),
                "student_id": student,
                "submitted_at": basic.submitted_at,
            }
        )
        return Attempts(engine, LocalFiles(tmp_path)).submit(instance, request, sample).id

    first, second, other = submit(basic, "1"), submit(basic, "1"), submit(special, "2")
    base = "/api/v1/runner"
    heartbeat = example["heartbeat"] | {"profile": profile.reference().model_dump(mode="json")}

    def headers(bench: UUID) -> dict[str, str]:
        return {"Authorization": "Bearer " + credentials[bench].token, "X-Runner-Protocol": "1.0"}

    def ready(bench: UUID) -> str:
        with TestClient(app, base_url="https://testserver") as client:
            return client.post(base + "/heartbeats", headers=headers(bench), json=heartbeat).json()[
                "action"
            ]

    assert ready(bench1) == ready(bench2) == "CONTINUE"
    claims = {bench: example["claim"] | {"request_id": str(uuid4())} for bench in credentials}

    def poll(bench: UUID) -> Assignment:
        with TestClient(app, base_url="https://testserver") as client:
            response = client.post(base + "/claims", headers=headers(bench), json=claims[bench])
            assert response.status_code == 200, response.text
            return Assignment.model_validate(response.json())

    # Both real HTTP requests have already announced themselves before either
    # transaction dispatches. No timing guesses, sleeps or heartbeat-only contenders.
    meeting = Barrier(2)
    dispatch = runner_store.Runner.claim

    def simultaneous(
        self: runner_store.Runner, body: api.Claim, *, ticket: int | None = None
    ) -> Assignment | None:
        meeting.wait(timeout=20)
        return dispatch(self, body, ticket=ticket)

    with monkeypatch.context() as guard, ThreadPoolExecutor(max_workers=2) as pool:
        guard.setattr(runner_store.Runner, "claim", simultaneous)
        expanded, ordinary = pool.map(poll, (bench2, bench1))
    assert expanded.run.origin.type == "STUDENT" and expanded.run.origin.attempt_id == other
    assert ordinary.run.origin.type == "STUDENT" and ordinary.run.origin.attempt_id == first
    assert poll(bench1).run.id == ordinary.run.id
    with engine.begin() as db:
        assert load_attempt(db, second).status == "QUEUED"
        assert db.scalar(text("SELECT count(*) FROM runner_waiters")) == 0
        assert db.scalar(text("SELECT count(*) FROM runner_runs")) == 2
        db.execute(text("UPDATE runner_runs SET expires_at=clock_timestamp()"))
        assert runner_store.expire_runs(db) == 2
        assert runner_store.expire_runs(db) == 0
        assert db.scalar(text("SELECT sum(assignment_losses) FROM attempts")) == 2
        db.execute(text("UPDATE attempts SET available_at=clock_timestamp()"))
        db.execute(text("UPDATE attempts SET status='EVALUATING' WHERE id=:id"), {"id": first})
        db.execute(text("UPDATE attempts SET status='TECHNICAL_ERROR' WHERE id=:id"), {"id": other})
    assert ready(bench1) == ready(bench2) == "CONTINUE"
    with TestClient(app, base_url="https://testserver") as client:
        waiting = example["claim"] | {"request_id": str(uuid4())}
        assert (
            client.post(base + "/claims", headers=headers(bench1), json=waiting).status_code == 204
        )
    with engine.begin() as db:
        db.execute(text("UPDATE attempts SET status='INCONCLUSIVE' WHERE id=:id"), {"id": first})
        stale = api.Claim.model_validate(example["claim"] | {"request_id": str(uuid4())})
        assert runner_store.Runner(db, credentials[bench1].runner_id).announce(stale)
        db.execute(text("UPDATE runner_waiters SET expires_at=clock_timestamp()"))

        def diagnostic() -> None:
            db.execute(
                text("""
                INSERT INTO bench_operations(id,bench_id,actor_id,action,status)
                VALUES(:id,:bench,:actor,'self_test','PENDING')
            """),
                {"id": uuid4(), "bench": bench2, "actor": actor.id},
            )

        diagnostic()
    assert ready(bench2) == "SELF_TEST"
    assert ready(bench2) == "CONTINUE"
    with engine.begin() as db:
        diagnostic()
    assert ready(bench2) == "CONTINUE"
    claims[bench2]["request_id"] = str(uuid4())
    solo = poll(bench2)
    assert solo.run.origin.type == "STUDENT" and solo.run.origin.attempt_id == second
    with engine.begin() as db:
        assert (
            db.scalar(
                text("SELECT priority_streak FROM runner_benches WHERE bench_id=:id"),
                {"id": bench2},
            )
            == 0
        )

    # A deferred self-test cannot preempt this student's execution. Race two
    # identical requests for both the renewal and flash transitions.
    run = base + "/runs/" + str(solo.run.id)
    lease = {"schema_version": "1.0", "lease_id": str(solo.lease.lease_id)}
    with TestClient(app, base_url="https://testserver") as client:
        busy = heartbeat | {"state": "BUSY", "run_id": str(solo.run.id)}
        assert (
            client.post(base + "/heartbeats", headers=headers(bench2), json=busy).json()["action"]
            == "CONTINUE"
        )
        progress = lease | {"status": "PREPARING", "sequence": 1}
        assert client.put(run + "/progress", headers=headers(bench2), json=progress).is_success

    def race(path: str, payload: dict[str, str]) -> None:
        barrier = Barrier(2)

        def repeat(_: int) -> api.Lease:
            with TestClient(app, base_url="https://testserver") as client:
                barrier.wait(timeout=20)
                response = client.post(run + path, headers=headers(bench2), json=payload)
                return api.Lease.model_validate(response.json())

        with ThreadPoolExecutor(max_workers=2) as pool:
            left, right = pool.map(repeat, (1, 2))
        assert left.lease_id == right.lease_id and left.expires_at == right.expires_at

    renewal = lease | {"request_id": str(uuid4())}
    race("/renewals", renewal)
    race("/flashing", lease)
    with engine.begin() as db:
        assert db.scalar(text("SELECT count(*) FROM runner_renewals")) == 1
        assert db.scalar(text("SELECT sum(flash_count) FROM attempts")) == 1
        db.execute(
            text("UPDATE runner_runs SET expires_at=clock_timestamp() WHERE status='FLASHING'")
        )
        assert runner_store.expire_runs(db) == 1
        assert runner_store.expire_runs(db) == 0
        assert load_attempt(db, second).status == "QUEUED"
        assert (
            db.scalar(text("SELECT assignment_losses FROM attempts WHERE id=:id"), {"id": second})
            == 0
        )
    with TestClient(app, base_url="https://testserver") as client:
        response = client.post(run + "/renewals", headers=headers(bench2), json=renewal)
        assert response.status_code == 409
    assert ready(bench2) == "SELF_TEST"


def test_live_runner_capacity(engine: Engine, monkeypatch: pytest.MonkeyPatch) -> None:
    from fastapi.testclient import TestClient

    from crat_contracts.moodle import TeacherCode
    from crat_contracts.staff import Login
    from crat_server import lms_catalog, lms_http, lms_keys, runner_http, runner_store, sessions
    from crat_server.main import app

    lab = sessions.DEFAULT_LAB
    other = uuid4()
    instance = uuid4()
    _, deliveries = _deliveries(engine, instance, lab=lab)
    meta, _ = deliveries[0]
    with engine.begin() as db:
        token = lms_keys.issue(db, instance)
        member = sessions.create_user(
            db, Login(schema_version="1.0", username="teacher", password="private-3"), "Teacher"
        )
        db.execute(
            text(
                "INSERT INTO lab_members(lab_id,staff_id,roles) "
                "VALUES(:lab,:member,ARRAY['teacher'])"
            ),
            {"lab": lab, "member": member},
        )
        db.execute(text("INSERT INTO laboratories(id,name) VALUES(:id,'Other')"), {"id": other})
        code = lms_catalog.issue_code(db, instance, member)
        link = lms_catalog.link_teacher(
            db, instance, TeacherCode(schema_version="1.0", teacher_id="12", code=code)
        )
        lms_catalog.publish_check(db, lab, meta.check_version_id, "Available")
        content = Content(db)

        def profile(name: str) -> UUID:
            draft = content.create(
                "hardware_profile", (EXAMPLES / "profiles" / (name + ".yaml")).read_text("utf8")
            )
            return content.publish(draft.item_id, expected_revision=1).id

        blue = profile("bluepill_basic")
        black = profile("blackpill_basic")
        runner_store.issue_invitation(db, uuid4(), lab, blue)
    for module in (lms_http, runner_http):
        monkeypatch.setattr(module, "staff_engine", lambda: engine)
    base = "/api/v1/runner"
    access = {
        "schema_version": "1.0",
        "teacher_id": "12",
        "link_id": str(link.id),
        "course_id": meta.course_id,
        "assignment_id": meta.assignment_id,
    }
    with TestClient(app, base_url="https://testserver") as client:

        def counts() -> tuple[int, int]:
            response = client.post(
                "/api/v1/lms/check-catalog",
                json=access,
                headers={"Authorization": "Bearer " + token},
            )
            assert response.status_code == 200
            (row,) = response.json()["items"]
            return row["compatible"], row["available"]

        def register(lab_id: UUID, profile_id: UUID) -> tuple[UUID, dict[str, str]]:
            bench = uuid4()
            with engine.begin() as db:
                invitation = runner_store.issue_invitation(db, bench, lab_id, profile_id)
            registration = {
                "schema_version": "1.0",
                "token": invitation,
                "runner_version": "0.1.0",
                "supported_schemas": ["1.0"],
                "supported_protocols": ["1.0"],
            }
            credentials = client.post(base + "/registrations", json=registration).json()
            return bench, {
                "Authorization": "Bearer " + credentials["token"],
                "X-Runner-Protocol": "1.0",
            }

        register(other, blue)
        register(lab, black)
        assert counts() == (0, 0)
        bench, auth = register(lab, blue)
        assert counts() == (1, 0)
        example = json.loads((EXAMPLES / "contracts/runner.json").read_bytes())
        url = base + "/heartbeats"
        health = example["heartbeat"]
        assert client.post(url, headers=auth, json=health).json()["action"] == "RELOAD_PROFILE"
        assert counts() == (1, 0)
        with engine.begin() as db:
            health["profile"] = Content(db).version(blue).reference().model_dump(mode="json")
        for change in ({"status": "MISSING"}, {"channels": ["BCM4"]}, {"driver": "unknown"}):
            instruments = [health["instruments"][0] | change, *health["instruments"][1:]]
            assert client.post(
                url, headers=auth, json=health | {"instruments": instruments}
            ).is_success
            assert counts() == (1, 0)
        assert client.post(url, headers=auth, json=health).is_success
        assert counts() == (1, 1)
        with engine.begin() as db:
            db.execute(
                text(
                    "UPDATE runner_benches SET heartbeat_at=clock_timestamp()-interval "
                    "'60 seconds' WHERE bench_id=:bench"
                ),
                {"bench": bench},
            )
        assert counts() == (1, 0)
        assert (
            client.post(base + "/claims", headers=auth, json=example["claim"]).json()["code"]
            == "bench_not_ready"
        )
        assert client.post(url, headers=auth, json=health).is_success
        assert counts() == (1, 1)
        with engine.begin() as db:
            runner_store.revoke(db, bench)
        assert counts() == (0, 0)


def test_live_runner_expiry_and_retries(
    engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fastapi.testclient import TestClient

    from crat_contracts.api import Registration
    from crat_runner.demo import samples
    from crat_scenario.hardware import validate_profile
    from crat_server import runner_http, runner_store
    from crat_server.main import app
    from crat_server.sessions import DEFAULT_LAB

    instance = uuid4()
    _, deliveries = _deliveries(engine, instance, lab=DEFAULT_LAB)
    meta, _ = deliveries[0]
    path = EXAMPLES / "profiles/bluepill_basic.yaml"
    image = samples(validate_profile(read_document(path, HardwareProfile)))[Firmware.REFERENCE]
    firmware = meta.firmware.model_copy(
        update={"size_bytes": len(image), "sha256": hashlib.sha256(image).hexdigest()}
    )
    attempt = Attempts(engine, LocalFiles(tmp_path)).submit(
        instance, meta.model_copy(update={"firmware": firmware}), image
    )
    bench = uuid4()
    with engine.begin() as db:
        content = Content(db)
        profile = content.publish(
            content.create("hardware_profile", path.read_text("utf8")).item_id, expected_revision=1
        )

    def provision() -> dict[str, str]:
        with engine.begin() as db:
            invitation = runner_store.issue_invitation(db, bench, DEFAULT_LAB, profile.id)
            creds = runner_store.register(
                db,
                Registration(
                    schema_version="1.0",
                    runner_version="0.1.0",
                    supported_schemas=("1.0",),
                    supported_protocols=("1.0",),
                    token=invitation,
                ),
            )
        return {"Authorization": "Bearer " + creds.token, "X-Runner-Protocol": "1.0"}

    monkeypatch.setattr(runner_http, "staff_engine", lambda: engine)
    example = json.loads((EXAMPLES / "contracts/runner.json").read_bytes())
    heartbeat = example["heartbeat"] | {"profile": profile.reference().model_dump(mode="json")}
    base = "/api/v1/runner"
    with TestClient(app, base_url="https://testserver") as client:
        auth = provision()

        def poll(number: int) -> tuple[str, dict[str, str]]:
            assert client.post(base + "/heartbeats", headers=auth, json=heartbeat).is_success
            claim = example["claim"] | {"request_id": str(uuid4())}
            assigned = Assignment.model_validate(
                client.post(base + "/claims", headers=auth, json=claim).json()
            )
            assert assigned.run.number == number
            return base + "/runs/" + str(assigned.run.id), {
                "schema_version": "1.0",
                "lease_id": str(assigned.lease.lease_id),
            }

        original, lease = poll(1)
        with engine.begin() as db:
            db.execute(text("UPDATE runner_runs SET expires_at=clock_timestamp()"))
        expired = client.post(
            original + "/renewals", headers=auth, json=lease | {"request_id": str(uuid4())}
        )
        assert expired.status_code == 409 and expired.json()["code"] == "lease_expired"
        assert client.get(original, headers=auth).json()["run"]["status"] == "EXPIRED"
        with engine.begin() as db:
            assert runner_store.expire_runs(db) == 0
            assert load_attempt(db, attempt.id).status == "QUEUED"
            assert db.scalar(text("SELECT assignment_losses FROM attempts")) == 1
            db.execute(text("UPDATE attempts SET available_at=clock_timestamp()"))
        busy, lease = poll(2)
        with engine.begin() as db:
            runner_store.revoke(db, bench)
        assert client.get(busy, headers=auth).status_code == 401
        auth = provision()
        assert client.get(busy, headers=auth).status_code == 404
        assert client.post(base + "/heartbeats", headers=auth, json=heartbeat).is_success
        assert (
            client.post(base + "/claims", headers=auth, json=example["claim"]).json()["code"]
            == "bench_busy"
        )
        with engine.begin() as db:
            db.execute(text("UPDATE runner_runs SET expires_at=clock_timestamp()"))
            assert runner_store.expire_runs(db) == 1
            db.execute(text("UPDATE attempts SET available_at=clock_timestamp()"))
        for number in range(3, 6):
            run, lease = poll(number)
            progress = lease | {"sequence": 1, "status": "PREPARING"}
            assert client.put(run + "/progress", headers=auth, json=progress).is_success
            fail = lease | {"stage": "PREPARING", "code": "INVALID_FILE"}
            for _ in range(2):
                assert (
                    client.post(run + "/failures", headers=auth, json=fail).json()["run"]["status"]
                    == "FAILED"
                )
            with engine.begin() as db:
                assert db.scalar(text("SELECT assignment_losses FROM attempts")) == number
                db.execute(text("UPDATE attempts SET available_at=clock_timestamp()"))
        with engine.begin() as db:
            assert load_attempt(db, attempt.id).status == "TECHNICAL_ERROR"
            assert db.scalar(text("SELECT flash_count FROM attempts")) == 0
            assert db.scalar(text("SELECT count(*) FROM background_jobs")) == 0
