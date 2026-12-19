import hashlib
import json
from pathlib import Path
from uuid import UUID

import pytest

from crat_contracts.attempts import VersionRef
from crat_contracts.hardware import HardwareProfile, PinNeed
from crat_runner.bench import Bench, VirtualBench
from crat_runner.cli import main
from crat_runner.diagnostic import diagnose, lab_requirements
from crat_runner.instruments import DriverError, Reception, Trace
from crat_runner.simulation import Failure, Firmware, Simulation
from crat_runner.virtual import VirtualProgrammer
from crat_runner.virtual_uart import VirtualUart
from crat_scenario import load_scenario
from crat_scenario.check_hardware import read_document
from crat_scenario.hardware import HardwareError

EXAMPLES = Path(__file__).resolve().parents[3] / "examples"
PROFILE = EXAMPLES / "profiles/bluepill_basic.yaml"
MS = 1_000_000
IMAGE = b"fixture"


@pytest.fixture
def profile() -> HardwareProfile:
    return read_document(PROFILE, HardwareProfile)


def test_lab_output_follows_published_wiring(profile: HardwareProfile) -> None:
    black = read_document(EXAMPLES / "profiles/blackpill_basic.yaml", HardwareProfile)
    legacy = black.model_copy(deep=True, update={"id": "blackpill_basic"})
    legacy.connections["PA5"] = legacy.connections.pop("PA1")
    for board, pin in ((profile, "PA5"), (legacy, "PA5"), (black, "PA1")):
        result = diagnose(board, "normal")
        assert result["status"] == "ok"
        assert result["gpio"]["pin"] == pin


def make(profile: HardwareProfile, model: Simulation | None = None) -> VirtualBench:
    return VirtualBench(profile, lab_requirements(profile), model)


def program(bench: Bench, image: bytes = IMAGE) -> None:
    bench.programmer.flash(image, address=0x08000000, sha256=hashlib.sha256(image).hexdigest())
    bench.reset()
    bench.clock.wait_until(bench.clock.now_ns + 1000 * MS)


def exchange(bench: Bench, command: bytes) -> tuple[Reception, Trace]:
    port = bench.uart("USART1")
    port.flush()
    reader = port.receive(until=b"\r\n")
    capture = bench.capture("PA5")
    tx = port.send(command + b"\r\n")
    bench.clock.wait_until(tx.end_ns + 200 * MS)
    trace = capture.stop()
    return reader.wait(tx.end_ns + 500 * MS), trace


def test_first_lab_bindings_and_timing(profile: HardwareProfile) -> None:
    lab = load_scenario(EXAMPLES / "scenarios/uart_gpio_control.yaml")
    with VirtualBench(profile, lab.requirements) as bench:
        assert all(d.info.virtual for d in bench.drivers.values())
        program(bench)
        port = bench.uart("USART1")
        reader = port.receive(until=b"\r\n")
        capture = bench.capture("PA5")
        tx = port.send(b"ON\r\n")
        bench.clock.wait_until(tx.end_ns + 100 * MS)
        sample = bench.read("PA5")
        assert sample.value and sample.start_ns == tx.end_ns + 100 * MS
        assert sample.source.channel == "BCM27"
        bench.clock.wait_until(tx.end_ns + 200 * MS)
        trace = capture.stop()
        reply = reader.wait(tx.end_ns + 500 * MS)
        assert bench.clock.now_ns == tx.end_ns + 200 * MS
        assert reply.data == b"OK\r\n" and reply.status == "received"
        assert reply.byte_times_ns[-1] == reply.end_ns == tx.end_ns + 5 * MS
        assert len(reply.byte_times_ns) == len(reply.data)
        assert tx.clock_id == reply.clock_id == sample.clock_id == trace.clock_id
        assert not trace.initial and trace.quality.complete
        assert [(e.at_ns, e.level) for e in trace.edges] == [(tx.end_ns + 2 * MS, True)]
        hardware = bench.hardware(VersionRef(id=UUID(int=1), version=1, sha256="a" * 64))
        assert {i.instrument: i.channels for i in hardware.instruments} == {
            "host_gpio": ("BCM27",),
            "serial": ("USART1",),
            "probe": ("SWD", "NRST"),
        }
        assert all(i.driver.startswith("virtual.") for i in hardware.instruments)
    assert bench.dut.in_reset
    with pytest.raises(DriverError, match="not_initialized"):
        bench.read("PA5")


