"""K5. Read accepted, authorized evidence for a submission or the caller's own TEST."""

from dataclasses import dataclass
from hashlib import sha256
from typing import Annotated, Any
from uuid import UUID, uuid5

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy import Connection, text

from crat_contracts import api, staff
from crat_contracts.bundle import report_digest
from crat_contracts.rest import API_PREFIX, ErrorResponse
from crat_scenario import ParsedScenario, parse_scenario

from . import staff_access as access
from . import staff_journal, staff_trials
from .analysis import Analysis, analyze, metric_plans
from .analysis.bundle import restore_physical_report, restore_report
from .analysis.journal import Journal
from .artifacts import IntegrityError, configured_files
from .attempts import load_attempt
from .authorization import Principal
from .content import Content
from .documents import Rubric, validate_document
from .measurements import Fragment, Window, fragments
from .pagination import Pagination
from .rest import ApiProblem
from .retention import Owner
from .runner_results import accepted_bundle
from .saved_source import saved_source
from .trial_queue import scenario_source

router = APIRouter(
    prefix=API_PREFIX + "/staff",
    dependencies=[Depends(access.private_response)],
    responses={422: {"model": ErrorResponse}},
)


@dataclass(frozen=True)
class Source:
    run: UUID
    evaluation: UUID | None
    attempt: UUID | None
    rubric: UUID | None
    scenario_sha256: str

    def _network(self, db: Connection) -> tuple[ParsedScenario, dict[str, Any]]:
        row = db.execute(
            text("""
            SELECT assignment,receipt,protocol_version,mode FROM runner_runs
            WHERE id=:run AND status='COMPLETED'
              AND (attempt_id=:attempt OR test_id=:test)
        """),
            {
                "run": self.run,
                "attempt": self.attempt,
                "test": self.run if self.attempt is None else None,
            },
        ).one_or_none()
        if not row:
            raise ValueError("No accepted receipt")
        assignment = api.Assignment.model_validate(row.assignment)
        receipt = api.Receipt.model_validate(row.receipt)
        if assignment.run.id != self.run or receipt.run_id != self.run:
            raise ValueError("Mismatched receipt")
        origin = assignment.run.origin
        if self.attempt is not None:
            submission = load_attempt(db, self.attempt).submission
            if (
                origin.type != "STUDENT"
                or origin.attempt_id != self.attempt
                or assignment.firmware.sha256 != submission.firmware.sha256
            ):
                raise ValueError("Mismatched submission")
        elif origin.type != "TEST" or origin.request_id != self.run:
            raise ValueError("Mismatched TEST")
        bundle = accepted_bundle(db, configured_files(), receipt)
        lab = parse_scenario(scenario_source(db, assignment))
        profile = Content(db).version(assignment.profile.id).source_yaml.encode()
        if row.mode == "physical" and self.attempt is not None:
            return lab, restore_physical_report(
                bundle, assignment, lab, profile, manifest_sha256=receipt.manifest_sha256
            )
        if row.mode != "virtual" or (self.attempt is not None and self.evaluation is None):
            raise ValueError("Unexpected evidence source")
        return lab, restore_report(
            bundle, assignment, receipt, lab, profile, protocol_version=row.protocol_version
        )

    def _evidence(self, db: Connection) -> tuple[ParsedScenario, dict[str, Any], Analysis | None]:
        if self.attempt is None:
            lab, raw = self._network(db)
            try:
                analysis = analyze(lab, raw)
            except ValueError:
                # TEST can be used before a scenario has supported metrics.
                return lab, raw, None
            return lab, raw, analysis
        if self.evaluation is None:
            # Accepted physical measurements are useful even without a grade.
            lab, raw = self._network(db)
            return lab, raw, None
        attempt = load_attempt(db, self.attempt)
        run, analysis, _ = saved_source(db, attempt)
        if run:
            if run != self.run:
                raise ValueError("Wrong evaluation run")
            lab, raw = self._network(db)
        else:
            content = Content(db)
            check = content.check_version(attempt.submission.check_version_id)
            lab = parse_scenario(content.version(check.scenario.id).source_yaml)
            raw = db.execute(
                text("SELECT journal FROM virtual_runs WHERE attempt_id=:id"), {"id": self.attempt}
            ).scalar_one()
        if report_digest(raw) != analysis.run_sha256:
            raise ValueError("Journal checksum mismatch")
        return lab, raw, analysis

    def read(self, db: Connection) -> tuple[staff.MeasurementIndex, dict[UUID, Fragment]]:
        owner = Owner(self.attempt or self.run, self.attempt is None)
        owner.lock(db, write=False)
        expired = db.scalar(
            text(f"""
            SELECT 1 FROM retention_events WHERE {owner.reference}=:id AND run_id=:run
                AND kind='measurements'
        """),
            {"id": owner.id, "run": self.run},
        )
        reason = None
        by_id: dict[UUID, Fragment] = {}
        try:
            if expired:
                raise ValueError("Expired")
            lab, raw, analysis = self._evidence(db)
            journal = Journal.model_validate(raw)
            if self.scenario_sha256 != journal.scenario_sha256 or (
                self.scenario_sha256 != sha256(lab.source.text.encode()).hexdigest()
            ):
                raise ValueError("Wrong source")
            rubric = None
            if self.rubric:
                rubric = validate_document("rubric", Content(db).version(self.rubric).source_yaml)
                if not isinstance(rubric, Rubric):
                    raise ValueError("Wrong rubric")
            plans = metric_plans(lab) if analysis else []
            by_id = {
                f.info.id: f
                for f in fragments(self.run, self.evaluation, journal, analysis, plans, rubric)
            }
            if not by_id:
                reason = "Нет сохранённых измерений GPIO или UART"
        except (OSError, ValueError, IntegrityError, KeyError, OverflowError, ApiProblem):
            reason = "Сохранённые измерения недоступны или не прошли проверку"
            if expired:
                reason = (
                    "Срок хранения исходных измерений истёк. Анализ сигналов и экспорт недоступны."
                )
                if self.evaluation:
                    reason += " Сохранённые метрики остаются в отчёте."
        index = staff.MeasurementIndex(
            schema_version="1.0",
            attempt_id=self.attempt,
            test_id=None if self.attempt else self.run,
            run_id=self.run,
            evaluation_id=self.evaluation,
            scenario_sha256=self.scenario_sha256,
            available=bool(by_id),
            reason=reason,
            fragments=tuple(f.info for f in by_id.values()),
        )
        return index, by_id


