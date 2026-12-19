"""Virtual GPIO and SWD drivers, with a common instrument lifecycle."""

from __future__ import annotations

import hashlib
from collections import Counter
from importlib.metadata import version
from typing import Literal

from crat_contracts.hardware import Platform
from crat_contracts.measurements import MeasurementSource, Quality

from .instruments import DeviceInfo, DriverError, Edge, Level, Trace
from .simulation import Firmware, VirtualDut


class VirtualInstrument:
    def __init__(self, dut: VirtualDut, name: str, driver: str, capabilities: frozenset[str]):
        self.dut = dut
        self.clock = dut.clock
        self.info = DeviceInfo(name, driver, version("crat-runner"), capabilities, virtual=True)
        self._open = False
        self._connected = True
        self._needs_recovery = False
        self._counts: Counter[str] = Counter()

    def discover(self) -> bool:
        return self._connected

    def initialize(self) -> None:
        self.check_operation("initialize")
        self._open = True
        if self._needs_recovery:
            self.safe_state()
            self._needs_recovery = False

    def diagnose(self) -> None:
        self.check_operation("diagnose")

    def disconnect(self) -> None:
        self._connected = False
        self._open = False
        self._needs_recovery = True
        self.cancel()

    def reconnect(self) -> None:
        self._connected = True

    def check_operation(self, operation: str) -> None:
        if not self._connected:
            raise DriverError(self.info.instrument, operation, "disconnected")
        if operation != "initialize" and not self._open:
            raise DriverError(self.info.instrument, operation, "not_initialized")
        self._counts[operation] += 1
        failure = self.dut.model.failure
        if (
            failure
            and failure.instrument == self.info.instrument
            and failure.operation == operation
            and failure.occurrence == self._counts[operation]
        ):
            self.disconnect()
            raise DriverError(self.info.instrument, operation, "injected_failure")

    def source(self, channel: str) -> MeasurementSource:
        return MeasurementSource(instrument=self.info.instrument, channel=channel)

    def cancel(self) -> None:
        pass

    def safe_state(self) -> None:
        self.cancel()
        self.check_operation("safe_state")

    def close(self) -> None:
        if self._open:
            try:
                self.safe_state()
            finally:
                self._open = False


class VirtualProgrammer(VirtualInstrument):
    def __init__(self, dut: VirtualDut, name: str, platform: Platform):
        super().__init__(dut, name, "virtual.jlink", frozenset({"flash", "reset"}))
        self._target = platform.id
        self._base = platform.flash.start
        self._flash = bytearray(b"\xff" * platform.flash.size_bytes)
        self.ram = bytearray(platform.sram.size_bytes)

    def identify_target(self) -> str:
        self.check_operation("identify")
        return self._target

    @property
    def flash_contents(self) -> bytes:
        return bytes(self._flash)

    def _bounds(self, image: bytes, address: int) -> None:
        if not image or len(image) > len(self._flash) or address != self._base:
            raise ValueError("Образ не соответствует области Flash платформы")

    def flash(self, image: bytes, *, address: int, sha256: str) -> None:
        self.check_operation("flash")
        self._bounds(image, address)
        if hashlib.sha256(image).hexdigest() != sha256:
            raise ValueError("SHA-256 образа не совпадает")
        self.dut.reset(hold=True)
        self.dut.programmed = False
        self._flash[:] = b"\xff" * len(self._flash)
        self.ram[:] = bytes(len(self.ram))
        self._flash[: len(image)] = image
        self.verify(image, address=address)
        self.dut.programmed = True

    def verify(self, image: bytes, *, address: int) -> None:
        self.check_operation("verify")
        self._bounds(image, address)
        if bytes(self._flash[: len(image)]) != image:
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


