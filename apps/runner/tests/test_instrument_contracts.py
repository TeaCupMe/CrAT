"""Exercise the same capability boundaries using the DUT model and captured event fixtures."""

from dataclasses import dataclass, field, replace
from functools import partial
from hashlib import sha256
from pathlib import Path
from typing import Literal

import pytest

from crat_contracts.hardware import HardwareProfile, UsbUart
from crat_runner.bench import Bench, VirtualBench
from crat_runner.diagnostic import lab_requirements
from crat_runner.instruments import DriverError, SendDeadline
from crat_runner.replay import InputEvent, ReplayGpio, ReplayProbe, ReplayUart
from crat_runner.simulation import Simulation, VirtualDut
from crat_runner.supervisor import recover_bench
from crat_runner.virtual import VirtualGpio, VirtualInstrument
from crat_runner.virtual_uart import VirtualUart
from crat_scenario.check_hardware import read_document

PROFILE = read_document(
    Path(__file__).resolve().parents[3] / "examples/profiles/bluepill_basic.yaml", HardwareProfile
)
IMAGE = b"synthetic test data"
DIGEST = sha256(IMAGE).hexdigest()
BASE = 0x08000000


@dataclass
class MemoryTape:
    streams: dict[tuple[str, str], tuple[InputEvent, ...]] = field(
        default_factory=dict[tuple[str, str], tuple[InputEvent, ...]]
    )
    failure: tuple[str, str] | None = None
    expected: bytes = IMAGE

    def status(self, instrument: str, operation: str) -> None:
        if self.failure == (instrument, operation):
            raise TimeoutError("private transport detail")

    def readback(self) -> bytes:
        return self.expected

    def events(self, instrument: str, channel: str) -> tuple[InputEvent, ...]:
        return self.streams[instrument, channel]


class Rig:
    """Replace the source of test stimuli only. Assertions use the public Bench contracts."""

    def __init__(self, replay: bool):
        lab = lab_requirements(PROFILE)
        virtual = VirtualBench(PROFILE, lab, Simulation(uart_capacity=2, edge_capacity=1))
        self.tape = MemoryTape()
        self.dut: VirtualDut = virtual.dut
        self.bench: Bench = virtual
        if replay:
            serial = PROFILE.instruments["serial"]
            assert isinstance(serial, UsbUart)
            self.bench = Bench(
                self.dut.clock,
                virtual.bindings,
                {
                    "probe": ReplayProbe(self.dut, "probe", virtual.platform, self.tape),
                    "host_gpio": ReplayGpio(self.dut, "host_gpio", {"BCM27": "PA5"}, self.tape),
                    "serial": ReplayUart(self.dut, "serial", "USART1", serial.modes, self.tape),
                },
                lab,
            )

    def driver(self, role: str) -> VirtualInstrument:
        device = self.bench.drivers[role]
        assert isinstance(device, VirtualInstrument) and device.info.virtual
        return device

    def supply(self, kind: Literal["gpio", "uart"], data: bytes, first: int) -> None:
        channel, name = ("BCM27", "host_gpio") if kind == "gpio" else ("USART1", "serial")
        dev = self.driver(name)
        samples = tuple(InputEvent(first + i, i + 1, value) for i, value in enumerate(data))
        if isinstance(dev, (ReplayGpio, ReplayUart)):
            self.tape.streams[name, channel] = samples
            if isinstance(dev, ReplayGpio):
                dev.replay(channel)
            else:
                dev.replay()
        elif isinstance(dev, VirtualUart):
            dev.inject(data, first_ns=first, interval_ns=1)
        else:
            assert isinstance(dev, VirtualGpio)
            for event in samples:
                self.dut.clock.schedule(
                    event.at_ns, partial(self.dut.set_level, "PA5", bool(event.value))
                )


@pytest.fixture(params=[False, True], ids=["virtual", "recorded"])
def rig(request: pytest.FixtureRequest) -> Rig:
    return Rig(request.param)


def test_lifecycle_identification_and_readback(rig: Rig):
    bench = rig.bench
    with pytest.raises(DriverError, match="not_initialized"):
        bench.programmer.identify_target()
    with bench:
        assert bench.programmer.identify_target() == PROFILE.target.platform
        for address, checksum in [(BASE + 4, DIGEST), (BASE, "0" * 64)]:
            with pytest.raises(ValueError):
                bench.programmer.flash(IMAGE, address=address, sha256=checksum)
        bench.programmer.flash(IMAGE, address=BASE, sha256=DIGEST)
        assert rig.dut.in_reset
        bench.programmer.verify(IMAGE, address=BASE)
        with pytest.raises(DriverError, match="readback_mismatch"):
            bench.programmer.verify(b"different", address=BASE)
        bench.reset()
        assert not rig.dut.in_reset
    bench.close()
    assert rig.dut.in_reset
    with pytest.raises(DriverError, match="not_initialized"):
        bench.read("PA5")
    assert recover_bench(bench)


