"""L1 timing primitives and the four local acquisition cases for L2."""

import json
from hashlib import sha256
from pathlib import Path

import pytest

from crat_contracts.hardware import HardwareProfile
from crat_runner.bench import VirtualBench
from crat_runner.cli import main
from crat_runner.execution import execute
from crat_runner.instruments import Reception, Samples
from crat_runner.report import RunReport
from crat_runner.simulation import Failure, Firmware, Simulation
from crat_scenario import parse_scenario
from crat_scenario.check_hardware import parse_document, read_document
from crat_scenario.hardware import HardwareError

ROOT = Path(__file__).resolve().parents[3]
EXAMPLES = ROOT / "examples"
PROFILE = Path(__file__).with_name("signals.yaml")
IMAGE = b"virtual timing fixture"
DIGEST = sha256(IMAGE).hexdigest()
F103 = "stm32f103c8t6"
F411 = "stm32f411ceu6"
SIGNALS = Simulation(firmware=Firmware.SIGNALS)


def case(name: str) -> str:
    return (EXAMPLES / "proposals" / f"{name}.yaml").read_text("utf8")


def run(source: str, platform: str = F103, simulation: Simulation = SIGNALS) -> RunReport:
    lab = parse_scenario(source.replace(F103, platform))
    profile = parse_document(PROFILE.read_text("utf8").replace(F103, platform), HardwareProfile)
    bench = VirtualBench(profile, lab.requirements, simulation, virtual_timing=True)
    report = execute(lab, bench, IMAGE, sha256=DIGEST)
    assert not bench.dut.inputs
    return report


@pytest.mark.parametrize("platform", [F103, F411])
def test_acquisition_examples(platform: str) -> None:
    packet = run(case("uart_packet"), platform).observation("read", 1, "packet")
    assert isinstance(packet, Reception) and packet.data == b"A\r\nB"
    assert len(packet.byte_times_ns) == 4 and packet.status == "received"

    wave = run(case("pwm_output"), platform).observation("waveform", 1, "trace")
    assert isinstance(wave, Samples) and wave.channels == ("PA6",)
    assert wave.sample_rate_hz == 1_000_000 and wave.sample_count == 10000
    assert wave.data == (bytes(100) + b"\1" * 250 + bytes(650)) * 10

    pair = run(case("paired_outputs"), platform).observation("outputs", 1, "trace")
    assert isinstance(pair, Samples) and pair.channels == ("PA4", "PA6")
    assert pair.data[:100] == bytes(100)
    assert pair.data[100:103] == bytes([2]) * 3
    assert pair.data[103:350] == bytes([3]) * 247
    assert pair.data[350:353] == bytes([1]) * 3

    response = run(case("input_response"), platform).observation("response", 1, "trace")
    assert isinstance(response, Samples) and response.channels == ("PA0", "PA5")
    assert response.quality.complete and response.sample_count == 1000
    assert response.data == bytes(200) + bytes([1]) * 125 + bytes([3]) * 675


def test_timing_is_opt_in_and_requires_actual_virtual_routes() -> None:
    lab = parse_scenario(case("input_response"))
    model = read_document(PROFILE, HardwareProfile)
    with pytest.raises(HardwareError):
        VirtualBench(model, lab.requirements)
    blue = read_document(EXAMPLES / "profiles/bluepill_basic.yaml", HardwareProfile)
    with pytest.raises(HardwareError):
        VirtualBench(blue, lab.requirements, virtual_timing=True)
    with pytest.raises(HardwareError):
        run(
            case("input_response")
            + "\nrequirements: [{capability: logic_capture, pins: [PA5], min_channels: 6}]"
        )
    with pytest.raises(HardwareError):
        run(case("input_response").replace("1MHz", "5MHz"))
    with pytest.raises(HardwareError):
        run(case("input_response").replace("PA0, PA5", "PA0, PA1"))


def test_discontinuous_and_oversized_samples_are_never_successful() -> None:
    report = run(
        case("pwm_output"),
        simulation=Simulation(firmware=Firmware.SIGNALS, lost_edges=frozenset({1})),
    )
    assert report.status == "technical_error"
    damaged = report.observation("waveform", 1, "trace")
    assert isinstance(damaged, Samples) and not damaged.quality.complete
    assert damaged.quality.lost_events == 1
    empty = run(case("pwm_output").replace("      - delay: {duration: 10ms}\n", ""))
    assert empty.status == "technical_error" and empty.steps[-1].reading is None
    report = run(case("pwm_output").replace("duration: 10ms", "duration: 1001ms"))
    assert report.status == "limit_exceeded"
    failure = Simulation(failure=Failure("host_gpio", "capture", 2))
    assert run(case("paired_outputs"), simulation=failure).status == "technical_error"


def test_uniform_time_grid_and_binary_packet_deadlines() -> None:
    source = case("pwm_output").replace("1MHz", "3MHz").replace("duration: 10ms", "duration: 301us")
    wave = run(source).observation("waveform", 1, "trace")
    assert isinstance(wave, Samples)
    assert wave.sample_count == 903 and wave.data[:300] == bytes(300) and wave.data[300] == 1
    for late in (0, 1):
        simulation = Simulation(firmware=Firmware.SIGNALS, reply_end_ns=500_000_000 + late)
        result = run(case("uart_packet"), simulation=simulation)
        item = result.observation("read", 1, "packet")
        assert isinstance(item, Reception)
        assert item.status == ("timeout" if late else "received")
        assert item.data == (b"A\r\n" if late else b"A\r\nB")
        if late:
            assert result.steps[-1].late and result.steps[-1].late.data == b"B"