class EdgeCapture:
    def __init__(self, driver: VirtualGpio, channel: str, initial: bool):
        self.driver = driver
        self.channel = channel
        self.start = driver.clock.now_ns
        self.initial = initial
        self.edges: list[Edge] = []
        self.lost = 0
        self.overflow = False
        self.first_loss: int | None = None
        self.last_loss: int | None = None

    def observe(self, value: bool, drop: bool) -> None:
        now = self.driver.clock.now_ns
        if len(self.edges) >= self.driver.dut.model.edge_capacity:
            self.overflow = True
        if drop or self.overflow:
            self.lost += 1
            if self.first_loss is None:
                self.first_loss = now
            self.last_loss = now
        else:
            self.edges.append(Edge(now, value))

    def cancel(self) -> None:
        if self.driver.active.get(self.channel) is self:
            del self.driver.active[self.channel]

    def stop(self) -> Trace:
        self.driver.check_operation("stop")
        if self.driver.active.get(self.channel) is not self:
            raise DriverError(self.driver.info.instrument, "stop", "inactive_capture")
        self.cancel()
        return Trace(
            source=self.driver.source(self.channel),
            clock_id=self.driver.clock.clock_id,
            start_ns=self.start,
            end_ns=self.driver.clock.now_ns,
            initial=self.initial,
            edges=tuple(self.edges),
            first_loss_ns=self.first_loss,
            last_loss_ns=self.last_loss,
            quality=Quality(
                complete=not self.lost,
                lost_events=self.lost,
                buffer_overflow=self.overflow,
                timing_uncertainty_ns=0,
            ),
        )


class VirtualGpio(VirtualInstrument):
    def __init__(
        self,
        dut: VirtualDut,
        name: str,
        capabilities: frozenset[str],
        observe: dict[str, str],
        drive: dict[str, str],
    ):
        super().__init__(dut, name, "virtual.rpi_gpio", capabilities)
        self._observe = observe
        self._drive = drive
        self._driven: set[str] = set()
        self._epochs: Counter[str] = Counter()
        self.active: dict[str, EdgeCapture] = {}
        self._event_count = 0
        dut.listeners.append(self._on_change)

    def _on_change(self, pin: str, value: bool) -> None:
        for channel, recording in self.active.items():
            if self._observe[channel] == pin:
                self._event_count += 1
                recording.observe(value, self._event_count in self.dut.model.lost_edges)

    def _pin(self, channel: str, capability: str) -> str:
        channels = self._drive if capability == "digital_output" else self._observe
        if channel not in channels or capability not in self.info.capabilities:
            raise ValueError(f"{channel}: {capability}")
        return channels[channel]

    def read(self, channel: str) -> Level:
        self.check_operation("read")
        pin = self._pin(channel, "digital_input")
        return Level(
            source=self.source(channel),
            clock_id=self.clock.clock_id,
            start_ns=self.clock.now_ns,
            end_ns=self.clock.now_ns,
            value=self.dut.levels.get(pin, False),
            quality=Quality(complete=True, timing_uncertainty_ns=0),
        )

    def write(self, channel: str, value: bool, *, timed: bool = False) -> None:
        self.check_operation("write")
        pin = self._pin(channel, "digital_output")
        self._driven.add(pin)
        if not timed and self.dut.model.firmware == Firmware.SIGNALS and pin == "PA0":
            # Model the write taking effect on the wire after the call has returned.
            epoch = self._epochs[pin]

            def delayed_write() -> None:
                if self._epochs[pin] == epoch:
                    self.dut.drive(pin, value)

            self.clock.schedule(self.clock.now_ns + 200_000, delayed_write, external=True)
        else:
            # A generator supersedes pending software writes on the same wire.
            self._epochs[pin] += 1
            self.dut.drive(pin, value)

    def release(self, channel: str) -> None:
        self.check_operation("release")
        pin = self._pin(channel, "digital_output")
        self._epochs[pin] += 1
        self.dut.drive(pin, None)
        self._driven.discard(pin)

    def capture(self, channel: str) -> EdgeCapture:
        self.check_operation("capture")
        pin = self._pin(channel, "edge_detection")
        if channel in self.active:
            raise DriverError(self.info.instrument, "capture", "busy")
        recording = EdgeCapture(self, channel, self.dut.levels.get(pin, False))
        self.active[channel] = recording
        return recording

    def wait_edge(
        self, channel: str, edge: Literal["rising", "falling", "both"], deadline_ns: int
    ) -> Trace:
        recording = self.capture(channel)

        def done() -> bool:
            return bool(
                recording.lost
                or (
                    recording.edges
                    and (edge == "both" or recording.edges[-1].level == (edge == "rising"))
                )
            )

        try:
            self.clock.advance(deadline_ns, done)
            return recording.stop()
        finally:
            recording.cancel()

    def cancel(self) -> None:
        self.active.clear()

    def _release_all(self) -> None:
        for pin in self._driven:
            self._epochs[pin] += 1
            self.dut.drive(pin, None)
        self._driven.clear()

    def disconnect(self) -> None:
        super().disconnect()
        self._release_all()

    def safe_state(self) -> None:
        super().safe_state()
        self._release_all()
