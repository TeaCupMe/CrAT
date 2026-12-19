"""H1-gated instruments. Timestamps and loss reports describe host observations."""

from __future__ import annotations

from collections import deque
from collections.abc import Callable, Generator
from contextlib import contextmanager
from importlib.metadata import version
from typing import Literal, Protocol

from crat_contracts.hardware import UartMode
from crat_contracts.measurements import MeasurementSource, Quality

from .instruments import (
    BlockReception,
    Clock,
    DeviceInfo,
    DriverError,
    Edge,
    Level,
    Reception,
    SendDeadline,
    Trace,
    Transmission,
)
from .linux_transport import LineEvent

CAPACITY = 65_536
POLL_SLICE = 20_000_000  # cancellation check interval, never a measurement tolerance
MODE = UartMode(baudrate=115200, data_bits=8, parity="none", stop_bits="1")


class Closable(Protocol):
    def close(self) -> None: ...


class Serial(Closable, Protocol):
    def configure(self) -> None: ...
    def read(self, deadline: int) -> bytes: ...
    def write(self, data: bytes, deadline: int) -> int: ...
    def pending(self) -> int: ...
    def errors(self) -> tuple[int, ...] | None: ...


class Line(Closable, Protocol):
    def value(self) -> bool: ...
    def events(self, deadline: int) -> list[LineEvent]: ...


class _Device[T: Closable]:
    driver: str
    capabilities: frozenset[str]
    channel: str

    def __init__(
        self,
        name: str,
        clock: Clock,
        *,
        authorize: Callable[[], bool],
        connect: Callable[[], T],
        present: Callable[[], bool],
    ):
        self.clock = clock
        self.info = DeviceInfo(name, self.driver, version("crat-runner"), self.capabilities, False)
        self.source = MeasurementSource(instrument=name, channel=self.channel)
        self._authorize = authorize
        self._connect = connect
        self._present = present
        self._transport: T | None = None
        self._epoch = 0

    def error(self, operation: str, reason: str) -> DriverError:
        return DriverError(self.info.instrument, operation, reason)

    def allowed(self) -> bool:
        try:
            return self._authorize() is True
        except Exception:
            return False

    def discover(self) -> bool:
        try:
            return self.allowed() and self._present()
        except (OSError, ValueError):
            return False

    def initialize(self) -> None:
        if self._transport is not None:
            raise self.error("initialize", "busy")
        if not self.discover():
            raise self.error("initialize", "not_admitted_or_missing")
        try:
            self._transport = self._connect()
            self.diagnose()
        except (OSError, ValueError) as exc:
            self.close()
            raise self.error("initialize", "open_failed") from exc

    def diagnose(self) -> None:
        with self.operation("diagnose"):
            pass

    def check(self, operation: str, epoch: int) -> None:
        if self._epoch != epoch or self._transport is None:
            raise self.error(operation, "cancelled")
        if not self.allowed():
            raise self.error(operation, "admission_revoked")

    @contextmanager
    def operation(self, name: str) -> Generator[T]:
        if self._transport is None:
            raise self.error(name, "not_initialized")
        epoch = self._epoch
        try:
            if not self.discover():
                raise self.error(name, "binding_changed")
            yield self._transport
            self.check(name, epoch)
            if not self._present():
                raise self.error(name, "binding_changed")
        except (OSError, ValueError, DriverError) as exc:
            self.close()
            if isinstance(exc, DriverError):
                raise
            raise self.error(name, "transport_error") from exc

    def cancel(self) -> None:
        self._epoch += 1

    def safe_state(self) -> None:
        self.close()

    def close(self) -> None:
        self.cancel()
        transport, self._transport = self._transport, None
        if transport is not None:
            try:
                transport.close()
            except OSError as exc:
                raise self.error("close", "recovery_failed") from exc