def _selection(
    db: Connection, actor: Principal, key: UUID
) -> tuple[staff.AttemptEvidence, UUID | None]:
    access.require(db, actor, staff_journal.scope(db, actor, key), "read_attempts")
    Owner(key, False).lock(db, write=False)
    attempt = load_attempt(db, key)
    runs: list[staff.EvidenceRun] = []
    selected: UUID | None = None
    evaluation: UUID | None = None
    rubric: UUID | None = None
    for r in db.execute(
        text("""
            SELECT id,mode,runner_version,assignment->'profile' AS profile,receipt
            FROM runner_runs WHERE attempt_id=:key ORDER BY number
        """),
        {"key": key},
    ):
        receipt = api.Receipt.model_validate(r.receipt) if r.receipt else None
        if receipt and receipt.run_id != r.id:
            raise ApiProblem(404, "not_found")
        runs.append(
            staff.EvidenceRun(
                run_id=r.id,
                mode=r.mode,
                runner_version=r.runner_version,
                profile=r.profile,
                manifest_sha256=receipt.manifest_sha256 if receipt else None,
                accepted_at=receipt.accepted_at if receipt else None,
            )
        )
        if receipt and r.mode == "physical":
            selected = r.id
    if attempt.grade:
        row = staff_journal.report_state(db, key)
        selected = row["run_id"]
        evaluation = row["evaluation_id"] or uuid5(key, "virtual-evaluation")
        rubric = (
            row["rubric_id"]
            or Content(db).check_version(attempt.submission.check_version_id).rubric.id
        )
        if not selected:
            selected = uuid5(key, "virtual-run")
            runs.append(
                staff.EvidenceRun(
                    run_id=selected,
                    mode="demo",
                    profile=None,
                    runner_version=None,
                    manifest_sha256=None,
                    accepted_at=None,
                )
            )
        elif not any(r.run_id == selected and r.accepted_at for r in runs):
            raise ApiProblem(404, "not_found")
    return staff.AttemptEvidence(
        schema_version="1.0",
        attempt_id=key,
        run_id=selected,
        evaluation_id=evaluation,
        runs=tuple(runs),
    ), rubric


