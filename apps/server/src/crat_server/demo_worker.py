"""Opt-in K4 simulator for two known inputs. It never executes a submitted binary."""

import json
import sys
from argparse import ArgumentParser
from hashlib import sha256
from pathlib import Path
from time import sleep
from uuid import UUID

from sqlalchemy import Connection, Engine, text
from sqlalchemy.exc import OperationalError

from crat_contracts.attempts import Attempt, GradeRevision
from crat_contracts.hardware import HardwareProfile, HardwareRequirements
from crat_contracts.moodle import PublicCriterion, PublicDetail, StudentReport
from crat_runner.bench import VirtualBench
from crat_runner.demo import DEMO_LAB_ID as DEMO_LAB_ID
from crat_runner.demo import samples as samples
from crat_runner.execution import execute
from crat_runner.simulation import Firmware, Simulation
from crat_scenario import parse_scenario
from crat_scenario.check_hardware import read_document
from crat_scenario.hardware import HardwareError, check_hardware, validate_profile
from crat_scenario.image import image_error

from .analysis import Analysis, analyze
from .artifacts import BlobStore, IntegrityError, configured_files
from .attempts import load_attempt
from .content import Content
from .database import database
from .grading import Evaluation, evaluate_submission
from .lms_results import save_result


def _select(
    db: Connection, instance: UUID, profile: HardwareProfile, models: dict[str, Firmware]
) -> Attempt | None:
    # Use the immutable binding for each submission, including after a teacher rebinds.
    candidates = text("""
        SELECT a.id, r.document_jsonb
        FROM submission_inputs i
        JOIN attempts a ON a.id=i.attempt_id
        JOIN assignment_bindings b USING (instance_id,binding_id)
        JOIN published_versions c ON c.id=b.check_version_id
        JOIN published_versions r ON r.id=c.requirements_version_id
        WHERE a.status='QUEUED' AND i.instance_id=:instance AND b.lab_id=:lab
        AND r.document_jsonb->'target'->>'platform'=:platform
        AND i.metadata->'firmware'->>'sha256' = ANY(:digests)
        ORDER BY i.submitted_at, i.registration, i.attempt_id
    """).execution_options(yield_per=32)
    params = {
        "instance": instance,
        "lab": DEMO_LAB_ID,
        "platform": profile.target.platform,
        "digests": list(models),
    }
    with db.execute(candidates, params) as rows:
        for attempt_id, requirements in rows:
            try:
                check_hardware(profile, HardwareRequirements.model_validate(requirements))
            except HardwareError:
                continue
            locked = db.scalar(
                text("""
                    SELECT id FROM attempts WHERE id=:id AND status='QUEUED'
                    FOR UPDATE SKIP LOCKED
                """),
                {"id": attempt_id},
            )
            if locked is not None:
                return load_attempt(db, locked)
    return None


def public_report(
    db: Connection,
    attempt: Attempt,
    result: Evaluation,
    analysis: Analysis,
    *,
    revision: int = 1,
    unchanged: set[str] | None = None,
) -> StudentReport:
    policy = db.execute(
        text("SELECT mode, criteria, details FROM submission_policies WHERE attempt_id=:attempt"),
        {"attempt": attempt.id},
    ).one_or_none()
    mode = policy.mode if policy else "minimal"
    allowed: set[str] = set(policy.criteria) if policy and mode != "minimal" else set()
    timings: set[str] = set(policy.details) if policy and mode == "extended" else set()
    if unchanged is not None:
        allowed.intersection_update(unchanged)
    visible = [item for item in result.criteria if item.applicable and item.id in allowed]
    refs = {ref for item in visible for check in item.checks for ref in check.references}
    return StudentReport(
        schema_version="1.0",
        attempt_id=attempt.id,
        revision=revision,
        mode=mode,
        criteria=tuple(
            PublicCriterion(
                name=item.name, earned=format(item.earned, "f"), maximum=format(item.maximum, "f")
            )
            for item in visible
        ),
        details=tuple(
            PublicDetail(
                kind="timing",
                name="Время ответа UART · " + metric.id,
                value=f"{metric.elapsed_ns} нс",
            )
            for metric in analysis.metrics
            if metric.id in timings
            and "metrics." + metric.id in refs
            and metric.algorithm.function == "uart_line"
            and metric.status == "ok"
            and metric.elapsed_ns is not None
            and metric.elapsed_ns >= 0
        ),
    )


