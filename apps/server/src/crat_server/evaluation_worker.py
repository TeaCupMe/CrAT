"""S6: evaluate accepted K3 results and recover lost work without another flash."""

import argparse
import time
from hashlib import sha256
from uuid import uuid4

from sqlalchemy import Connection, Engine, text
from sqlalchemy.exc import OperationalError

from crat_contracts.api import Assignment
from crat_contracts.attempts import Attempt, GradeRevision
from crat_contracts.hardware import HardwareProfile
from crat_contracts.jobs import JobError, JobSnapshot, PrimaryEvaluation
from crat_runner.demo import samples
from crat_scenario import parse_scenario
from crat_scenario.hardware import validate_profile

from . import pa1, recalculation_worker, retention_worker
from .analysis import Analysis
from .analysis.bundle import analyze_bundle, restore_physical_report
from .analysis.pa1_functional import analyze_pa1
from .artifacts import BlobStore, configured_files
from .attempts import load_attempt
from .content import Content
from .database import database
from .demo_worker import public_report
from .grading import SUPPORTED_ENGINES, Evaluation, evaluate_submission
from .jobs import Jobs, LeaseLost
from .lms_results import save_result
from .queue_monitor import observe
from .rest import ApiProblem
from .runner_results import accepted_bundle
from .runner_store import expire_runs


def _terminal(db: Connection, job: JobSnapshot) -> None:
    payload = job.request.payload
    if not isinstance(payload, PrimaryEvaluation):
        raise ValueError("Wrong queue")
    db.execute(
        text("""
        UPDATE attempts SET status='TECHNICAL_ERROR',feedback=:message
        WHERE id=:attempt AND status='EVALUATING' AND grade IS NULL
    """),
        {"attempt": payload.attempt_id, "message": "Техническая ошибка обработки без оценки."},
    )


def _compute(
    engine: Engine, files: BlobStore, payload: PrimaryEvaluation
) -> tuple[Attempt, Analysis, Evaluation]:
    if payload.engine_version not in SUPPORTED_ENGINES:
        raise ValueError("This worker cannot process the pinned engine version")
    receipt = payload.receipt
    with engine.connect() as db:
        params = {"run": receipt.run_id, "attempt": payload.attempt_id}
        wire, protocol, mode = db.execute(
            text("""
            SELECT assignment,protocol_version,mode FROM runner_runs
            WHERE id=:run AND attempt_id=:attempt AND status='COMPLETED'
        """),
            params,
        ).one()
        assignment = Assignment.model_validate(wire)
        attempt = load_attempt(db, payload.attempt_id)
        content = Content(db)
        check = content.check_version(payload.check_version_id)
        profile = content.version(assignment.profile.id)
        platform = validate_profile(HardwareProfile.model_validate(profile.document_jsonb))
        if mode == "physical":
            if (
                not pa1.pinned(db, check.id, profile.id)
                or assignment.firmware.size_bytes != pa1.SIZE
                or protocol != "1.1"
            ):
                raise ValueError("Unapproved hardware assignment")
            allowed = {pa1.IMAGE}
        else:
            allowed = {sha256(image).hexdigest() for image in samples(platform).values()}
        if (
            attempt.submission.check_version_id != check.id
            or attempt.status != "EVALUATING"
            or assignment.run.origin.type != "STUDENT"
            or assignment.run.origin.attempt_id != attempt.id
            or assignment.scenario != check.scenario
            or assignment.firmware != attempt.submission.firmware
            or assignment.firmware.sha256 not in allowed
            or assignment.profile != profile.reference()
        ):
            raise ValueError("Inconsistent assignment or submission")
        source = content.version(check.scenario.id).source_yaml
        bundle = accepted_bundle(db, files, receipt)
    if mode == "physical":
        lab = parse_scenario(source)
        restored = restore_physical_report(
            bundle,
            assignment,
            lab,
            profile.source_yaml.encode(),
            manifest_sha256=receipt.manifest_sha256,
        )
        analysis = analyze_pa1(lab, restored)
    else:
        analysis = analyze_bundle(
            bundle,
            assignment,
            receipt,
            parse_scenario(source),
            profile.source_yaml.encode(),
            protocol_version=protocol,
        )
    with engine.connect() as db:
        result = evaluate_submission(
            Content(db), attempt.submission, analysis, engine_version=payload.engine_version
        )
    return attempt, analysis, result