def test_idempotence_and_state_across_commands(profile: HardwareProfile) -> None:
    with make(profile) as bench:
        program(bench)
        for command, reply, initial, edges in [
            (b"STATUS", b"OFF", False, []),
            (b"ON", b"OK", False, [True]),
            (b"ON", b"OK", True, []),
            (b"STATUS", b"ON", True, []),
            (b"INVALID", b"ERROR", True, []),
            (b"OFF", b"OK", True, [False]),
            (b"OFF", b"OK", False, []),
            (b"INVALID", b"ERROR", False, []),
        ]:
            response, trace = exchange(bench, command)
            assert response.data == reply + b"\r\n"
            assert trace.initial == initial and [e.level for e in trace.edges] == edges
        exchange(bench, b"ON")
        bench.reset()
        assert not bench.read("PA5").value


@pytest.mark.parametrize(
    ("firmware", "command", "reply", "level"),
    [
        (Firmware.REFERENCE, b"ON", b"OK\r\n", True),
        (Firmware.PARTIAL, b"BAD", b"", False),
        (Firmware.FAKE, b"ON", b"OK\r\n", False),
        (Firmware.EMPTY, b"ON", b"", False),
    ],
)
def test_dut_fault_is_not_instrument_failure(
    profile: HardwareProfile, firmware: Firmware, command: bytes, reply: bytes, level: bool
) -> None:
    with make(profile, Simulation(firmware=firmware)) as bench:
        program(bench)
        rx, trace = exchange(bench, command)
        assert rx.data == reply and bench.read("PA5").value == level
        assert rx.status == ("received" if reply else "timeout")
        assert rx.quality.complete and trace.quality.complete


def test_selective_silence_does_not_undo_level(profile: HardwareProfile) -> None:
    with make(profile, Simulation(silent_commands=frozenset({2}))) as bench:
        program(bench)
        assert exchange(bench, b"ON")[0].status == "received"
        rx, trace = exchange(bench, b"OFF")
        assert rx.status == "timeout" and rx.quality.complete
        assert trace.initial and not trace.edges[-1].level


@pytest.mark.parametrize("delay", [500, 502])
def test_deadline_is_inclusive_and_late_data_retained(profile: HardwareProfile, delay: int) -> None:
    with make(profile, Simulation(reply_end_ns=delay * MS)) as bench:
        program(bench)
        rx, _ = exchange(bench, b"ON")
        if delay == 500:
            assert rx.status == "received" and rx.end_ns == rx.deadline_ns
        else:
            assert rx.status == "timeout" and rx.quality.complete
            bench.clock.wait_until(bench.clock.now_ns + 2 * MS)
            assert bench.uart("USART1").flush().data == b"OK\r\n"


def test_binary_and_partial_reply(profile: HardwareProfile) -> None:
    with make(profile) as bench:
        port = bench.uart("USART1")
        assert isinstance(port, VirtualUart)
        read = port.receive(length=4)
        port.inject(b"A\r\nB", first_ns=1, interval_ns=1)
        assert read.wait(4).data == b"A\r\nB"
        read = port.receive(until=b"\r\n")
        port.inject(b"OK\r\n", first_ns=497 * MS, interval_ns=2 * MS)
        bench.clock.wait_until(600 * MS)
        result = read.wait(500 * MS)
        assert result.status == "timeout" and result.data == b"OK"
        assert result.byte_times_ns == (497 * MS, 499 * MS)
        assert port.flush().data == b"\r\n"
        assert bench.clock.now_ns == 600 * MS


def test_loss_is_visible_even_if_level_is_correct(profile: HardwareProfile) -> None:
    with make(profile, Simulation(lost_edges=frozenset({1}))) as bench:
        program(bench)
        _, trace = exchange(bench, b"ON")
        assert not trace.edges and bench.read("PA5").value
        assert not trace.quality.complete and trace.quality.lost_events == 1
        assert trace.first_loss_ns == trace.last_loss_ns and trace.first_loss_ns is not None
        assert trace.start_ns < trace.first_loss_ns < trace.end_ns
        assert exchange(bench, b"OFF")[1].quality.complete