def test_deadline_includes_final_byte_and_preserves_late_input(rig: Rig):
    with rig.bench as bench:
        uart = bench.uart("USART1")
        pending = uart.receive(until=b"\r\n")
        rig.supply("uart", b"\r\n", 10)
        before = pending.wait(10)
        assert before.status == "timeout" and before.data == b"\r"
        bench.clock.wait_until(11)
        late = uart.flush()
        assert late.status == "flushed" and late.data == b"\n"
        pending = uart.receive(length=2)
        rig.supply("uart", b"\0\xff", 12)
        result = pending.wait(13)
        assert result.status == "received" and result.data == b"\0\xff"
        assert result.quality.complete and result.byte_times_ns == (12, 13)
        assert result.end_ns == 13 and result.clock_id == bench.clock.clock_id
        assert result.source.channel == "USART1" and result.source.instrument == "serial"


def test_uart_loss_is_partitioned_across_deadline(rig: Rig):
    with rig.bench as bench:
        uart = bench.uart("USART1")
        pending = uart.receive(length=5)
        rig.supply("uart", b"ABCDE", 1)
        bench.clock.wait_until(8)
        first = pending.wait(3)
        late = uart.flush()
        assert first.data == b"AB" and late.data == b""
        for part, begin, end in ((first, 3, 3), (late, 4, 5)):
            assert part.status == "incomplete" and not part.quality.complete
            assert part.quality.buffer_overflow and part.quality.lost_events == end - begin + 1
            assert part.first_loss_ns == begin and part.last_loss_ns == end
            assert part.start_ns <= begin <= end <= part.end_ns
        assert uart.flush().quality.complete


def test_uart_partial_send_only_counts_complete_frames(rig: Rig):
    with rig.bench as bench:
        uart = bench.uart("USART1")
        for deadline, prefix in ((86_805, b""), (86_806, b"A")):
            start = bench.clock.now_ns
            with pytest.raises(SendDeadline) as caught:
                uart.send(b"AB", deadline_ns=start + deadline)
            sent = caught.value.transmission
            assert sent.data == prefix and sent.end_ns <= start + deadline
            assert bench.clock.now_ns == start + deadline


def test_gpio_capture_preserves_edges_and_reports_overflow(rig: Rig):
    with rig.bench as bench:
        capture = bench.capture("PA5")
        with pytest.raises(DriverError, match="busy"):
            bench.capture("PA5")
        rig.supply("gpio", bytes([1, 0, 1]), 4)
        bench.clock.wait_until(6)
        trace = capture.stop()
        assert [(edge.at_ns, edge.level) for edge in trace.edges] == [(4, True)]
        assert trace.source.channel == "BCM27" and trace.source.instrument == "host_gpio"
        assert trace.clock_id == bench.clock.clock_id
        assert trace.quality.lost_events == 2 and trace.quality.buffer_overflow
        assert (trace.first_loss_ns, trace.last_loss_ns) == (5, 6)
        assert not trace.quality.complete and bench.read("PA5").value
        with pytest.raises(DriverError, match="inactive_capture"):
            capture.stop()


def test_safe_state_invalidates_scheduled_data_and_old_handles(rig: Rig):
    with rig.bench as bench:
        uart = bench.uart("USART1")
        old = uart.receive(length=1)
        rig.supply("uart", b"A", 10)
        rig.driver("serial").safe_state()
        serial = PROFILE.instruments["serial"]
        assert isinstance(serial, UsbUart)
        uart.configure(serial.modes[0])
        current = uart.receive(length=1)
        with pytest.raises(DriverError, match="inactive_receiver"):
            old.wait(10)
        assert current.wait(10).status == "timeout"
        rig.supply("uart", b"B", 11)
        assert uart.receive(length=1).wait(11).data == b"B"


