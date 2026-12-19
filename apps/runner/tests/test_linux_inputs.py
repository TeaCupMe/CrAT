"""In-memory transports only. No hardware discovery is necessary for these tests."""

import os
import sys
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from crat_contracts.hardware import HardwareProfile
from crat_runner.bench_map import BenchMap, Inventory
from crat_runner.instruments import (
    BlockReception,
    DigitalInput,
    DigitalOutput,
    DriverError,
    Edge,
    EdgeDetection,
    SendDeadline,
    Uart,
)
from crat_runner.linux_devices import MODE, LinuxGpio, LinuxUart
from crat_runner.linux_inputs import bind_inputs
from crat_runner.linux_transport import LineEvent
from crat_scenario.check_hardware import read_document

EXAMPLES = Path(__file__).resolve().parents[3] / "examples"
MAP = BenchMap.model_validate_json((EXAMPLES / "bench/pi3-map.json").read_bytes())
BOARD = read_document(EXAMPLES / "profiles/blackpill_basic.yaml", HardwareProfile)
SAMPLE = Inventory.model_validate_json((EXAMPLES / "bench/synthetic-inventory.json").read_bytes())


@dataclass
class Clock:
    now_ns: int = 100
    clock_id: str = "fixture"

    def wait_until(self, deadline_ns: int) -> None:
        self.now_ns = max(self.now_ns, deadline_ns)


class Fake:
    def __init__(self) -> None:
        self.clock = Clock()
        self.allowed = True
        self.present = True
        self.closed = 0
        self.level = False
        self.queue: list[LineEvent] = []
        self.received: list[tuple[int, bytes]] = []
        self.sent = bytearray()
        self.counters: tuple[int, ...] | None = (0, 0, 0, 0, 0)
        self.draining = False
        self.stalled = False

    def close(self) -> None:
        self.closed += 1

    def uart(self) -> LinuxUart:
        uart = LinuxUart(
            "serial",
            self.clock,
            connect=lambda: self,
            authorize=lambda: self.allowed,
            present=lambda: self.present,
        )
        uart.initialize()
        uart.configure(MODE)
        return uart

    def gpio(self) -> LinuxGpio:
        gpio = LinuxGpio(
            "host_gpio",
            self.clock,
            connect=lambda: self,
            authorize=lambda: self.allowed,
            present=lambda: self.present,
        )
        gpio.initialize()
        return gpio

    def read(self, deadline: int) -> bytes:
        if self.received and self.received[0][0] <= deadline:
            at, data = self.received.pop(0)
            self.clock.wait_until(at)
            return data
        self.clock.wait_until(deadline)
        return b""

    def configure(self) -> None:
        pass

    def errors(self) -> tuple[int, ...] | None:
        return self.counters

    def write(self, data: bytes, deadline: int) -> int:
        if self.stalled:
            self.clock.wait_until(deadline)
            return 0
        self.sent.extend(data[:2])
        self.clock.now_ns += 1
        return len(data[:2])

    def pending(self) -> int:
        return int(self.draining)

    def value(self) -> bool:
        return self.level

    def events(self, deadline: int) -> list[LineEvent]:
        if self.queue and self.queue[0].at_ns <= deadline:
            event = self.queue.pop(0)
            self.clock.wait_until(event.at_ns)
            return [event]
        self.clock.wait_until(deadline)
        return []


def test_bind_inputs_requires_external_admission_before_live_discovery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    guard = Mock(side_effect=AssertionError("Hardware access"))
    monkeypatch.setattr("crat_runner.linux_inputs.text", guard)
    _, drivers = bind_inputs(BOARD, MAP, SAMPLE, authorize=lambda: False)
    assert set(drivers) == {"serial", "host_gpio"}
    assert isinstance(drivers["serial"], Uart)
    assert isinstance(drivers["host_gpio"], (DigitalInput, EdgeDetection))
    assert not isinstance(drivers["host_gpio"], DigitalOutput)
    for driver in drivers.values():
        assert not driver.discover() and not driver.info.virtual
        with pytest.raises(DriverError, match="not_admitted"):
            driver.initialize()
        driver.close()
    guard.assert_not_called()


