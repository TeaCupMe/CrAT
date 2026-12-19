"""Read one verified source for recalculation or a scale conversion."""

from uuid import UUID

from sqlalchemy import Connection, text

from crat_contracts.attempts import Attempt

from .analysis import Analysis
from .content import Content
from .grading import Evaluation, analysis_digest


def saved_source(db: Connection, attempt: Attempt) -> tuple[UUID | None, Analysis, Evaluation]:
    sources = db.execute(
        text("""
        SELECT run_id,analysis,evaluation FROM evaluations
        WHERE attempt_id=:id ORDER BY revision DESC LIMIT 1 FOR SHARE
    """),
        {"id": attempt.id},
    ).all()
    sources = [
        *sources,
        *db.execute(
            text("""
        SELECT NULL::uuid AS run_id,analysis,evaluation FROM virtual_runs
        WHERE attempt_id=:id FOR SHARE
    """),
            {"id": attempt.id},
        ),
    ]
    if len(sources) != 1:
        raise ValueError("Missing or ambiguous measurement set")
    source = sources[0]
    analysis = Analysis.model_validate(source.analysis)
    original = Evaluation.model_validate(source.evaluation)
    check = Content(db).check_version(attempt.submission.check_version_id)
    if (
        original.status != "COMPLETED"
        or original.inputs.check != check
        or original.inputs.analysis_sha256 != analysis_digest(analysis)
        or attempt.submission.firmware.sha256 != analysis.image_sha256
        or check.scenario.sha256 != analysis.scenario_sha256
    ):
        raise ValueError("Invalid evaluation source")
    return source.run_id, analysis, original
