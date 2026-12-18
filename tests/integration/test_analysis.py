"""Replay serialized E2 data, including failures the normal fixture cannot produce."""

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from crat_contracts.hardware import HardwareProfile
from crat_runner.bench import VirtualBench
from crat_runner.execution import execute
from crat_runner.simulation import Firmware, Simulation
from crat_scenario import ParsedScenario, load_scenario, parse_scenario
from crat_scenario.check_hardware import read_document
from crat_server.analysis import GpioWindow, analyze
from crat_server.analysis.__main__ import main

EXAMPLES = Path(__file__).resolve().parents[2] / "examples"
LAB = EXAMPLES / "scenarios/uart_gpio_control.yaml"
MS = 1_000_000
type Journal = dict[str, Any]


@pytest.fixture(scope="module")
def lab() -> ParsedScenario:
    return load_scenario(LAB)


def replay(lab: ParsedScenario, model: Simulation | None = None) -> Journal:
    profile = read_document(EXAMPLES / "profiles/bluepill_basic.yaml", HardwareProfile)
    bench = VirtualBench(profile, lab.requirements, model)
    image = b"analysis fixture"
    run = execute(lab, bench, image, sha256=hashlib.sha256(image).hexdigest())
    return json.loads(json.dumps(run.to_dict()))


@pytest.fixture
def saved(lab: ParsedScenario) -> Journal:
    return replay(lab)


def reading(data: Journal, address: str) -> Journal:
    return next(s["reading"] for s in data["steps"] if s["measurement"] == address)


def test_reference(lab: ParsedScenario, saved: Journal) -> None:
    result = analyze(lab, saved)
    assert result.status == "ok"
    assert [m.id for m in result.metrics] == list(lab.metric_order)
    assert len(result.metrics) == 28 and all(m.status == "ok" for m in result.metrics)
    assert result.get("boot_reply").value == "OFF\r\n"
    assert result.get("first_on_reply").value == "OK\r\n"
    assert result.get("status_high_reply").value == "ON\r\n"
    assert result.get("bad_high_reply").value == "ERROR\r\n"
    for name, flag in [
        ("boot", "unchanged_low"),
        ("first_on", "rose_stable"),
        ("first_off", "fell_stable"),
        ("again_high", "unchanged_high"),
        ("again_low", "unchanged_low"),
        ("bad_low", "unchanged_low"),
        ("bad_high", "unchanged_high"),
    ]:
        value = result.get(name + "_gpio").value
        assert isinstance(value, GpioWindow) and getattr(value, flag)
    assert analyze(lab, saved) == result


def test_timeout_keeps_completed_step_and_explains_skips(lab: ParsedScenario) -> None:
    data = replay(lab, Simulation(silent_commands=frozenset({3})))
    report = analyze(lab, data)
    assert report.status == "ok"
    value = report.get("first_off_gpio").value
    assert isinstance(value, GpioWindow) and value.fell_stable
    assert report.get("first_off_reply").status == "timeout"
    assert report.get("first_off_reply").value is None
    for key in ("second_on_gpio", "second_on_reply"):
        assert report.get(key).status == "skipped"
        assert report.get(key).reason == "first_off_reply"
    assert report.get("set_high_reply").value == "OK\r\n"
    reading(data, "first_off.reply")["quality"]["complete"] = False
    invalid = analyze(lab, data)
    assert invalid.get("first_off_reply").status == "technical_error"
    assert invalid.get("second_on_gpio").status == "technical_error"
    assert invalid.get("first_on_reply").value == "OK\r\n"


@pytest.mark.parametrize(
    ("model", "timeouts", "skips"),
    [(Firmware.EMPTY, 5, 18), (Firmware.PARTIAL, 1, 4), (Firmware.FAKE, 0, 0)],
)
def test_negative_models_are_valid_observations(
    lab: ParsedScenario, model: Firmware, timeouts: int, skips: int
) -> None:
    report = analyze(lab, replay(lab, Simulation(firmware=model)))
    assert report.status == "ok"
    assert sum(m.status == "timeout" for m in report.metrics) == timeouts
    assert sum(m.status == "skipped" for m in report.metrics) == skips
    if model == Firmware.FAKE:
        assert report.get("first_on_reply").value == "OK\r\n"
        assert all(
            not (m.value.rose or m.value.fell)
            for m in report.metrics
            if isinstance(m.value, GpioWindow)
        )


@pytest.mark.parametrize(
    ("delay", "expected"), [(500 * MS, "ok"), (500 * MS + 1, "timeout"), (502 * MS, "timeout")]
)
def test_exact_and_late_lf(lab: ParsedScenario, delay: int, expected: str) -> None:
    report = analyze(lab, replay(lab, Simulation(reply_end_ns=delay)))
    reply = report.get("boot_reply")
    assert reply.status == expected and report.status == "ok"
    assert reply.elapsed_ns == delay and reply.limit_ns == 500 * MS
    assert reply.value == ("OFF\r\n" if expected == "ok" else None)


