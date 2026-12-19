"""Timed UART bytes, with an independently armed reader and absolute deadlines."""

from __future__ import annotations

from bisect import bisect_right
from functools import partial
from typing import Literal

from crat_contracts.hardware import UartMode
from crat_contracts.measurements import Quality

from .instruments import DriverError, Reception, SendDeadline, Transmission
from .simulation import VirtualDut
from .virtual import VirtualInstrument


class PendingRead:
    def __init__(self, port: VirtualUart, until: bytes | None, length: int | None):
        self.port = port
        self.start = port.clock.now_ns
        self.until = until
        self.length = length

    def cancel(self) -> None:
        if self.port.reader is self:
            self.port.reader = None

    def _boundary(self, count: int) -> int | None:
        if self.length is not None:
            return self.length if count >= self.length else None
        assert self.until is not None
        index = self.port.buffer.find(self.until, 0, count)
        return index + len(self.until) if index >= 0 else None

    def wait(self, deadline_ns: int) -> Reception:
        port = self.port
        port.check_operation("wait")
        if port.reader is not self:
            raise DriverError(port.info.instrument, "wait", "inactive_receiver")
        if deadline_ns < self.start:
            raise ValueError("Срок предшествует запуску приёмника")
        try:
            port.clock.advance(deadline_ns, lambda: self._boundary(len(port.buffer)) is not None)
            port.check_operation("receive_result")
            if port.reader is not self:
                raise DriverError(port.info.instrument, "wait", "inactive_receiver")
            count = bisect_right(port.times, deadline_ns)
            boundary = self._boundary(count)
            return port.take(
                boundary or count, self.start, "received" if boundary else "timeout", deadline_ns
            )
        finally:
            self.cancel()


