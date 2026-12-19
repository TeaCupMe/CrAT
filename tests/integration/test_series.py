"""Reproduce the same aggregate from the full, explicitly numbered set of observations."""

import json
from fractions import Fraction
from hashlib import sha256

import pytest
from tests.integration.test_bundle import JOB, transfer
from tests.integration.test_grading import EXAMPLES, SCALE

from crat_contracts.hardware import HardwareProfile
from crat_contracts.scenario import Metric
from crat_runner.bench import VirtualBench
from crat_runner.bundle import pack_report
from crat_runner.execution import execute
from crat_scenario import parse_scenario
from crat_scenario.check_hardware import read_document
from crat_server.analysis import Analysis, analyze
from crat_server.analysis.bundle import analyze_bundle
from crat_server.analysis.functions import AggregateValue, Outcome
from crat_server.analysis.series import consistent_series, reduce_series
from crat_server.grading import evaluate


@pytest.mark.parametrize(
    ("platform", "profile"), [("stm32f103c8t6", "bluepill"), ("stm32f411ceu6", "blackpill")]
)
def test_gpio_events(platform: str, profile: str) -> None:
    source = (
        (EXAMPLES / "scenarios/gpio_events.yaml")
        .read_text("utf8")
        .replace("stm32f103c8t6", platform)
    )
    lab = parse_scenario(source)
    hardware = read_document(EXAMPLES / f"profiles/{profile}_basic.yaml", HardwareProfile)
    image = b"observer"
    report = execute(
        lab, VirtualBench(hardware, lab.requirements), image, sha256=sha256(image).hexdigest()
    )
    data = report.to_dict()
    analysis = analyze(lab, data)
    assert analysis.status == "ok", analysis.error
    assert [analysis.get("received", i).value for i in range(1, 4)] == [False, False, False]
    assert Analysis.model_validate_json(analysis.model_dump_json()) == analysis
    value = analysis.get("fraction").value
    assert isinstance(value, AggregateValue) and value.count == 3 and value.value == 0
    rule = (EXAMPLES / "rubrics/gpio_event_fraction.yaml").read_text("utf8")
    result = evaluate(analysis, rule, scale=SCALE)
    assert result.grade and result.grade.value == "0.00", result.error
    assert (
        evaluate(analysis, rule, scale=SCALE, engine_version="1.1.0").status
        == "CONFIGURATION_ERROR"
    )
    missing = analysis.model_copy(update={"metrics": analysis.metrics[1:]})
    assert evaluate(missing, rule, scale=SCALE).status == "TECHNICAL_ERROR"
    corrupt = analysis.get("fraction").model_copy(
        update={"value": value.model_copy(update={"value": Fraction(1)})}
    )
    altered = analysis.model_copy(update={"metrics": analysis.metrics[:-1] + (corrupt,)})
    assert evaluate(altered, rule, scale=SCALE).status == "TECHNICAL_ERROR"
    raw = next(s for s in data["steps"] if s["operation"] == "wait_event")
    raw["reading"]["end_ns"] -= 1
    incomplete = analyze(lab, data)
    assert incomplete.status == "technical_error"
    assert evaluate(incomplete, rule, scale=SCALE).grade is None


def spec(function: str, **options: object) -> Metric:
    return Metric.model_validate(
        {
            "id": "summary",
            "function": function,
            "source": {"metric": "events"},
            "missing": "error",
            **options,
        }
    )


def test_ninety_eight_percent() -> None:
    records = [Outcome(status="ok", value=True)] * 98 + [Outcome(status="timeout")] * 2
    for unit, expected in [(None, Fraction(98, 100)), ("%", Fraction(98))]:
        result = reduce_series(spec("success_rate", unit=unit), "bytes_equal", records)
        assert isinstance(result.value, AggregateValue)
        assert result.value.value == expected and result.value.count == 100
    records[0] = Outcome(status="technical_error")
    assert reduce_series(spec("success_rate"), "bytes_equal", records).status == "technical_error"


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("min", 1),
        ("max", 9),
        ("median", 4),
        ("mean", Fraction(9, 2)),
        ("percentile", Fraction(5, 2)),
    ],
)
def test_elapsed_aggregates(name: str, expected: int | Fraction) -> None:
    samples = [Outcome(status="ok", elapsed_ns=n * 1000, uncertainty_ns=100) for n in (9, 3, 1, 5)]
    args = {"p": 25} if name == "percentile" else {}
    rule = spec(name, args=args, unit="us")
    result = reduce_series(rule, "edge_delay", samples)
    assert isinstance(result.value, AggregateValue)
    assert result.value.value == expected and result.value.error == Fraction(1, 10)
    assert consistent_series(name, result.value, "edge_delay", samples)
    samples[0] = Outcome(status="timeout")
    assert reduce_series(rule, "edge_delay", samples).status == "technical_error"


