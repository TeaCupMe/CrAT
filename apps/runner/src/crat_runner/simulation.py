"""Deterministic time and the UART/GPIO lab model. No firmware is executed."""

from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from functools import partial
from heapq import heapify, heappop, heappush


class Firmware(StrEnum):
    REFERENCE = "reference"
    PARTIAL = "partial"
    FAKE = "fake"
    EMPTY = "empty"
    SELFTEST = "selftest"
    SIGNALS = "signals"


@dataclass(frozen=True)
class Failure:
    instrument: str
    operation: str
    occurrence: int = 1

    def __post_init__(self) -> None:
        if self.occurrence < 1:
            raise ValueError("Номер операции начинается с 1")


@dataclass(frozen=True)
class Simulation:
    firmware: Firmware = Firmware.REFERENCE
    failure: Failure | None = None
    silent_commands: frozenset[int] = frozenset()
    lost_edges: frozenset[int] = frozenset()
    switch_delay_ns: int = 2_000_000
    reply_end_ns: int = 5_000_000
    startup_ns: int = 1_000_000
    edge_capacity: int = 4096
    uart_capacity: int = 4096

    def __post_init__(self) -> None:
        if min(self.switch_delay_ns, self.reply_end_ns, self.startup_ns) < 0:
            raise ValueError("Задержки должны быть неотрицательными")
        if min(self.uart_capacity, self.edge_capacity) < 1:
            raise ValueError("Буферы не могут быть пустыми")
        if any(i < 1 for i in self.silent_commands | self.lost_edges):
            raise ValueError("Номера команд и фронтов начинаются с 1")


class VirtualClock:
    clock_id = "virtual.monotonic"

    def __init__(self) -> None:
        self._now = 0
        self._order = 0
        self._queue: list[tuple[int, int, Callable[[], None], bool]] = []

    @property
    def now_ns(self) -> int:
        return self._now

    def schedule(self, at_ns: int, callback: Callable[[], None], *, external: bool = False) -> None:
        if at_ns < self._now:
            raise ValueError("Событие в прошлом")
        self._order += 1
        heappush(self._queue, (at_ns, self._order, callback, external))

    def clear(self) -> None:
        # A reset cancels DUT events, but must not stop a running external generator.
        self._queue = [item for item in self._queue if item[3]]
        heapify(self._queue)

    def advance(self, deadline_ns: int, done: Callable[[], bool]) -> None:
        if deadline_ns < 0:
            raise ValueError("Отрицательный срок")
        while self._queue and self._queue[0][0] <= deadline_ns:
            if done():
                return
            self._now, _, callback, _ = heappop(self._queue)
            callback()
        if not done():
            self._now = max(self._now, deadline_ns)

    def wait_until(self, deadline_ns: int) -> None:
        self.advance(deadline_ns, lambda: False)


class VirtualDut:
    def __init__(self, model: Simulation, output_pin: str):
        self.output_pin = output_pin
        self.model = model
        self.clock = VirtualClock()
        self.levels: dict[str, bool] = {}
        self.inputs: dict[str, bool] = {}
        self.listeners: list[Callable[[str, bool], None]] = []
        self.programmed = False
        self.in_reset = True
        self.ready_ns = 0
        self.command_count = 0
        self.generation = 0
        self._logical = False
        self._line = bytearray()

    def set_level(self, pin: str, level: bool) -> None:
        if self.levels.get(pin, False) == level:
            return
        self.levels[pin] = level
        for listener in self.listeners:
            listener(pin, level)

    def drive(self, pin: str, level: bool | None) -> None:
        if level is None:
            self.inputs.pop(pin, None)
        else:
            self.inputs[pin] = level
        self.set_level(pin, bool(level))
        if self.model.firmware == Firmware.SIGNALS and pin == "PA0" and not self.in_reset:
            self.clock.schedule(
                self.clock.now_ns + 125_000, partial(self.set_level, "PA5", bool(level))
            )
        if self.model.firmware == Firmware.SELFTEST and not self.in_reset:
            mirror = {"PA0": "PA4", "PA1": "PA5", "PA2": "PA6", "PA3": "PA7"}.get(pin)
            if mirror:
                self.set_level(mirror, bool(level))

    def _signal_period(self) -> None:
        # Deterministic output fixture. No edge depends on the start of a capture.
        start = self.clock.now_ns
        self.set_level("PA6", True)
        self.clock.schedule(start + 3_000, partial(self.set_level, "PA4", True))
        self.clock.schedule(start + 250_000, partial(self.set_level, "PA6", False))
        self.clock.schedule(start + 253_000, partial(self.set_level, "PA4", False))
        self.clock.schedule(start + 1_000_000, self._signal_period)

    def reset(self, *, hold: bool) -> None:
        self.generation += 1
        self.clock.clear()
        self.in_reset = hold
        self._line.clear()
        self._logical = False
        self.ready_ns = self.clock.now_ns + self.model.startup_ns
        for pin in tuple(self.levels):
            self.set_level(pin, self.inputs.get(pin, False))
        if not hold:
            if self.model.firmware == Firmware.SIGNALS:
                self.clock.schedule(self.ready_ns + 100_000, self._signal_period)
            for pin, value in self.inputs.items():
                self.drive(pin, value)

    def accept(self, interface: str, data: bytes) -> bytes:
        if (
            not self.programmed
            or self.in_reset
            or self.clock.now_ns < self.ready_ns
            or interface != "USART1"
        ):
            return b""
        reply = bytearray()
        for byte in data:
            self._line.append(byte)
            if self._line.endswith(b"\r\n"):
                reply.extend(self._command(bytes(self._line[:-2])))
                self._line.clear()
            elif len(self._line) >= 65536:
                # DUT parsing is independent of the host driver's receive capacity.
                self._line.clear()
        return bytes(reply)

    def _command(self, command: bytes) -> bytes:
        self.command_count += 1
        behavior = self.model.firmware
        if behavior == Firmware.SIGNALS and command == b"READ":
            return b"" if self.command_count in self.model.silent_commands else b"A\r\nB"
        if behavior == Firmware.EMPTY:
            return b""
        if command in (b"ON", b"OFF"):
            self._logical = command == b"ON"
            if behavior != Firmware.FAKE:
                level = self._logical
                self.clock.schedule(
                    self.clock.now_ns + self.model.switch_delay_ns,
                    lambda: self.set_level(self.output_pin, level),
                )
            reply = b"OK"
        elif command == b"STATUS":
            reply = b"ON" if self._logical else b"OFF"
        elif behavior == Firmware.PARTIAL:
            return b""
        else:
            reply = b"ERROR"
        if self.command_count in self.model.silent_commands:
            return b""
        return reply + b"\r\n"
