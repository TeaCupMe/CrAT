"""K6 recalculation from a single saved analysis, with atomic K4 approval."""

from typing import Literal
from uuid import UUID, uuid4

from sqlalchemy import Connection, Engine, RowMapping, text

from crat_contracts.attempts import Attempt, Grade, GradeRevision
from crat_contracts.jobs import JobError, JobSnapshot, StaffOperation
from crat_contracts.staff import PreviewRow

from . import recalculations as rec
from . import staff_access as access
from .analysis import Analysis
from .attempts import load_attempt
from .authorization import Principal
from .content import Content, Version
from .demo_worker import public_report
from .documents import Rubric
from .grading import Evaluation, evaluate
from .jobs import Jobs
from .lms_results import save_result
from .rest import ApiProblem


def _source(db: Connection, attempt: Attempt) -> tuple[UUID | None, Analysis, Evaluation]:
    sources = db.execute(
        text("""
        SELECT run_id,analysis,evaluation FROM evaluations
        WHERE attempt_id=:id AND revision=1
        UNION ALL
        SELECT NULL,analysis,evaluation FROM virtual_runs WHERE attempt_id=:id
    """),
        {"id": attempt.id},
    ).all()
    if len(sources) != 1:
        raise ValueError("Missing or ambiguous measurement set")
    source = sources[0]
    analysis = Analysis.model_validate(source.analysis)
    original = Evaluation.model_validate(source.evaluation)
    check = Content(db).check_version(attempt.submission.check_version_id)
    if (
        original.status != "COMPLETED"
        or original.inputs.check != check
        or attempt.submission.firmware.sha256 != analysis.image_sha256
        or check.scenario.sha256 != analysis.scenario_sha256
    ):
        raise ValueError("Invalid evaluation source")
    return source.run_id, analysis, original


def _calculate(
    db: Connection, attempt: Attempt, rubric: Version, engine_version: str
) -> tuple[UUID | None, Evaluation]:
    run, analysis, original = _source(db, attempt)
    # The pinned check still refers to the original rubric. Store the selected publication
    # on the operation instead of inventing a new check with the old check's identity.
    result = evaluate(
        analysis, rubric.source_yaml, scale=attempt.submission.scale, engine_version=engine_version
    )
    if (
        not result.grade
        or result.status != "COMPLETED"
        or result.inputs.analysis_sha256 != original.inputs.analysis_sha256
        or result.inputs.algorithms != original.inputs.algorithms
        or result.inputs.rubric_sha256 != rubric.sha256
    ):
        raise ValueError("Insufficient matching data")
    return run, result


def _preview(db: Connection, op: RowMapping, rubric: Version) -> None:
    attempts = tuple(op["attempt_ids"])
    states = rec.lock_grades(db, attempts, write=False)
    for id in attempts:
        state = states[id]
        grade = GradeRevision.model_validate(state["grade"]) if state["grade"] else None
        excluded: Literal["manual_override", "insufficient_data"] | None = None
        run = None
        result = None
        if state["manual"]:
            excluded = "manual_override"
        elif not grade or state["status"] != "COMPLETED":
            excluded = "insufficient_data"
        else:
            try:
                run, result = _calculate(db, load_attempt(db, id), rubric, op["engine_version"])
            except (ValueError, KeyError, OverflowError):
                excluded = "insufficient_data"
        row = PreviewRow(
            attempt_id=id,
            expected_revision=grade.revision if grade else 0,
            previous=Grade(value=grade.value, scale=grade.scale) if grade else None,
            proposed=result.grade if result else None,
            evaluation_id=uuid4() if result else None,
            excluded=excluded,
        )
        db.execute(
            text("""
            INSERT INTO recalculation_rows
                (operation_id,attempt_id,proposal,evaluation_id,evaluation,run_id)
            VALUES(:operation,:id,CAST(:proposal AS jsonb),:evaluation_id,
                   CAST(:evaluation AS jsonb),:run)
        """),
            {
                "operation": op["id"],
                "id": id,
                "proposal": row.model_dump_json(),
                "evaluation_id": row.evaluation_id,
                "evaluation": result.model_dump_json() if result else None,
                "run": run,
            },
        )