def test_buffer_limits(profile: HardwareProfile) -> None:
    with make(profile, Simulation(edge_capacity=1, uart_capacity=2)) as bench:
        capture = bench.capture("PA5")
        bench.dut.set_level("PA5", True)
        bench.dut.set_level("PA5", False)
        trace = capture.stop()
        assert len(trace.edges) == 1 and trace.quality.buffer_overflow
        port = bench.uart("USART1")
        assert isinstance(port, VirtualUart)
        reader = port.receive(length=4)
        port.inject(b"ABCD", first_ns=0)
        bench.clock.wait_until(10)
        rx = reader.wait(10)
        assert rx.status == "incomplete" and rx.data == b"AB"
        assert rx.quality.buffer_overflow and rx.quality.lost_events == 2


def test_programmer_bounds_integrity_and_erase(profile: HardwareProfile) -> None:
    with make(profile) as bench:
        probe = bench.programmer
        assert isinstance(probe, VirtualProgrammer)
        program(bench, b"x" * 65536)
        probe.ram[100] = 10
        for image, address in [(b"", 0x08000000), (IMAGE, 0x08000001), (b"a" * 65537, 0x08000000)]:
            with pytest.raises(ValueError):
                probe.flash(image, address=address, sha256=hashlib.sha256(image).hexdigest())
        with pytest.raises(ValueError, match="SHA-256"):
            probe.flash(IMAGE, address=0x08000000, sha256="0" * 64)
        assert probe.flash_contents == b"x" * 65536
        program(bench)
        assert probe.flash_contents == IMAGE + b"\xff" * (65536 - len(IMAGE))
        assert not any(probe.ram)
        with pytest.raises(DriverError, match="readback_mismatch"):
            probe.verify(b"wrong", address=0x08000000)


def test_receiver_overflow_does_not_disable_command_parser(profile: HardwareProfile) -> None:
    with make(profile, Simulation(uart_capacity=2)) as bench:
        program(bench)
        rx, trace = exchange(bench, b"ON")
        assert trace.edges[0].level
        assert rx.data == b"OK" and rx.status == "incomplete"
        assert rx.quality.lost_events == 2
        assert rx.first_loss_ns is not None and rx.last_loss_ns is not None
        assert rx.byte_times_ns[-1] < rx.first_loss_ns < rx.last_loss_ns <= rx.end_ns


def test_reset_cancels_pending_replies_and_transitions(profile: HardwareProfile) -> None:
    with make(profile, Simulation(reply_end_ns=700 * MS, switch_delay_ns=600 * MS)) as bench:
        program(bench)
        port = bench.uart("USART1")
        port.send(b"ON\r\n")
        bench.reset()
        bench.clock.wait_until(bench.clock.now_ns + 5 * MS)
        reader = port.receive(until=b"\r\n")
        tx = port.send(b"STATUS\r\n")
        reply = reader.wait(tx.end_ns + 700 * MS)
        assert reply.data == b"OFF\r\n" and not bench.read("PA5").value
        assert reply.end_ns == tx.end_ns + 700 * MS


def test_profile_wiring_not_hardcoded(profile: HardwareProfile) -> None:
    raw = profile.model_dump(mode="json")
    raw["connections"]["PA5"][0]["channel"] = "BCM24"
    raw["instruments"]["adapter"] = raw["instruments"].pop("serial")
    raw["connections"]["USART1"][0]["instrument"] = "adapter"
    with make(HardwareProfile.model_validate(raw)) as bench:
        program(bench)
        rx, trace = exchange(bench, b"ON")
        assert rx.source.instrument == "adapter" and trace.source.channel == "BCM24"
        assert trace.edges[0].level


def test_failure_during_receive_cannot_turn_into_timeout(profile: HardwareProfile) -> None:
    with make(profile) as bench:
        rx = bench.uart("USART1").receive(length=1)
        bench.dut.clock.schedule(100, bench.devices["serial"].disconnect)
        with pytest.raises(DriverError, match="disconnected"):
            rx.wait(200)