def _failed(db: Connection, attempt_id: UUID, status: str) -> dict[str, str]:
    info = {"id": str(attempt_id), "status": status}
    db.execute(text("UPDATE attempts SET status=:status WHERE id=:id"), info)
    return info


def process_one(
    engine: Engine, files: BlobStore, profile: HardwareProfile, instance: UUID, lab_id: UUID
) -> dict[str, str] | None:
    """One short local simulation per transaction. A crash releases the lock and rolls back."""
    if lab_id != DEMO_LAB_ID:
        raise ValueError("Требуется выделенная демонстрационная лаборатория")
    platform = validate_profile(profile)
    models = {sha256(image).hexdigest(): model for model, image in samples(platform).items()}
    with engine.begin() as db:
        attempt = _select(db, instance, profile, models)
        if attempt is None:
            return None
        submission = attempt.submission
        firmware = submission.firmware
        model = models[firmware.sha256]
        try:
            with files.verified(firmware) as stream:
                image = stream.read()
            if image_error(image, platform):
                raise IntegrityError("Некорректный контрольный файл")
        except (OSError, IntegrityError):
            return _failed(db, attempt.id, "TECHNICAL_ERROR")

        try:
            content = Content(db)
            check = content.check_version(submission.check_version_id)
            scenario = parse_scenario(content.version(check.scenario.id).source_yaml)
            bench = VirtualBench(profile, scenario.requirements, Simulation(firmware=model))
            journal = execute(scenario, bench, image, sha256=firmware.sha256).to_dict()
            analysis = analyze(scenario, journal)
            result = evaluate_submission(content, submission, analysis)
        except (KeyError, ValueError):
            return _failed(db, attempt.id, "CONFIGURATION_ERROR")

        db.execute(
            text("""
                INSERT INTO virtual_runs (attempt_id, model, profile, journal, analysis, evaluation)
                VALUES (:id, :model, CAST(:profile AS jsonb), CAST(:journal AS jsonb),
                        CAST(:analysis AS jsonb), CAST(:evaluation AS jsonb))
            """),
            {
                "id": attempt.id,
                "model": model.value,
                "profile": profile.model_dump_json(),
                "journal": json.dumps(journal),
                "analysis": analysis.model_dump_json(),
                "evaluation": result.model_dump_json(),
            },
        )
        if result.grade is None:
            return _failed(db, attempt.id, result.status)
        grade = GradeRevision(value=result.grade.value, scale=result.grade.scale, revision=1)
        save_result(
            db,
            attempt.id,
            grade,
            public_report(db, attempt, result, analysis),
            feedback="Демонстрационный прогон на виртуальном стенде без исполнения прошивки.",
        )
        return {"id": str(attempt.id), "status": result.status}


def main(argv: list[str] | None = None) -> None:
    parser = ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    generate = commands.add_parser("samples", help="Создать два файла только для симуляции")
    generate.add_argument("--profile", type=Path, required=True)
    generate.add_argument("--output", type=Path, required=True)
    run = commands.add_parser(
        "run", help="Обрабатывать контрольные файлы демонстрационной лаборатории"
    )
    run.add_argument("--profile", type=Path, required=True)
    run.add_argument("--instance-id", type=UUID, required=True)
    run.add_argument("--lab-id", type=UUID, required=True, choices=[DEMO_LAB_ID])
    run.add_argument("--once", action="store_true", help="Обработать не более одной попытки")
    args = parser.parse_args(argv)
    profile = read_document(args.profile, HardwareProfile)
    platform = validate_profile(profile)
    if args.command == "samples":
        args.output.mkdir(parents=True, exist_ok=True)
        for model, image in samples(platform).items():
            path = args.output / f"{model.value}.bin"
            try:
                with path.open("xb") as stream:
                    stream.write(image)
            except FileExistsError:
                if path.is_symlink() or not path.is_file() or path.read_bytes() != image:
                    parser.error(f"Файл уже существует: {path}")
            print(f"{sha256(image).hexdigest()}  {path.name}")
        return

    files = configured_files()
    engine = database()
    try:
        while True:
            try:
                event = process_one(engine, files, profile, args.instance_id, args.lab_id)
            except OperationalError:
                if args.once:
                    raise
                print("PostgreSQL недоступен, повтор через 5 с", file=sys.stderr, flush=True)
                sleep(5)
                continue
            if event or args.once:
                print(json.dumps(event), flush=True)
            if args.once:
                return
            if event is None:
                sleep(2)
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