def _persist(
    db: Connection, job: JobSnapshot, attempt: Attempt, analysis: Analysis, result: Evaluation
) -> None:
    payload = job.request.payload
    if not isinstance(payload, PrimaryEvaluation) or payload.attempt_id != attempt.id:
        raise ValueError("Different attempt")
    status = db.scalar(
        text("SELECT status FROM attempts WHERE id=:id FOR UPDATE"), {"id": attempt.id}
    )
    if status != "EVALUATING":
        raise ValueError("Attempt already closed")
    db.execute(
        text("""
        INSERT INTO evaluations(id,attempt_id,run_id,job_id,revision,analysis,evaluation)
        SELECT :id,:attempt,:run,:job,coalesce(max(revision),0)+1,CAST(:analysis AS jsonb),
               CAST(:result AS jsonb)
        FROM evaluations WHERE attempt_id=:attempt
        """),
        {
            "id": uuid4(),
            "attempt": attempt.id,
            "run": payload.receipt.run_id,
            "job": job.id,
            "analysis": analysis.model_dump_json(),
            "result": result.model_dump_json(),
        },
    )
    physical = (
        db.scalar(text("SELECT mode FROM runner_runs WHERE id=:id"), {"id": payload.receipt.run_id})
        == "physical"
    )
    if result.grade is None:
        db.execute(
            text("UPDATE attempts SET status=:status,feedback=:feedback WHERE id=:id"),
            {
                "status": result.status,
                "id": attempt.id,
                "feedback": "Неполные измерения PA1. Оценка не выставлена." if physical else None,
            },
        )
        return
    save_result(
        db,
        attempt.id,
        GradeRevision(value=result.grade.value, scale=result.grade.scale, revision=1),
        public_report(db, attempt, result, analysis),
        feedback=(
            "Физический запуск BlackPill. Проверены ответы USART1 и переходы PA1. "
            "Временные метки хоста не калиброваны. Точность по времени не оценивалась."
        )
        if physical
        else "Расчёт по измерениям виртуального раннера. Прошивка не исполнялась.",
    )


def process_one(engine: Engine, files: BlobStore) -> JobSnapshot | None:
    with engine.begin() as db:
        job = Jobs(db).claim(uuid4(), kind="evaluate")
    if job is None:
        return recalculation_worker.process_one(engine) or retention_worker.process_one(
            engine, files
        )
    payload = job.request.payload
    if not job.token or not isinstance(payload, PrimaryEvaluation):
        raise ValueError("Missing evaluation lease")
    error: JobError
    try:
        attempt, analysis, result = _compute(engine, files, payload)
        with engine.begin() as db:
            return Jobs(db).complete(
                job.id,
                job.token,
                lambda conn, locked: _persist(conn, locked, attempt, analysis, result),
            )
    except OSError:
        error = "storage_unavailable"
    except (ApiProblem, KeyError, ValueError, OverflowError):
        error = "invalid_input"
    with engine.begin() as db:
        return Jobs(db).fail(job.id, job.token, error, _terminal)


def sweep(engine: Engine) -> int:
    with engine.begin() as db:
        count = expire_runs(db)
        retention_worker.schedule(db)
    for _ in range(100):
        with engine.begin() as db:
            if not Jobs(db).recover_one(_terminal, kind="evaluate"):
                break
            count += 1
    for kind in ("preview", "confirm"):
        for _ in range(100):
            with engine.begin() as db:
                if not Jobs(db).recover_one(recalculation_worker.terminal, kind=kind):
                    break
                count += 1
    for _ in range(100):
        with engine.begin() as db:
            if not Jobs(db).recover_one(lambda _db, _job: None, kind="cleanup"):
                break
            count += 1
    observe(engine)
    return count


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("role", choices=("worker", "scheduler"))
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()
    engine = database()
    files = configured_files() if args.role == "worker" else None
    while True:
        try:
            if files is None:
                count = sweep(engine)
                if count:
                    print(f"Recovered {count} jobs or runs", flush=True)
            else:
                job = process_one(engine, files)
                if job:
                    print(job.id, job.status, job.last_error or "", flush=True)
                    if not args.once:
                        if isinstance(job.request.payload, PrimaryEvaluation):
                            recalculation_worker.process_one(engine)
                        retention_worker.process_one(engine, files)
                        continue
        except (LeaseLost, OperationalError):
            if args.once:
                raise
            print("Database or ownership unavailable, retrying", flush=True)
        if args.once:
            return
        time.sleep(2 if files else 5)


if __name__ == "__main__":
    main()