def test_accept_legacy_pa5_and_reject_duplicate_bcm27() -> None:
    legacy = BOARD.model_copy(deep=True, update={"id": "blackpill_basic"})
    legacy.connections["PA5"] = legacy.connections.pop("PA1")
    _, drivers = bind_inputs(legacy, MAP, SAMPLE, authorize=lambda: False)
    assert set(drivers) == {"serial", "host_gpio"}
    legacy.connections["PA1"] = legacy.connections["PA5"]
    with pytest.raises(ValueError):
        bind_inputs(legacy, MAP, SAMPLE, authorize=lambda: False)


@pytest.mark.parametrize("change", ["pin", "port", "access", "identity", "duplicate", "profile"])
def test_reject_changed_map_without_hardware(change: str) -> None:
    mapping = MAP.model_copy(deep=True)
    snapshot = SAMPLE.model_copy(deep=True)
    profile = BOARD
    if change == "pin":
        mapping.gpio.observe[:] = ["BCM17"]
    elif change == "port":
        snapshot.usb_candidates.serial[0] = snapshot.usb_candidates.serial[0].model_copy(
            update={"port": "1-1.7"}
        )
    elif change == "access":
        snapshot.usb_access.pop("serial")
    elif change == "identity":
        snapshot.gpio_info.clear()
    elif change == "duplicate":
        snapshot.usb_candidates.serial.append(snapshot.usb_candidates.serial[0])
    else:
        profile = BOARD.model_copy(deep=True)
        profile.connections.pop("PA1")
    with pytest.raises(ValueError):
        bind_inputs(profile, mapping, snapshot, authorize=lambda: False)


def test_uart_binary_blocks_remainders_and_absolute_deadline() -> None:
    adapter = Fake()
    uart = adapter.uart()
    pending = uart.receive(until=b"\r\n")
    adapter.received = [(105, b"\0A\r"), (110, b"\nZ"), (120, b"LATE")]
    sent = uart.send(b"HELLO", deadline_ns=104)
    assert sent.end_ns == 103 and sent.data == adapter.sent == b"HELLO"
    assert sent.quality.timing_uncertainty_ns is None
    assert "host_tx_queue_empty" in sent.quality.warnings
    response = pending.wait(110)
    assert response.data == b"\0A\r\n" and response.status == "received"
    assert response.byte_times_ns == (105, 105, 105, 110)
    assert isinstance(response, BlockReception) and response.block_sizes == (3, 1)
    assert response.quality.timing_uncertainty_ns is None and response.quality.complete
    assert "host_block_timestamps" in response.quality.warnings
    tail = uart.receive(length=2).wait(119)
    assert tail.data == b"Z" and tail.status == "timeout" and tail.end_ns == 119
    assert isinstance(tail, BlockReception) and tail.block_sizes == (1,)
    adapter.clock.wait_until(120)
    assert uart.flush().data == b"LATE"
    uart.safe_state()
    uart.close()
    assert adapter.closed == 1