@pytest.mark.parametrize(
    ("lf", "expected"), [(499, "ok"), (500, "uncertain"), (501, "uncertain"), (502, "timeout")]
)
def test_recompute_from_bytes_and_error_bound(
    lab: ParsedScenario, saved: Journal, lf: int, expected: str
) -> None:
    tx = reading(saved, "first_on.tx")
    rx = reading(saved, "first_on.reply")
    # Keep the recorded "received" status. The server must independently check LF.
    rx["byte_times_ns"] = [tx["end_ns"] + offset * MS for offset in [499, 499, 499, lf]]
    rx["end_ns"] = tx["end_ns"] + lf * MS
    rx["quality"]["timing_uncertainty_ns"] = MS
    result = analyze(lab, saved).get("first_on_reply")
    assert result.status == expected and result.elapsed_ns == lf * MS
    assert result.uncertainty_ns == MS


def test_uses_first_line_only_and_does_not_trim(lab: ParsedScenario, saved: Journal) -> None:
    rx = reading(saved, "first_on.reply")
    rx["data_hex"] = b" OK \r\nOK\r\n".hex()
    rx["byte_times_ns"] = [rx["end_ns"]] * 10
    assert analyze(lab, saved).get("first_on_reply").value == " OK \r\n"


def test_replay_level_immediately_before_send(lab: ParsedScenario, saved: Journal) -> None:
    trace = reading(saved, "first_on.trace")
    start = reading(saved, "first_on.tx")["start_ns"]
    trace["start_ns"] = start - MS
    trace["edges"][0]["at_ns"] = start - 1
    result = analyze(lab, saved).get("first_on_gpio")
    assert isinstance(result.value, GpioWindow)
    assert result.value.unchanged_high and not result.value.rose
    trace["edges"][0]["at_ns"] = start + 1
    during = analyze(lab, saved).get("first_on_gpio").value
    assert isinstance(during, GpioWindow) and during.rose_stable


@pytest.mark.parametrize(
    ("offset", "stable"), [(100, False), (150, False), (200, False), (201, True)]
)
def test_closed_stability_interval(
    lab: ParsedScenario, saved: Journal, offset: int, stable: bool
) -> None:
    trace = reading(saved, "first_on.trace")
    anchor = reading(saved, "first_on.tx")["end_ns"]
    trace["end_ns"] += 5 * MS
    if offset == 100:
        trace["edges"][0]["at_ns"] = anchor + 100 * MS
    else:
        trace["edges"].extend(
            [
                {"at_ns": anchor + offset * MS, "level": False},
                {"at_ns": anchor + offset * MS + 1, "level": True},
            ]
        )
    value = analyze(lab, saved).get("first_on_gpio").value
    assert isinstance(value, GpioWindow)
    assert value.rose and value.rose_stable is stable


def test_unchanged_includes_transmission_and_transients(
    lab: ParsedScenario, saved: Journal
) -> None:
    trace = reading(saved, "again_high.trace")
    start = reading(saved, "again_high.tx")["start_ns"]
    trace["edges"] = [{"at_ns": start, "level": False}, {"at_ns": start + 1, "level": True}]
    value = analyze(lab, saved).get("again_high_gpio").value
    assert isinstance(value, GpioWindow)
    assert not value.unchanged_high and not value.rose


@pytest.mark.parametrize(
    ("loss", "expected"), [(None, "technical_error"), (0, "technical_error"), (1, "ok")]
)
def test_loss_must_be_provably_outside_window(
    lab: ParsedScenario, saved: Journal, loss: int | None, expected: str
) -> None:
    trace = reading(saved, "first_on.trace")
    end = trace["end_ns"]
    trace["end_ns"] += MS
    trace["quality"].update(complete=False, lost_events=1)
    if loss is not None:
        trace["first_loss_ns"] = trace["last_loss_ns"] = end + loss
    report = analyze(lab, saved)
    assert report.status == expected and report.get("first_on_gpio").status == expected
    assert report.get("first_on_reply").status == "ok"


@pytest.mark.parametrize(
    ("address", "field", "value"),
    [
        ("first_on.sample", "value", False),
        ("first_on.trace", "clock_id", "unrelated"),
        ("first_on.trace", "end_ns", 0),
        ("first_on.reply", "deadline_ns", 1),
        ("first_on.reply", "byte_times_ns", []),
        ("first_on.reply", "data_hex", "50Q"),
        ("first_on.reply", "source", {"instrument": "host_gpio", "channel": "BCM27"}),
    ],
)
def test_invalid_record_is_isolated(
    lab: ParsedScenario, saved: Journal, address: str, field: str, value: Any
) -> None:
    reading(saved, address)[field] = value
    result = analyze(lab, saved)
    assert result.status == "technical_error"
    broken = [m for m in result.metrics if m.status == "technical_error"]
    assert len(broken) == 1 and broken[0].value is None and broken[0].reason
    assert result.get("first_off_reply").status == "ok"