class Pending:
    def __init__(self, uart: LinuxUart, until: bytes | None, length: int | None):
        self.uart = uart
        self.start = uart.clock.now_ns
        self.until = until
        self.length = length

    def cancel(self) -> None:
        if self.uart.reader is self:
            self.uart.reader = None

    def boundary(self) -> int | None:
        data = self.uart.buffer
        if self.length is not None:
            return self.length if len(data) >= self.length else None
        assert self.until
        index = data.find(self.until)
        return index + len(self.until) if index >= 0 else None

    def wait(self, deadline_ns: int) -> Reception:
        port = self.uart
        if deadline_ns < self.start:
            raise ValueError("Deadline predates receiver")
        if port.reader is not self:
            raise port.error("wait", "inactive_receiver")
        try:
            return port.collect(self.start, self, deadline_ns)
        finally:
            self.cancel()


class LinuxUart(_Device[Serial]):
    driver = "linux.cp210x"
    capabilities = frozenset({"uart"})
    channel = "USART1"

    def __init__(
        self,
        name: str,
        clock: Clock,
        *,
        authorize: Callable[[], bool],
        connect: Callable[[], Serial],
        present: Callable[[], bool],
    ):
        super().__init__(name, clock, authorize=authorize, connect=connect, present=present)
        self.configured = False
        self.reader: Pending | None = None
        self.buffer = bytearray()
        self.times: list[int] = []
        self.blocks: deque[int] = deque()
        self.counters: tuple[int, ...] | None = None

    def configure(self, mode: UartMode) -> None:
        if mode != MODE:
            raise ValueError("CP2102 requires the validated 115200 8N1 profile")
        if self.reader:
            raise self.error("configure", "busy")
        with self.operation("configure") as port:
            if not self.configured:
                port.configure()
                self.counters = port.errors()
                self.configured = True

    def _ready(self, operation: str) -> None:
        if not self.configured:
            raise self.error(operation, "not_configured")

    def receive(self, *, until: bytes | None = None, length: int | None = None) -> Pending:
        self._ready("receive")
        if self.reader:
            raise self.error("receive", "busy")
        if (
            (until is None) == (length is None)
            or (until is not None and not 0 < len(until) <= CAPACITY)
            or (length is not None and not 0 < length <= CAPACITY)
        ):
            raise ValueError("Expected one nonempty delimiter or a bounded length")
        with self.operation("receive"):
            self.reader = Pending(self, until, length)
            return self.reader

    def flush(self) -> Reception:
        self._ready("flush")
        if self.reader:
            raise self.error("flush", "busy")
        return self.collect(self.clock.now_ns, None, None)

    def collect(self, start: int, reader: Pending | None, deadline: int | None) -> Reception:
        epoch = self._epoch
        lost = 0
        boundary = reader.boundary() if reader else None
        with self.operation("receive") as port:
            while boundary is None:
                self.check("receive", epoch)
                if reader and self.reader is not reader:
                    raise self.error("receive", "cancelled")
                now = self.clock.now_ns
                if deadline is not None and now >= deadline:
                    break
                block = port.read(min(now + POLL_SLICE, deadline) if deadline else now)
                at = self.clock.now_ns
                if reader and self.reader is not reader:
                    raise self.error("receive", "cancelled")
                if not block:
                    if reader is None:
                        break
                    continue
                available = CAPACITY - len(self.buffer)
                self.buffer.extend(block[:available])
                captured = min(available, len(block))
                self.times.extend([at] * captured)
                if captured:
                    self.blocks.append(captured)
                if len(block) > available:
                    lost = len(block) - available
                    break
                boundary = reader.boundary() if reader else None
            end = self.clock.now_ns
            counters = port.errors()
            warnings = ["host_block_timestamps", "uncalibrated_uart"]
            if counters is None or self.counters is None:
                warnings.append("loss_detection_unavailable")
            elif counters != self.counters:
                warnings.append("uart_error_counters_changed")
            counters_ok = counters is not None and counters == self.counters
            self.counters = counters
            # One kernel read has one timestamp, also for a delimiter crossing blocks.
            count = boundary or len(self.buffer)
            if deadline is not None:
                from bisect import bisect_right

                count = min(count, bisect_right(self.times, deadline))
            times, data = tuple(self.times[:count]), bytes(self.buffer[:count])
            del self.times[:count], self.buffer[:count]
            sizes: list[int] = []
            remaining = count
            while remaining:
                size = self.blocks.popleft()
                sizes.append(min(size, remaining))
                if size > remaining:
                    self.blocks.appendleft(size - remaining)
                remaining -= sizes[-1]
            complete = not lost and counters_ok
            status: Literal["received", "timeout", "flushed", "incomplete"] = "flushed"
            if deadline is not None:
                if boundary and count == boundary:
                    status, end = "received", times[-1]
                else:
                    status, end = "timeout", deadline
            return BlockReception(
                block_sizes=tuple(sizes),
                source=self.source,
                clock_id=self.clock.clock_id,
                start_ns=min(start, times[0]) if times else start,
                end_ns=end,
                data=data,
                byte_times_ns=times,
                deadline_ns=deadline,
                status=status if complete else "incomplete",
                quality=Quality(
                    complete=complete,
                    warnings=tuple(warnings),
                    buffer_overflow=bool(lost),
                    lost_events=lost or None,
                ),
            )

    def send(self, data: bytes, *, deadline_ns: int | None = None) -> Transmission:
        self._ready("send")
        if not 0 < len(data) <= CAPACITY:
            raise ValueError("Invalid UART payload")
        epoch = self._epoch
        with self.operation("send") as port:
            start = self.clock.now_ns
            end = start
            deadline = deadline_ns if deadline_ns is not None else start + 10_000_000_000
            total = 0
            while end < deadline:
                self.check("send", epoch)
                if total < len(data):
                    total += port.write(data[total:], min(end + POLL_SLICE, deadline))
                if total == len(data):
                    if not port.pending():
                        end = self.clock.now_ns
                        if end <= deadline:
                            return Transmission(
                                source=self.source,
                                clock_id=self.clock.clock_id,
                                data=data,
                                start_ns=start,
                                end_ns=end,
                                quality=Quality(
                                    complete=True,
                                    warnings=(
                                        "host_tx_queue_empty",
                                        "uncalibrated_uart",
                                    ),
                                ),
                            )
                        break
                    self.clock.wait_until(min(deadline, self.clock.now_ns + 1_000_000))
                end = self.clock.now_ns
            # Linux cannot tell us the exact physical prefix when a USB write was accepted.
            if total or deadline_ns is None:
                raise self.error("send", "tx_end_unconfirmed")
            empty = Transmission(
                source=self.source,
                clock_id=self.clock.clock_id,
                data=b"",
                start_ns=start,
                end_ns=start,
                quality=Quality(complete=True),
            )
        raise SendDeadline(empty)

    def cancel(self) -> None:
        super().cancel()
        self.reader = None

    def close(self) -> None:
        self.buffer.clear()
        self.times.clear()
        self.blocks.clear()
        self.configured = False
        self.counters = None
        super().close()


