"""K5. Read only the journal selected by a staff report or the caller's own TEST."""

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
from .analysis.bundle import restore_report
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
            SELECT assignment,receipt,protocol_version FROM runner_runs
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
        bundle = accepted_bundle(db, configured_files(), receipt)
        lab = parse_scenario(scenario_source(db, assignment))
        profile = Content(db).version(assignment.profile.id).source_yaml.encode()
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
                if self.attempt:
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


def _attempt(db: Connection, actor: Principal, key: UUID) -> Source:
    access.require(db, actor, staff_journal.scope(db, actor, key), "read_attempts")
    row = staff_journal.report_state(db, key)
    check = Content(db).check_version(load_attempt(db, key).submission.check_version_id)
    return Source(
        row["run_id"] or uuid5(key, "virtual-run"),
        row["evaluation_id"] or uuid5(key, "virtual-evaluation"),
        key,
        row["rubric_id"] or check.rubric.id,
        check.scenario.sha256,
    )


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