@router.get("/attempts/{id}/evidence", operation_id="getAttemptEvidence")
def attempt_evidence(request: Request, id: UUID) -> staff.AttemptEvidence:
    with access.staff_engine().begin() as db:
        return _selection(db, access.teacher(request, db), id)[0]


def _attempt(db: Connection, actor: Principal, key: UUID) -> Source:
    evidence, rubric = _selection(db, actor, key)
    if evidence.run_id is None:
        raise ApiProblem(404, "not_found")
    check = Content(db).check_version(load_attempt(db, key).submission.check_version_id)
    return Source(evidence.run_id, evidence.evaluation_id, key, rubric, check.scenario.sha256)


def _test(db: Connection, actor: Principal, key: UUID) -> Source:
    operation = staff_trials.operation(db, actor, key)
    if not operation or operation.status != "SUCCEEDED":
        raise ApiProblem(404, "not_found")
    row = db.execute(
        text("""
        SELECT rubric_id,scenario_ref->>'sha256' AS digest FROM test_requests WHERE id=:id
    """),
        {"id": key},
    ).one()
    return Source(key, None, None, row.rubric_id, row.digest)


def _page(
    request: Request, key: UUID, fragment: UUID, query: Window, *, test: bool
) -> staff.MeasurementPage:
    with access.staff_engine().begin() as db:
        actor = access.teacher(request, db)
        source = (_test if test else _attempt)(db, actor, key)
        index, by_id = source.read(db)
        if fragment not in by_id:
            raise ApiProblem(404, "not_found")
        pagination = Pagination(
            access.cursor_secret(),
            actor,
            "measurements",
            {
                "fragment": str(fragment),
                "id": str(key),
                "test": str(test),
                "from_ns": str(query.from_ns),
                "to_ns": str(query.to_ns),
            },
        )
        return by_id[fragment].page(index, query, pagination)


@router.get("/attempts/{id}/measurements", operation_id="getAttemptMeasurements")
def attempt_index(request: Request, id: UUID) -> staff.MeasurementIndex:
    with access.staff_engine().begin() as db:
        return _attempt(db, access.teacher(request, db), id).read(db)[0]


@router.get("/test-runs/{id}/measurements", operation_id="getTestMeasurements")
def test_index(request: Request, id: UUID) -> staff.MeasurementIndex:
    with access.staff_engine().begin() as db:
        return _test(db, access.teacher(request, db), id).read(db)[0]


@router.get("/attempts/{id}/measurements/{fragment}", operation_id="getMeasurementFragment")
def attempt_fragment(
    request: Request, id: UUID, fragment: UUID, query: Annotated[Window, Query()]
) -> staff.MeasurementPage:
    return _page(request, id, fragment, query, test=False)


@router.get("/test-runs/{id}/measurements/{fragment}", operation_id="getTestMeasurementFragment")
def test_fragment(
    request: Request, id: UUID, fragment: UUID, query: Annotated[Window, Query()]
) -> staff.MeasurementPage:
    return _page(request, id, fragment, query, test=True)