def _unchanged(before: Version, after: Version) -> set[str]:
    old = Rubric.model_validate(before.document_jsonb)
    new = Rubric.model_validate(after.document_jsonb)
    if old.gate != new.gate:
        return set()
    criteria = {c.id: c for c in old.criteria}
    return {c.id for c in new.criteria if c == criteria.get(c.id)}


def _confirm(db: Connection, actor: Principal, op: RowMapping, rubric: Version, lab: UUID) -> None:
    rows = rec.selection(db, op["preview_id"], tuple(op["selected"]))
    if tuple(r["attempt_id"] for r in rows) != tuple(op["attempt_ids"]):
        raise ApiProblem(409, "revision_conflict")
    rec.validate_selection(db, rows)
    content = Content(db)
    for row in rows:
        attempt = load_attempt(db, row["attempt_id"])
        run, analysis, original = _source(db, attempt)
        result = Evaluation.model_validate(row["evaluation"])
        proposal = PreviewRow.model_validate(row["proposal"])
        if (
            run != row["run_id"]
            or not result.grade
            or result.grade != proposal.proposed
            or result.inputs.analysis_sha256 != original.inputs.analysis_sha256
            or result.inputs.rubric_sha256 != rubric.sha256
        ):
            raise ApiProblem(409, "revision_conflict")
        check = content.check_version(attempt.submission.check_version_id)
        unchanged = _unchanged(content.version(check.rubric.id), rubric)
        grade = GradeRevision(
            revision=proposal.expected_revision + 1,
            value=result.grade.value,
            scale=result.grade.scale,
        )
        report = public_report(
            db, attempt, result, analysis, revision=grade.revision, unchanged=unchanged
        )
        save_result(db, attempt.id, grade, report, "Оценка пересчитана по сохранённым измерениям.")
        db.execute(
            text("""
            INSERT INTO confirmed_recalculations(operation_id,attempt_id,revision,evaluation_id)
            VALUES (:operation,:id,:revision,:evaluation)
        """),
            {
                "operation": op["id"],
                "id": attempt.id,
                "revision": grade.revision,
                "evaluation": proposal.evaluation_id,
            },
        )
        access.audit(
            db, actor, lab, "recalculatedGrade", attempt.id, f"{op['id']} v{grade.revision}"
        )


def _apply(db: Connection, job: JobSnapshot) -> None:
    payload = job.request.payload
    if not isinstance(payload, StaffOperation):
        raise ValueError("Wrong job kind")
    op = (
        db.execute(
            text("""
        SELECT * FROM staff_recalculations WHERE id=:id AND job_id=:job
    """),
            {"id": payload.operation_id, "job": job.id},
        )
        .mappings()
        .one_or_none()
    )
    if not op or (payload.kind == "preview") != (op["preview_id"] is None):
        raise ValueError("Operation unavailable")
    actor = Principal("staff", op["actor_id"])
    args = (db, actor, tuple(op["attempt_ids"]), op["rubric_id"])
    lab = rec.authorize(*args)
    rubric = Content(db).version(op["rubric_id"])
    if payload.kind == "preview":
        _preview(db, op, rubric)
    else:
        _confirm(db, actor, op, rubric, lab)
    # Access can expire during a large batch. Discard all changes in that case.
    rec.authorize(*args)


def terminal(db: Connection, job: JobSnapshot) -> None:
    # The operation reads the terminal status from K6. No grade changes on failure.
    pass


def process_one(engine: Engine) -> JobSnapshot | None:
    with engine.begin() as db:
        jobs = Jobs(db)
        job = jobs.claim(uuid4(), kind="confirm", seconds=180) or jobs.claim(
            uuid4(), kind="preview", seconds=180
        )
    if not job or not job.token:
        return None
    error: JobError
    try:
        with engine.begin() as db:
            return Jobs(db).complete(job.id, job.token, _apply)
    except ApiProblem as exc:
        error = "forbidden" if exc.status_code in (403, 404) else "revision_conflict"
    except (ValueError, KeyError, OverflowError):
        error = "invalid_input"
    with engine.begin() as db:
        return Jobs(db).fail(job.id, job.token, error, terminal)