class Watch:
    def __init__(self, gpio: LinuxGpio, start: int, initial: bool):
        self.gpio = gpio
        self.start = start
        self.initial = initial

    def cancel(self) -> None:
        if self.gpio.recording is self:
            self.gpio.recording = None

    def stop(self) -> Trace:
        return self.finish(None, "both")

    def finish(self, deadline: int | None, polarity: Literal["rising", "falling", "both"]) -> Trace:
        gpio = self.gpio
        if gpio.recording is not self:
            raise gpio.error("stop", "inactive_capture")
        try:
            return gpio.trace(self, deadline, polarity)
        finally:
            self.cancel()


class LinuxGpio(_Device[Line]):
    driver = "linux.gpio_v2"
    capabilities = frozenset({"digital_input", "edge_detection"})
    channel = "BCM27"
    recording: Watch | None = None
    sequence = 0

    def initialize(self) -> None:
        super().initialize()
        self.sequence = 0

    def _pin(self, channel: str) -> None:
        if channel != self.channel:
            raise self.error("input", "channel_not_bound")

    def read(self, channel: str) -> Level:
        self._pin(channel)
        with self.operation("read") as line:
            start = self.clock.now_ns
            value = line.value()
            return Level(
                source=self.source,
                clock_id=self.clock.clock_id,
                start_ns=start,
                end_ns=self.clock.now_ns,
                value=value,
                quality=Quality(complete=True, warnings=("uncalibrated_gpio",)),
            )

    def capture(self, channel: str) -> Watch:
        self._pin(channel)
        if self.recording:
            raise self.error("capture", "busy")
        with self.operation("capture") as line:
            # A prior request may have left events before this window.
            drained = 0
            while batch := line.events(self.clock.now_ns):
                drained += len(batch)
                if drained > CAPACITY:
                    raise self.error("capture", "input_flood")
                self.sequence = batch[-1].sequence
            initial = line.value()
            self.recording = Watch(self, self.clock.now_ns, initial)
            return self.recording

    def wait_edge(
        self,
        channel: str,
        edge: Literal["rising", "falling", "both"],
        deadline_ns: int,
    ) -> Trace:
        return self.capture(channel).finish(deadline_ns, edge)

    def trace(
        self,
        watch: Watch,
        deadline: int | None,
        polarity: Literal["rising", "falling", "both"],
    ) -> Trace:
        epoch = self._epoch
        stop = deadline if deadline is not None else self.clock.now_ns
        if stop < watch.start:
            raise self.error("capture", "window_not_covered")
        edges: list[Edge] = []
        previous, level = watch.start, watch.initial
        lost = 0
        first_loss = last_loss = None
        with self.operation("capture") as line:
            finished = False
            while not finished:
                self.check("capture", epoch)
                if self.recording is not watch:
                    raise self.error("capture", "cancelled")
                batch = line.events(min(stop, self.clock.now_ns + POLL_SLICE))
                now = self.clock.now_ns
                if not batch:
                    if now >= stop:
                        break
                    continue
                for event in batch:
                    if event.at_ns < previous or event.at_ns > now:
                        raise self.error("capture", "inconsistent_timestamp")
                    gap = (event.sequence - self.sequence - 1) & 0xFFFFFFFF
                    if gap >= 0x80000000:
                        raise self.error("capture", "invalid_sequence")
                    self.sequence = event.sequence
                    if gap:
                        lost += gap
                        if first_loss is None:
                            first_loss = previous
                        last_loss = min(stop, event.at_ns)
                    if event.at_ns > stop:
                        finished = True
                        break
                    if event.rising == level and not gap:
                        raise self.error("capture", "inconsistent_level")
                    if len(edges) >= CAPACITY:
                        raise self.error("capture", "input_flood")
                    level, previous = event.rising, event.at_ns
                    edges.append(Edge(previous, level))
                    if deadline is not None and (
                        polarity == "both" or level == (polarity == "rising")
                    ):
                        stop = previous
                        finished = True
                        break
                # The kernel has already consumed the whole batch, including its tail.
                self.sequence = batch[-1].sequence
            if self.recording is not watch:
                raise self.error("capture", "cancelled")
            return Trace(
                source=self.source,
                clock_id=self.clock.clock_id,
                start_ns=watch.start,
                end_ns=stop,
                initial=watch.initial,
                edges=tuple(edges),
                first_loss_ns=first_loss,
                last_loss_ns=last_loss,
                quality=Quality(
                    complete=not lost,
                    lost_events=lost,
                    buffer_overflow=bool(lost),
                    warnings=("uncalibrated_gpio",),
                ),
            )

    def cancel(self) -> None:
        super().cancel()
        self.recording = None
