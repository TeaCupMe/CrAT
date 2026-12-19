"""U4 preserves phase addresses and distinguishes series from individual readings."""

from hashlib import sha256
from pathlib import Path
from uuid import uuid4

import pytest
from tests.integration.test_bundle import PROFILE, phase_case, timed_send, transfer

from crat_contracts.bundle import PHASES
from crat_contracts.hardware import HardwareProfile
from crat_contracts.staff import MeasurementIndex
from crat_runner.bench import VirtualBench
from crat_runner.bundle import pack_report
from crat_runner.execution import execute
from crat_scenario import parse_scenario
from crat_scenario.check_hardware import read_document
from crat_server.analysis import analyze, metric_plans
from crat_server.analysis.bundle import restore_report
from crat_server.analysis.journal import Journal
from crat_server.authorization import Principal
from crat_server.documents import Rubric, validate_document
from crat_server.measurements import Window, fragments
from crat_server.pagination import Pagination

EXAMPLES = Path(__file__).resolve().parents[2] / "examples"


@pytest.mark.parametrize(("deadline", "sent"), [(1, ()), (86_806, ("4f",))])
def test_tx_timeout_exposes_only_actual_bytes(deadline: int, sent: tuple[str, ...]) -> None:
    job, lab, report = timed_send(deadline)
    bundle, receipt = transfer(pack_report(report, job), job)
    journal = Journal.model_validate(restore_report(bundle, job, receipt, lab, PROFILE))
    (row,) = fragments(job.run.id, None, journal, None, metric_plans(lab), None)
    assert row.info.measurement == "command" and row.info.channels == ("USART1",)
    index = MeasurementIndex(
        schema_version="1.0",
        attempt_id=None,
        test_id=job.run.id,
        run_id=job.run.id,
        evaluation_id=None,
        scenario_sha256=journal.scenario_sha256,
        available=True,
        reason=None,
        fragments=(row.info,),
    )
    page = row.page(index, Window(), Pagination(b"test", Principal("staff", uuid4()), "test", {}))
    assert tuple(e.hex for e in page.uart) == sent and all(e.direction == "tx" for e in page.uart)
    if not sent:
        journal.steps[1].status = "completed"
        with pytest.raises(ValueError):
            list(fragments(job.run.id, None, journal, None, metric_plans(lab), None))


def test_phase_addresses_do_not_steal_metrics() -> None:
    lab, job, report = phase_case()
    data = report.to_dict()
    reply = next(s for s in data["steps"] if s["measurement"] == "boot.reply")
    data["steps"].append(dict(reply, phase="test.teardown"))
    journal = Journal.model_validate(data)
    rows = [
        f.info
        for f in fragments(job.run.id, None, journal, analyze(lab, data), metric_plans(lab), None)
    ]
    phases = [f for f in rows if f.measurement.startswith("@phase/")]
    assert len(phases) == sum(1 for s in journal.steps if s.phase in PHASES and s.reading)
    assert all(not f.metrics and f.iteration == 1 for f in phases)
    measurements = [f for f in rows if f.measurement == "boot.reply"]
    assert len(measurements) == 1 and measurements[0].metrics[0].id == "boot_reply"


def test_aggregate_belongs_to_repeated_source() -> None:
    lab = parse_scenario((EXAMPLES / "scenarios/gpio_events.yaml").read_text("utf8"))
    hardware = read_document(EXAMPLES / "profiles/bluepill_basic.yaml", HardwareProfile)
    report = execute(
        lab,
        VirtualBench(hardware, lab.requirements),
        b"sample",
        sha256=sha256(b"sample").hexdigest(),
    )
    data = report.to_dict()
    rubric = validate_document(
        "rubric", (EXAMPLES / "rubrics/gpio_event_fraction.yaml").read_text("utf8")
    )
    assert isinstance(rubric, Rubric)
    rows = [
        f.info
        for f in fragments(
            uuid4(),
            None,
            Journal.model_validate(data),
            analyze(lab, data),
            metric_plans(lab),
            rubric,
        )
    ]
    assert [f.iteration for f in rows] == [1, 2, 3]
    for row in rows:
        assert row.criteria_ids == ("detected",)
        event, summary = row.metrics
        assert event.id == "received" and event.value is False
        assert summary.id == "fraction" and summary.value == "0"
        assert summary.quantity == "series.success_rate.fraction"