def test_population_deviation() -> None:
    samples = [Outcome(status="ok", elapsed_ns=n, uncertainty_ns=0) for n in (0, 4)]
    rule = spec("stddev")
    exact = reduce_series(rule, "uart_line", samples)
    assert isinstance(exact.value, AggregateValue) and exact.value.value == 2
    assert exact.value.error == 0
    samples.append(Outcome(status="ok", elapsed_ns=2, uncertainty_ns=0))
    result = reduce_series(rule, "uart_line", samples)
    assert isinstance(result.value, AggregateValue)
    value, error = result.value.value, result.value.error
    assert (value - error) ** 2 < Fraction(8, 3) < (value + error) ** 2
    assert json.loads(result.model_dump_json())["value"]["count"] == 3


@pytest.mark.parametrize(
    "rule",
    [
        spec("mean", missing="drop"),
        spec("mean", unit="Hz"),
        spec("percentile", args={"p": 101}),
        spec("percentile", args={"p": True}),
        spec("percentile"),
        spec("success_rate"),
    ],
)
def test_reject_mismatched_reduction(rule: Metric) -> None:
    with pytest.raises(ValueError):
        reduce_series(rule, "uart_line", [Outcome(status="timeout")])


@pytest.mark.parametrize(
    ("platform", "profile"), [("stm32f103c8t6", "bluepill"), ("stm32f411ceu6", "blackpill")]
)
def test_gpio_repeated_series_survives_transfer(platform: str, profile: str) -> None:
    source = (
        (EXAMPLES / "scenarios/gpio_events.yaml")
        .read_text("utf8")
        .replace("stm32f103c8t6", platform)
    )
    source = source.replace("250ms", "2ms").replace(
        "tests:",
        "interfaces:\n"
        "  USART1: {baudrate: 115200, data_bits: 8, parity: none, stop_bits: 1}\ntests:",
    )
    source = source.replace(
        "      - wait_event:",
        '      - uart.send: {interface: USART1, data: "ON\\r\\n"}\n      - wait_event:',
    )
    lab = parse_scenario(source)
    path = EXAMPLES / f"profiles/{profile}_basic.yaml"
    hardware = read_document(path, HardwareProfile)
    image = bytes.fromhex(
        "00000220090000080000" if profile == "blackpill" else "00500020090000080000"
    )
    job = JOB.model_copy(
        update={
            "scenario": JOB.scenario.model_copy(
                update={"sha256": sha256(source.encode()).hexdigest()}
            ),
            "profile": JOB.profile.model_copy(
                update={"sha256": sha256(path.read_bytes()).hexdigest()}
            ),
            "firmware": JOB.firmware.model_copy(
                update={"sha256": sha256(image).hexdigest(), "size_bytes": len(image)}
            ),
        }
    )
    report = execute(
        lab, VirtualBench(hardware, lab.requirements), image, sha256=job.firmware.sha256
    )
    before = analyze(lab, report.to_dict())
    assert before.status == "ok", before.error
    bundle, receipt = transfer(pack_report(report, job), job)
    after = analyze_bundle(bundle, job, receipt, lab, path.read_bytes())
    assert before == after
    assert [after.get("received", i).value for i in range(1, 4)] == [True, False, False]
    rule = (EXAMPLES / "rubrics/gpio_event_fraction.yaml").read_text("utf8")
    result = evaluate(after, rule, scale=SCALE)
    assert result.grade and result.grade.value == "33.33", result.error
    data = report.to_dict()
    first = next(s for s in data["steps"] if s["operation"] == "wait_event")
    assert first["reading"]["edges"]
    first["reading"]["quality"]["timing_uncertainty_ns"] = 1
    uncertain = analyze(lab, data)
    assert evaluate(uncertain, rule, scale=SCALE).status == "INCONCLUSIVE"