def test_failed_verification_keeps_dut_in_reset(profile: HardwareProfile) -> None:
    rig = make(profile, Simulation(failure=Failure("probe", "verify")))
    with pytest.raises(DriverError, match="verify"), rig:
        program(rig)
    assert not rig.dut.programmed and rig.dut.in_reset


def test_bad_diagnosis_closes_previously_opened_devices(profile: HardwareProfile) -> None:
    rig = make(profile, Simulation(failure=Failure("host_gpio", "diagnose")))
    with pytest.raises(DriverError, match="diagnose"), rig:
        pytest.fail("Failed diagnosis must prevent access")
    with pytest.raises(DriverError, match="not_initialized"):
        rig.uart("USART1").flush()


def test_gpio_driving_and_cleanup(profile: HardwareProfile) -> None:
    needs = lab_requirements(profile)
    requirements = needs.model_copy(
        update={
            "requirements": (
                *needs.requirements,
                PinNeed(capability="digital_output", pins=("PA1",)),
            )
        }
    )
    with VirtualBench(profile, requirements, Simulation(firmware=Firmware.SELFTEST)) as bench:
        program(bench)
        bench.write("PA1", True)
        assert bench.read("PA5").value
        bench.release("PA1")
        assert not bench.dut.inputs
        bench.write("PA1", True)
        with pytest.raises(ValueError):
            bench.write("PA5", True)
    assert not bench.dut.inputs and bench.dut.in_reset


def test_wait_edge_and_cancel(profile: HardwareProfile) -> None:
    with make(profile) as bench:
        bench.dut.clock.schedule(5, lambda: bench.dut.set_level("PA5", True))
        assert bench.wait_edge("PA5", "rising", 10).end_ns == 5
        assert not bench.wait_edge("PA5", "falling", 10).edges
        capture = bench.capture("PA5")
        reader = bench.uart("USART1").receive(length=2)
        bench.cancel()
        with pytest.raises(DriverError, match="inactive_capture"):
            capture.stop()
        with pytest.raises(DriverError, match="inactive_receiver"):
            reader.wait(100)
        bench.capture("PA5").cancel()


def test_unplug_during_capture_and_recovery(profile: HardwareProfile) -> None:
    rig = make(profile)
    device = rig.devices["host_gpio"]
    with rig:
        capture = rig.capture("PA5")
        device.disconnect()
        with pytest.raises(DriverError, match="disconnected"):
            capture.stop()
    with pytest.raises(DriverError, match="unavailable"), rig:
        pytest.fail("Cannot reopen an unavailable instrument")
    device.reconnect()
    with rig:
        program(rig)
        assert exchange(rig, b"ON")[1].quality.complete


def test_invalid_profile_fails_before_use(profile: HardwareProfile) -> None:
    raw = profile.model_dump(mode="json")
    raw["connections"].pop("USART1")
    with pytest.raises(HardwareError, match="not_connected"):
        make(HardwareProfile.model_validate(raw))


@pytest.mark.parametrize(
    ("case", "outcome"),
    [
        ("normal", "ok"),
        ("silent", "dut_timeout"),
        ("lost-edge", "incomplete"),
        ("programmer-failure", "driver_error"),
        ("uart-failure", "driver_error"),
        ("gpio-failure", "driver_error"),
    ],
)
def test_cli_cases_are_deterministic(
    profile: HardwareProfile, case: str, outcome: str, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["virtual", "--profile", str(PROFILE), "--case", case]) == int(outcome != "ok")
    report = json.loads(capsys.readouterr().out)
    assert report["status"] == outcome
    assert report == json.loads(json.dumps(diagnose(profile, case)))


def test_nth_failure_cleans_up_remaining_instruments(profile: HardwareProfile) -> None:
    rig = make(profile, Simulation(failure=Failure("serial", "send", 2)))
    with pytest.raises(DriverError, match="injected_failure"), rig:
        program(rig)
        exchange(rig, b"ON")
        exchange(rig, b"OFF")
    assert rig.dut.in_reset and not rig.devices["serial"].discover()