@pytest.mark.parametrize("role", ["serial", "host_gpio", "probe"])
def test_disconnect_is_not_dut_silence_and_requires_recovery(rig: Rig, role: str):
    bench = rig.bench
    with bench:
        receiver = bench.uart("USART1").receive(length=1)
        capture = bench.capture("PA5")
        rig.driver(role).disconnect()
        with pytest.raises(DriverError, match="disconnected"):
            if role == "serial":
                receiver.wait(10)
            elif role == "host_gpio":
                capture.stop()
            else:
                bench.reset()
    assert not recover_bench(bench)
    rig.driver(role).reconnect()
    assert recover_bench(bench)
    with bench:
        assert bench.capture("PA5").stop().quality.complete
        assert bench.uart("USART1").flush().quality.complete


def test_cancellation_attempts_every_driver_after_failure(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
):
    with rig.bench as bench:
        capture = bench.capture("PA5")
        receiver = bench.uart("USART1").receive(length=1)

        def fail() -> None:
            raise DriverError("probe", "cancel", "fixture")

        with monkeypatch.context() as patch:
            patch.setattr(rig.driver("probe"), "cancel", fail)
            with pytest.raises(DriverError, match="fixture"):
                bench.cancel()
        with pytest.raises(DriverError, match="inactive_capture"):
            capture.stop()
        with pytest.raises(DriverError, match="inactive_receiver"):
            receiver.wait(10)


def test_unexpected_instrument_is_not_initialized(rig: Rig):
    probe = rig.driver("probe")
    probe.info = replace(probe.info, instrument="other")
    with pytest.raises(DriverError, match="instrument_mismatch"), rig.bench:
        pytest.fail("wrong probe")
    with pytest.raises(DriverError, match="not_initialized"):
        rig.bench.programmer.identify_target()


@pytest.mark.parametrize("bad", [InputEvent(2, 3, 1), InputEvent(0, 2, 1), InputEvent(2, 2, 256)])
def test_replay_never_presents_malformed_events_as_a_timeout(bad: InputEvent):
    rig = Rig(True)
    with rig.bench:
        serial = rig.driver("serial")
        assert isinstance(serial, ReplayUart)
        rig.tape.streams["serial", "USART1"] = (InputEvent(1, 1, 42), bad)
        with pytest.raises(DriverError, match="invalid_event_stream"):
            serial.replay()
        rig.dut.clock.wait_until(10)
        assert not serial.flush().data


@pytest.mark.parametrize(
    ("instrument", "action"),
    [
        ("serial", "receive_result"),
        ("host_gpio", "stop"),
        ("probe", "verify"),
    ],
)
def test_transport_timeout_is_a_driver_error(instrument: str, action: str):
    rig = Rig(True)
    rig.tape.failure = instrument, action
    with rig.bench as bench:
        with pytest.raises(DriverError) as caught:
            if instrument == "serial":
                bench.uart("USART1").receive(length=1).wait(10)
            elif instrument == "host_gpio":
                bench.capture("PA5").stop()
            else:
                bench.programmer.flash(IMAGE, address=BASE, sha256=DIGEST)
        error = caught.value
        assert (error.instrument, error.operation, error.reason) == (
            instrument,
            action,
            "transport_error",
        )
        assert "private transport detail" not in str(error)
    assert not recover_bench(rig.bench)
    rig.tape.failure = None
    rig.driver(instrument).reconnect()
    assert recover_bench(rig.bench)


def test_recovery_refuses_stale_diagnosis_and_can_retry():
    rig = Rig(True)
    rig.tape.failure = "serial", "safe_state"
    assert not recover_bench(rig.bench)
    assert rig.dut.in_reset
    assert not rig.driver("serial").discover()
    rig.tape.failure = None
    rig.driver("serial").reconnect()
    assert recover_bench(rig.bench)


def test_fixture_readback_cannot_succeed_on_another_recording():
    rig = Rig(True)
    rig.tape.expected = b"mismatched"
    with rig.bench as bench:
        with pytest.raises(DriverError, match="readback_mismatch"):
            bench.programmer.flash(IMAGE, address=BASE, sha256=DIGEST)
        assert rig.dut.in_reset and not rig.dut.programmed


def test_cancel_while_waiting_never_looks_like_a_timeout(rig: Rig):
    with rig.bench as bench:
        receiver = bench.uart("USART1").receive(length=1)
        rig.dut.clock.schedule(5, receiver.cancel)
        with pytest.raises(DriverError, match="inactive_receiver"):
            receiver.wait(10)


def test_events_from_an_earlier_gpio_connection_cannot_leak_into_diagnostics():
    rig = Rig(True)
    with rig.bench as bench:
        gpio = rig.driver("host_gpio")
        rig.supply("gpio", b"\x01", 10)
        gpio.disconnect()
        gpio.reconnect()
        bench.clock.wait_until(10)
        gpio.initialize()
        assert not bench.read("PA5").value