def test_late_host_read_is_not_a_timely_byte(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = Fake()
    uart = adapter.uart()

    def delayed(deadline: int) -> bytes:
        adapter.clock.wait_until(deadline + 1)
        return b"late"

    pending = uart.receive(length=1)
    with monkeypatch.context() as patch:
        patch.setattr(adapter, "read", delayed)
        result = pending.wait(111)
    assert result.status == "timeout" and result.data == b""
    assert uart.flush().data == b"late"


@pytest.mark.parametrize("failure", ["missing", "overrun", "capacity"])
def test_input_loss_is_never_a_dut_timeout(failure: str) -> None:
    adapter = Fake()
    uart = adapter.uart()
    pending = uart.receive(until=b"\n")
    if failure == "missing":
        adapter.counters = None
    elif failure == "overrun":
        adapter.counters = (0, 1, 0, 0, 0)
    else:
        adapter.received = [(103, b"x" * 65537)]
    result = pending.wait(110)
    assert result.status == "incomplete" and not result.quality.complete
    if failure == "capacity":
        assert result.quality.lost_events == 1 and result.quality.buffer_overflow
        assert len(result.data) == 65536
    else:
        assert result.quality.lost_events is None


def test_accepted_bytes_do_not_become_a_guessed_prefix() -> None:
    adapter = Fake()
    uart = adapter.uart()
    adapter.stalled = True
    with pytest.raises(SendDeadline) as deadline:
        uart.send(b"A", deadline_ns=110)
    assert not deadline.value.transmission.data and not adapter.sent
    adapter.stalled = False
    adapter.draining = True
    with pytest.raises(DriverError, match="tx_end_unconfirmed"):
        uart.send(b"AB", deadline_ns=120)
    assert adapter.sent == b"AB" and adapter.closed == 1


def test_duplex_busy_cancel_revoke_and_disconnect() -> None:
    adapter = Fake()
    uart = adapter.uart()
    with pytest.raises(ValueError):
        uart.configure(MODE.model_copy(update={"baudrate": 9600}))
    pending = uart.receive(length=1)
    with pytest.raises(DriverError, match="busy"):
        uart.flush()
    with pytest.raises(DriverError, match="busy"):
        uart.receive(length=1)
    uart.cancel()
    with pytest.raises(DriverError, match="inactive_receiver"):
        pending.wait(100)
    adapter.allowed = False
    with pytest.raises(DriverError, match="binding_changed"):
        uart.send(b"X", deadline_ns=102)
    assert not adapter.sent and adapter.closed == 1
    adapter.allowed = True
    uart.initialize()
    uart.configure(MODE)
    pending = uart.receive(length=1)
    adapter.present = False
    with pytest.raises(DriverError, match="binding_changed"):
        pending.wait(105)
    assert adapter.closed == 2


def test_gpio_sample_capture_and_cancel() -> None:
    adapter = Fake()
    pin = adapter.gpio()
    with pytest.raises(DriverError, match="channel_not_bound"):
        pin.read("BCM26")
    watch = pin.capture("BCM27")
    with pytest.raises(DriverError, match="busy"):
        pin.capture("BCM27")
    adapter.queue = [LineEvent(101, True, 1), LineEvent(102, False, 2)]
    adapter.clock.now_ns = 110
    assert not pin.read("BCM27").value
    trace = watch.stop()
    assert trace.edges == (Edge(101, True), Edge(102, False))
    assert trace.quality.complete and trace.quality.timing_uncertainty_ns is None
    assert trace.source.channel == "BCM27" and not trace.initial
    next_watch = pin.capture("BCM27")
    pin.cancel()
    with pytest.raises(DriverError, match="inactive_capture"):
        next_watch.stop()
    pin.close()
    pin.close()
    assert adapter.closed == 1


def test_gpio_timeout_keeps_edges_of_other_polarity() -> None:
    adapter = Fake()
    pin = adapter.gpio()
    adapter.queue = [LineEvent(101, True, 1), LineEvent(104, False, 2)]
    result = pin.wait_edge("BCM27", "falling", 103)
    assert result.edges == (Edge(101, True),) and result.end_ns == 103
    adapter.level = True
    assert pin.wait_edge("BCM27", "both", 104).edges == (Edge(104, False),)


def test_gpio_sequence_loss_is_bracketed() -> None:
    adapter = Fake()
    pin = adapter.gpio()
    adapter.queue = [LineEvent(104, True, 3)]
    trace = pin.wait_edge("BCM27", "rising", 110)
    assert trace.edges == (Edge(104, True),) and trace.end_ns == 104
    assert not trace.quality.complete and trace.quality.lost_events == 2
    assert (trace.first_loss_ns, trace.last_loss_ns) == (100, 104)


@pytest.mark.parametrize("issue", ["timestamp", "sequence", "level", "disconnect"])
def test_gpio_unusable_event_is_technical(issue: str, monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = Fake()
    pin = adapter.gpio()
    watch = pin.capture("BCM27")
    if issue == "disconnect":
        monkeypatch.setattr(adapter, "events", Mock(side_effect=OSError))
    else:
        adapter.queue = [
            LineEvent(
                99 if issue == "timestamp" else 101,
                issue != "level",
                0 if issue == "sequence" else 1,
            )
        ]
    adapter.clock.now_ns = 110
    with pytest.raises(DriverError):
        watch.stop()
    assert adapter.closed == 1


def test_pty_high_level_send_and_received_block() -> None:
    if sys.platform != "linux":
        pytest.skip("Linux PTY")
    else:
        from crat_runner.linux_transport import LinuxClock, Terminal

        master, slave = os.openpty()
        clock = LinuxClock()
        uart = LinuxUart(
            "serial",
            clock,
            connect=lambda: Terminal(slave),
            authorize=lambda: True,
            present=lambda: True,
        )
        try:
            os.set_blocking(master, False)
            uart.initialize()
            uart.configure(MODE)
            pending = uart.receive(until=b"\r\n")
            tx = uart.send(b"ON\r\n", deadline_ns=clock.now_ns + 1_000_000_000)
            assert os.read(master, 8) == tx.data == b"ON\r\n"
            os.write(master, b"OK\r\n")
            reply = pending.wait(clock.now_ns + 1_000_000_000)
            assert reply.data == b"OK\r\n"
            assert reply.status == "incomplete"
            assert "loss_detection_unavailable" in reply.quality.warnings
        finally:
            uart.close()
            os.close(master)


def test_changed_inventory_prevents_open(monkeypatch: pytest.MonkeyPatch) -> None:
    # Force the Linux branch with an entirely synthetic namespace. Never open a node.
    from crat_runner import linux_inputs as system

    changed = SAMPLE.model_copy(deep=True)
    changed.usb_candidates.serial[0].tty[:] = ["ttyUSB9"]
    collect = Mock(return_value=(changed, "not_requested"))
    forbidden = Mock(side_effect=AssertionError("opening an unverified device"))
    monkeypatch.setattr(system.PiInventory, "collect", collect)
    monkeypatch.setattr(system, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setattr(
        system,
        "os",
        SimpleNamespace(geteuid=lambda: 65534, uname=lambda: SimpleNamespace(machine="aarch64")),
    )
    monkeypatch.setattr(
        "crat_runner.linux_inputs._Session._signature", Mock(return_value=("stable",))
    )
    monkeypatch.setattr(system, "pinned", forbidden)
    monkeypatch.setattr(
        system, "text", Mock(side_effect=['ID=ubuntu\nVERSION_ID="24.04"', SAMPLE.host])
    )
    _, drivers = bind_inputs(BOARD, MAP, SAMPLE, authorize=lambda: True)
    with pytest.raises(DriverError, match="open_failed"):
        drivers["serial"].initialize()
    collect.assert_called_once_with(SAMPLE.host, SAMPLE.os, False, inputs_only=True)
    forbidden.assert_not_called()


def test_failed_authorization_during_an_active_receive_closes_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    adapter = Fake()
    uart = adapter.uart()

    def revoke(deadline: int) -> bytes:
        adapter.allowed = False
        adapter.clock.wait_until(deadline)
        return b"response"

    monkeypatch.setattr(adapter, "read", revoke)
    with pytest.raises(DriverError, match="admission_revoked"):
        uart.receive(length=1).wait(200)
    assert adapter.closed == 1 and not uart.buffer


def test_equal_timestamp_reads_stay_separate_when_split_between_operations() -> None:
    adapter = Fake()
    uart = adapter.uart()
    adapter.received = [(101, b"ab"), (101, b"cde")]
    head = uart.receive(length=3).wait(110)
    assert isinstance(head, BlockReception) and head.block_sizes == (2, 1)
    assert head.byte_times_ns == (101, 101, 101)
    rest = uart.flush()
    assert isinstance(rest, BlockReception) and rest.block_sizes == (2,)
    assert rest.data == b"de" and rest.byte_times_ns == (101, 101)
    assert isinstance(uart.flush(), BlockReception)