WAVES = """
schema_version: "1.0"
kind: scenario
metadata: {id: timing, name: Generation}
target: {platform: stm32f103c8t6}
limits: {timeout: 2s, max_operations: 40}
variables: {duty: 12.5%, freq: 1kHz}
tests:
  - id: test
    name: PWM
    steps:
      - gpio.capture.start: {pins: [PA4], sample_rate: 1MHz, handle: cap}
      - pulse: {pin: PA0, duration: 10us, tolerance: 0ns}
      - delay: {duration: 15us}
      - pwm.start:
          pin: PA0
          frequency: "${scenario.freq}"
          duty_cycle: "${scenario.duty}"
          tolerance: 0ns
          handle: wave
      - delay: {duration: 2ms}
      - pwm.stop: {handle: wave}
      - delay: {duration: 5us}
      - gpio.capture.stop: {handle: cap, save_as: trace}
"""


@pytest.mark.parametrize(("duty", "high"), [("0%", 0), ("12.5%", 125), ("100%", 1000)])
def test_pwm_and_pulse_model(duty: str, high: int) -> None:
    report = run(WAVES.replace("12.5%", duty), simulation=Simulation(firmware=Firmware.SELFTEST))
    assert report.status == "completed"
    trace = report.observation("test", 1, "trace")
    assert isinstance(trace, Samples)
    period = bytes([1]) * high + bytes(1000 - high)
    assert trace.data == bytes([1]) * 10 + bytes(15) + period * 2 + bytes(5)


def test_generator_cleanup_on_abort_deadline_and_fault() -> None:
    stopped = WAVES.replace("- delay: {duration: 2ms}", "- abort_scenario: {reason: done}")
    assert run(stopped).status == "aborted"
    assert run(WAVES.replace("duration: 10us", "duration: 3s")).status == "limit_exceeded"
    fault = Simulation(failure=Failure("host_gpio", "pwm.start"))
    assert run(WAVES, simulation=fault).status == "technical_error"
    interrupted = Simulation(failure=Failure("host_gpio", "write", 4))
    assert run(WAVES, simulation=interrupted).status == "technical_error"
    assert run(WAVES.replace("freq: 1kHz", "freq: 3kHz")).status == "technical_error"


def test_cli_can_capture_multiple_channels(capsys: pytest.CaptureFixture[str]) -> None:
    assert (
        main(
            [
                "run-virtual",
                str(EXAMPLES / "proposals/input_response.yaml"),
                "--profile",
                str(PROFILE),
                "--firmware",
                "signals",
                "--virtual-timing",
            ]
        )
        == 0
    )
    report = json.loads(capsys.readouterr().out)
    capture = next(
        step["reading"] for step in report["steps"] if step["operation"] == "gpio.capture.stop"
    )
    assert capture["sample_count"] == 1000 and capture["channels"] == ["PA0", "PA5"]
    assert bytes.fromhex(capture["data_hex"])[325] == 3


def test_skip_cancels_iteration_capture_but_keeps_setup_pwm_across_reset() -> None:
    source = (
        WAVES.split("    steps:")[0]
        + """
    iterations: 2
    reset: before_iteration
    setup:
      - pwm.start: {pin: PA0, frequency: 1kHz, duty_cycle: 50%, tolerance: 0ns, handle: timer}
    steps:
      - gpio.capture.start: {pins: [PA4], sample_rate: 1MHz, handle: cap}
      - delay: {duration: 1ms}
      - gpio.capture.stop: {handle: cap, save_as: complete}
      - gpio.capture.start: {pins: [PA4], handle: pending}
      - skip_iteration: {reason: stop}
      - gpio.capture.stop: {handle: pending, save_as: skipped}
    teardown:
      - pwm.stop: {handle: timer}
"""
    )
    result = run(source, simulation=Simulation(firmware=Firmware.SELFTEST))
    assert result.status == "completed" and result.resets == 2
    for number in (1, 2):
        trace = result.observation("test", number, "complete")
        assert isinstance(trace, Samples)
        assert trace.data == bytes([1]) * 500 + bytes(500)
    assert result.steps[-1].operation == "pwm.stop"


def test_pending_software_write_does_not_reassert_line_after_pwm_stop() -> None:
    source = (
        WAVES.split("    steps:")[0]
        + """
    steps:
      - gpio.capture.start: {pins: [PA0], sample_rate: 1MHz, handle: cap}
      - gpio.write: {pin: PA0, value: true}
      - pwm.start: {pin: PA0, frequency: 1kHz, duty_cycle: 50%, tolerance: 0ns, handle: pwm}
      - delay: {duration: 20us}
      - pwm.stop: {handle: pwm}
      - delay: {duration: 300us}
      - gpio.capture.stop: {handle: cap, save_as: trace}
"""
    )
    trace = run(source).observation("test", 1, "trace")
    assert isinstance(trace, Samples) and trace.data == bytes([1]) * 20 + bytes(300)