class VirtualUart(VirtualInstrument):
    def __init__(self, dut: VirtualDut, name: str, interface: str, modes: tuple[UartMode, ...]):
        super().__init__(dut, name, "virtual.usb_uart", frozenset({"uart"}))
        self.interface = interface
        self.modes = modes
        self.mode: UartMode | None = None
        self.buffer = bytearray()
        self.times: list[int] = []
        self.reader: PendingRead | None = None
        self._loss_times: list[int] = []
        self._epoch = 0
        self._last_rx_ns = 0
        self._generation = dut.generation

    @property
    def lost(self) -> int:
        return len(self._loss_times)

    def configure(self, mode: UartMode) -> None:
        self.check_operation("configure")
        if self.reader:
            raise DriverError(self.info.instrument, "configure", "busy")
        if mode not in self.modes:
            raise ValueError("Режим UART отсутствует в профиле")
        self.mode = mode

    def _ready(self, operation: str) -> UartMode:
        self.check_operation(operation)
        if self.mode is None:
            raise DriverError(self.info.instrument, operation, "not_configured")
        return self.mode

    def take(
        self,
        count: int,
        start: int,
        status: Literal["received", "timeout", "flushed"],
        deadline: int | None = None,
    ) -> Reception:
        times = tuple(self.times[:count])
        data = bytes(self.buffer[:count])
        del self.buffer[:count], self.times[:count]
        end = self.clock.now_ns
        if status == "received":
            end = times[-1]
        elif deadline is not None:
            end = deadline
        # A later overflow cannot invalidate a message already completed before it.
        lost = bisect_right(self._loss_times, end)
        if times:
            start = min(start, times[0])
        first = self._loss_times[0] if lost else None
        last = self._loss_times[lost - 1] if lost else None
        if first is not None:
            start = min(start, first)
            del self._loss_times[:lost]
        return Reception(
            source=self.source(self.interface),
            clock_id=self.clock.clock_id,
            start_ns=start,
            end_ns=end,
            status="incomplete" if lost else status,
            data=data,
            byte_times_ns=times,
            deadline_ns=deadline,
            first_loss_ns=first,
            last_loss_ns=last,
            quality=Quality(
                complete=not lost,
                lost_events=lost,
                buffer_overflow=bool(lost),
                timing_uncertainty_ns=0,
            ),
        )

    def flush(self) -> Reception:
        self._ready("flush")
        if self.reader:
            raise DriverError(self.info.instrument, "flush", "busy")
        return self.take(len(self.buffer), self.clock.now_ns, "flushed")

    def receive(self, *, until: bytes | None = None, length: int | None = None) -> PendingRead:
        self._ready("receive")
        if self.reader:
            raise DriverError(self.info.instrument, "receive", "busy")
        if (
            (until is None) == (length is None)
            or until == b""
            or (length is not None and length <= 0)
        ):
            raise ValueError("Нужен непустой разделитель или положительная длина")
        self.reader = PendingRead(self, until, length)
        return self.reader

    def _arrive(self, byte: int, epoch: int) -> None:
        if epoch != self._epoch or self.mode is None or not self.discover():
            return
        if len(self.buffer) >= self.dut.model.uart_capacity:
            if len(self._loss_times) >= 65536:
                raise DriverError(self.info.instrument, "receive", "loss_history_exhausted")
            self._loss_times.append(self.clock.now_ns)
            return
        self.buffer.append(byte)
        self.times.append(self.clock.now_ns)

    def inject(self, data: bytes, *, first_ns: int, interval_ns: int = 0) -> None:
        """Inject bytes from a test fixture, including partial or non-text messages."""
        self._ready("inject")
        if interval_ns < 0 or first_ns < self.clock.now_ns or len(data) > 65536:
            raise ValueError("Недопустимые параметры входного потока")
        for i, byte in enumerate(data):
            self.clock.schedule(
                first_ns + i * interval_ns, partial(self._arrive, byte, self._epoch)
            )

    def send(self, data: bytes, *, deadline_ns: int | None = None) -> Transmission:
        mode = self._ready("send")
        if not 0 < len(data) <= 65536:
            raise ValueError("Размер передачи UART вне допустимого диапазона")
        # Half-bit units preserve the 1.5 stop-bit mode without floating-point time.
        halves = (
            2 * (1 + mode.data_bits + int(mode.parity != "none"))
            + {"1": 2, "1.5": 3, "2": 4}[mode.stop_bits]
        )

        def duration(count: int) -> int:
            return (count * halves * 500_000_000 + mode.baudrate - 1) // mode.baudrate

        start = self.clock.now_ns
        end = start + duration(len(data))
        truncated = deadline_ns is not None and end > deadline_ns
        if truncated and deadline_ns is not None:
            remaining = max(0, deadline_ns - start)
            count = remaining * mode.baudrate // (halves * 500_000_000)
            data = data[:count]
            end = start + duration(count)
        self.clock.wait_until(end)
        self.check_operation("send_result")
        reply = self.dut.accept(self.interface, data)
        if reply:
            if self._generation != self.dut.generation:
                self._generation = self.dut.generation
                self._last_rx_ns = 0
            # Schedule each simulated byte from a single origin without cumulative rounding.
            origin = max(
                end, self._last_rx_ns, end + self.dut.model.reply_end_ns - duration(len(reply))
            )
            for i, byte in enumerate(reply, 1):
                self._last_rx_ns = origin + duration(i)
                self.clock.schedule(self._last_rx_ns, partial(self._arrive, byte, self._epoch))
        result = Transmission(
            source=self.source(self.interface),
            clock_id=self.clock.clock_id,
            start_ns=start,
            end_ns=end,
            data=data,
            quality=Quality(complete=True, timing_uncertainty_ns=0),
        )

        if truncated and deadline_ns is not None:
            self.clock.wait_until(deadline_ns)
            self.check_operation("send_timeout")
            raise SendDeadline(result)
        return result

    def cancel(self) -> None:
        self.reader = None

    def safe_state(self) -> None:
        super().safe_state()
        self.mode = None
        self.buffer.clear()
        self.times.clear()
        self._epoch += 1
        self._loss_times.clear()
        self._last_rx_ns = 0