def test_incomplete_window_is_not_a_negative_result(lab: ParsedScenario, saved: Journal) -> None:
    reading(saved, "first_on.trace")["end_ns"] -= 1
    result = analyze(lab, saved).get("first_on_gpio")
    assert result.status == "technical_error" and result.reason == "short_capture"
    lost = analyze(lab, replay(lab, Simulation(lost_edges=frozenset({1}))))
    assert lost.status == "technical_error"
    assert lost.get("first_on_gpio").reason == "incomplete_recording"
    assert lost.get("boot_reply").value == "OFF\r\n"


def test_inconclusive_edge_time(lab: ParsedScenario, saved: Journal) -> None:
    trace = reading(saved, "first_on.trace")
    trace["start_ns"] -= MS
    trace["end_ns"] += MS
    trace["quality"]["timing_uncertainty_ns"] = 10
    trace["edges"][0]["at_ns"] = reading(saved, "first_on.sample")["start_ns"] - 1
    report = analyze(lab, saved)
    assert report.status == "uncertain"
    assert report.get("first_on_gpio").reason == "edge_near_boundary"


def test_use_yaml_parameters_and_iteration_address(lab: ParsedScenario) -> None:
    altered = parse_scenario(
        lab.source.text.replace("iterations: 1", "iterations: 2")
        .replace("500ms", "490ms")
        .replace("100ms", "75ms")
        .replace("200ms", "150ms")
    )
    data = replay(altered)
    result = analyze(altered, data)
    assert result.status == "ok" and len(result.metrics) == 56
    assert result.get("first_on_reply", 2).limit_ns == 490 * MS
    with pytest.raises(ValueError, match="сценарию"):
        analyze(lab, data)


def test_missing_and_duplicate_measurements(lab: ParsedScenario, saved: Journal) -> None:
    step = next(s for s in saved["steps"] if s["measurement"] == "first_on.sample")
    saved["steps"].append(step)
    with pytest.raises(ValueError, match="Повторный адрес"):
        analyze(lab, saved)
    saved["steps"].pop()
    saved["steps"].remove(step)
    assert analyze(lab, saved).get("first_on_gpio").reason == "missing_measurement"


def test_cli(saved: Journal, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = tmp_path / "run.json"
    path.write_text(json.dumps(saved), encoding="utf8")
    args = [str(LAB), str(path)]
    assert main(args) == 0
    result = json.loads(capsys.readouterr().out)
    assert len(result["metrics"]) == 28 and "grade" not in result
    reading(saved, "boot.sample")["quality"]["complete"] = False
    path.write_text(json.dumps(saved), encoding="utf8")
    assert main(args) == 1
    assert json.loads(capsys.readouterr().out)["status"] == "technical_error"
    path.write_text("{", encoding="utf8")
    assert main(args) == 2 and capsys.readouterr().err


def test_skipped_iterations_require_confirmed_timeout(lab: ParsedScenario) -> None:
    parsed = parse_scenario(lab.source.text.replace("iterations: 1", "iterations: 2"))
    saved = replay(parsed, Simulation(silent_commands=frozenset({3})))
    result = analyze(parsed, saved)
    assert result.status == "ok"
    assert result.get("first_on_reply", 1).status == "timeout"
    assert result.get("first_on_reply", 2).status == "skipped"
    assert result.get("set_high_reply", 2).status == "ok"
    reading(saved, "first_on.reply")["quality"]["timing_uncertainty_ns"] = 1
    uncertain = analyze(parsed, saved)
    assert uncertain.status == "uncertain"
    assert uncertain.get("first_off_gpio").status == "uncertain"
    assert uncertain.get("first_on_reply", 2).status == "uncertain"


def test_short_uart_and_unlocated_overflow_are_not_timeouts(lab: ParsedScenario) -> None:
    saved = replay(lab, Simulation(firmware=Firmware.EMPTY))
    rx = reading(saved, "boot.reply")
    rx["end_ns"] -= 1
    assert analyze(lab, saved).get("boot_reply").reason == "short_receive_window"
    rx["end_ns"] += 1
    rx["quality"].update(complete=False, buffer_overflow=True, lost_events=1)
    assert analyze(lab, saved).get("boot_reply").reason == "incomplete_recording"


def test_gpio_sample_requires_correct_time_and_source(lab: ParsedScenario, saved: Journal) -> None:
    sample = reading(saved, "boot.sample")
    sample["start_ns"] += 1
    sample["end_ns"] += 1
    assert analyze(lab, saved).get("boot_gpio").reason == "sample_outside_checkpoint"
    sample["source"]["channel"] = "BCM999"
    assert analyze(lab, saved).get("boot_gpio").reason == "wrong_source"
