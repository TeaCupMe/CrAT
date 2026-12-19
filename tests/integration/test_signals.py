"""Replay the proposal fixtures on both virtual DUTs and check the trust boundary."""

from hashlib import sha256
from pathlib import Path
from typing import Any

import pytest

from crat_contracts.hardware import HardwareProfile
from crat_runner.bench import VirtualBench
from crat_runner.execution import execute
from crat_runner.simulation import Firmware, Simulation
from crat_scenario import ParsedScenario, parse_scenario
from crat_scenario.check_hardware import parse_document
from crat_server.analysis import Analysis, analyze
from crat_server.analysis.functions import PwmStats

ROOT = Path(__file__).resolve().parents[2]
IMAGE = b"virtual replay only"
F103 = "stm32f103c8t6"
F411 = "stm32f411ceu6"


def capture(name: str, target: str = F103) -> tuple[ParsedScenario, dict[str, Any], dict[str, Any]]:
    source = (ROOT / "examples/proposals" / f"{name}.yaml").read_text("utf8").replace(F103, target)
    scenario = parse_scenario(source)
    profile = parse_document(
        (ROOT / "apps/runner/tests/signals.yaml").read_text("utf8").replace(F103, target),
        HardwareProfile,
    )
    bench = VirtualBench(
        profile, scenario.requirements, Simulation(firmware=Firmware.SIGNALS), virtual_timing=True
    )
    run = execute(scenario, bench, IMAGE, sha256=sha256(IMAGE).hexdigest()).to_dict()
    reading = next(s["reading"] for s in run["steps"] if s["measurement"] in ("packet", "trace"))
    return scenario, run, reading


@pytest.mark.parametrize("target", [F103, F411])
@pytest.mark.parametrize(
    "example", ["pwm_output", "paired_outputs", "input_response", "uart_packet"]
)
def test_saved_signals(target: str, example: str) -> None:
    scenario, run, _ = capture(example, target)
    result = analyze(scenario, run)
    assert (
        result.status == "ok" and Analysis.model_validate_json(result.model_dump_json()) == result
    )
    (metric,) = result.metrics
    assert metric.algorithm.version == "1.0.0"
    if example == "pwm_output":
        stats = metric.value
        assert isinstance(stats, PwmStats) and stats.periods == 9 and stats.enough_periods
        assert stats.duty_percent and stats.duty_percent.mean == stats.window_high_percent == 25
        assert (
            stats.frequency_hz and stats.frequency_hz.mean == stats.aggregate_frequency_hz == 1000
        )
        assert (
            stats.period_ns and stats.period_ns.stddev == 0 and stats.period_ns.minimum == 1_000_000
        )
    elif example == "uart_packet":
        assert metric.value is True and metric.elapsed_ns == 5_000_000
    else:
        assert isinstance(metric.value, float)
        assert metric.value == (125 if example == "input_response" else 3)
        assert metric.elapsed_ns == metric.value * 1000 and metric.uncertainty_ns == 1000


@pytest.mark.parametrize("value", [0, 1])
def test_constant_pwm(value: int) -> None:
    scenario, run, reading = capture("pwm_output")
    reading["data_hex"] = (bytes([value]) * 10000).hex()
    result = analyze(scenario, run).get("pwm").value
    assert isinstance(result, PwmStats)
    assert result.constant is bool(value) and result.window_high_percent == 100 * value
    assert not result.enough_periods and result.frequency_hz is None and result.periods == 0


def test_pwm_incomplete_periods_and_frequency_definition() -> None:
    scenario, run, reading = capture("pwm_output")
    raw = bytearray(10000)
    for start in (500, 1500, 3500, 4500, 6500):
        raw[start : start + 250] = b"\1" * 250
    reading["data_hex"] = raw.hex()
    stats = analyze(scenario, run).get("pwm").value
    assert isinstance(stats, PwmStats) and stats.periods == 4 and not stats.enough_periods
    assert stats.frequency_hz and stats.frequency_hz.mean == 750
    assert stats.aggregate_frequency_hz == pytest.approx(4e6 / 6000)


