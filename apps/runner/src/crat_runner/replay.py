"""Offline H5 adapters. A transcript supplies observations only, never device commands."""

from collections.abc import Callable
from dataclasses import dataclass, replace
from functools import partial
from hashlib import sha256 as digest
from typing import Protocol

from crat_contracts.hardware import Platform, UartMode

from .instruments import DriverError
from .simulation import VirtualDut
from .virtual import VirtualGpio, VirtualInstrument
from .virtual_uart import VirtualUart


@dataclass(frozen=True)
class InputEvent:
    at_ns: int
    sequence: int
    value: int


class Transcript(Protocol):
    """A read-only fixture. Times and sequence numbers refer to a single test batch."""

    def status(self, instrument: str, operation: str) -> None: ...
    def readback(self) -> bytes: ...
    def events(self, instrument: str, channel: str) -> tuple[InputEvent, ...]: ...


class _Replay(VirtualInstrument):
    tape: Transcript

    def check_operation(self, operation: str) -> None:
        super().check_operation(operation)
        self._fetch(operation, lambda: self.tape.status(self.info.instrument, operation))

    def _fetch[T](self, operation: str, read: Callable[[], T]) -> T:
        try:
            return read()
        except OSError:
            self.disconnect()
            raise DriverError(self.info.instrument, operation, "transport_error") from None

    def _events(self, channel: str, maximum: int) -> tuple[InputEvent, ...]:
        self.check_operation("replay")
        events = self._fetch("replay", lambda: self.tape.events(self.info.instrument, channel))
        previous = self.clock.now_ns
        if len(events) > 65536:
            raise DriverError(self.info.instrument, "replay", "event_limit")
        for number, event in enumerate(events, 1):
            if (
                any(type(v) is not int for v in (event.sequence, event.at_ns, event.value))
                or event.at_ns < previous
                or event.sequence != number
                or not 0 <= event.value <= maximum
            ):
                raise DriverError(self.info.instrument, "replay", "invalid_event_stream")
            previous = event.at_ns
        return events


class ReplayProbe(_Replay):
    """Check a synthetic readback fixture, with no transport method to erase or program."""

    def __init__(self, dut: VirtualDut, name: str, platform: Platform, tape: Transcript):
        super().__init__(dut, name, "virtual.replay_probe", frozenset({"flash", "reset"}))
        self.platform = platform
        self.tape = tape

    def identify_target(self) -> str:
        self.check_operation("identify")
        return self.platform.id

    def _bounds(self, image: bytes, address: int) -> None:
        flash = self.platform.flash
        if address != flash.start or not 0 < len(image) <= flash.size_bytes:
            raise ValueError("Unexpected fixture image")

    def flash(self, image: bytes, *, address: int, sha256: str) -> None:
        self.check_operation("flash")
        self._bounds(image, address)
        if digest(image).hexdigest() != sha256:
            raise ValueError("Wrong fixture digest")
        self.hold_reset()
        self.verify(image, address=address)

    def verify(self, image: bytes, *, address: int) -> None:
        self.check_operation("verify")
        self._bounds(image, address)
        if self._fetch("verify", self.tape.readback) != image:
            raise DriverError(self.info.instrument, "verify", "readback_mismatch")

    def reset(self) -> None:
        self.check_operation("reset")
        self.dut.reset(hold=False)

    def hold_reset(self) -> None:
        self.check_operation("hold_reset")
        self.dut.reset(hold=True)

    def safe_state(self) -> None:
        super().safe_state()
        self.hold_reset()


class ReplayGpio(_Replay, VirtualGpio):
    def __init__(self, dut: VirtualDut, name: str, observe: dict[str, str], tape: Transcript):
        super().__init__(dut, name, frozenset({"digital_input", "edge_detection"}), observe, {})
        self.tape = tape
        self.info = replace(self.info, driver="virtual.replay_gpio")
        self._session = 0

    def replay(self, channel: str) -> None:
        pin = self._pin(channel, "edge_detection")
        session = self._session

        def apply(level: bool) -> None:
            if self._session == session and self.discover():
                self.dut.set_level(pin, level)

        for event in self._events(channel, 1):
            self.clock.schedule(event.at_ns, partial(apply, bool(event.value)))

    def disconnect(self) -> None:
        self._session += 1
        super().disconnect()

    def safe_state(self) -> None:
        self._session += 1
        super().safe_state()


class ReplayUart(_Replay, VirtualUart):
    def __init__(
        self,
        dut: VirtualDut,
        name: str,
        interface: str,
        modes: tuple[UartMode, ...],
        tape: Transcript,
    ):
        super().__init__(dut, name, interface, modes)
        self.info = replace(self.info, driver="virtual.replay_uart")
        self.tape = tape

    def replay(self) -> None:
        for event in self._events(self.interface, 255):
            self.inject(bytes([event.value]), first_ns=event.at_ns)