def test_response_window_and_missing_stimulus() -> None:
    scenario, run, reading = capture("input_response")
    raw = bytearray.fromhex(reading["data_hex"])
    raw[150:190] = bytes([2]) * 40
    reading["data_hex"] = raw.hex()
    assert analyze(scenario, run).get("response_time").value == 125
    reading["data_hex"] = (bytes(200) + bytes([1]) * 800).hex()
    assert analyze(scenario, run).get("response_time").status == "timeout"
    reading["data_hex"] = bytes(1000).hex()
    assert analyze(scenario, run).get("response_time").reason == "missing_stimulus"
    reading.update(
        sample_count=600,
        end_ns=reading["start_ns"] + 600000,
        data_hex=(bytes(200) + bytes([1]) * 400).hex(),
    )
    assert analyze(scenario, run).get("response_time").reason == "short_capture"


@pytest.mark.parametrize(
    "defect", ["byte", "loss", "routing", "count", "rate", "clock", "pins", "uncertainty"]
)
def test_damaged_samples_are_not_dut_failures(defect: str) -> None:
    scenario, run, reading = capture("paired_outputs")
    match defect:
        case "byte":
            reading["data_hex"] = "04" + reading["data_hex"][2:]
        case "loss":
            reading["quality"].update(complete=False, lost_events=1)
        case "routing":
            for route in run["bindings"]:
                if route["capability"] == "logic_capture" and route["endpoint"] == "PA6":
                    route["instrument"] = "unrelated"
        case "count":
            reading["sample_count"] += 1
        case "rate":
            reading["sample_rate_hz"] -= 1
        case "clock":
            reading["clock_id"] = "unrelated"
        case "pins":
            reading["channels"] = ["PA6", "PA4"]
        case "uncertainty":
            reading["quality"]["timing_uncertainty_ns"] = None
        case _:
            pytest.fail(f"Unexpected test case: {defect}")
    assert analyze(scenario, run).status == "technical_error"


def test_uart_fixed_length_uses_time_of_last_byte() -> None:
    scenario, run, rx = capture("uart_packet")
    deadline = rx["deadline_ns"]
    rx["end_ns"] = deadline
    rx["byte_times_ns"] = [*rx["byte_times_ns"][:3], deadline]
    assert analyze(scenario, run).get("matches").value is True
    rx["data_hex"] = "410d0a43"
    assert analyze(scenario, run).get("matches").value is False
    rx["quality"]["timing_uncertainty_ns"] = 1
    assert analyze(scenario, run).status == "uncertain"
    rx["quality"]["timing_uncertainty_ns"] = 0
    rx.update(data_hex="410d0a", byte_times_ns=rx["byte_times_ns"][:3], status="timeout")
    assert analyze(scenario, run).get("matches").status == "timeout"
    rx["end_ns"] -= 1
    assert analyze(scenario, run).status == "technical_error"


def test_half_open_sample_window_and_quantization() -> None:
    scenario, run, reading = capture("input_response")
    reading["data_hex"] = (bytes(200) + bytes([1]) * 500 + bytes([3]) * 300).hex()
    result = analyze(scenario, run).get("response_time")
    assert result.status == "uncertain" and result.elapsed_ns == 500_000
    reading["data_hex"] = (bytes(200) + bytes([1]) * 502 + bytes([3]) * 298).hex()
    assert analyze(scenario, run).get("response_time").status == "timeout"
    reading.update(
        sample_count=700,
        end_ns=reading["start_ns"] + 700000,
        data_hex=(bytes(200) + bytes([1]) * 500).hex(),
    )
    assert analyze(scenario, run).get("response_time").status == "technical_error"


def test_missing_dut_edge_over_a_complete_window_is_timeout() -> None:
    scenario, run, reading = capture("paired_outputs")
    reading["data_hex"] = bytes(5000).hex()
    assert analyze(scenario, run).get("output_skew").status == "timeout"
