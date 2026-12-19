"""Runner-side capabilities. All timestamps use a shared monotonic clock in ns."""

from dataclasses import dataclass
from typing import Literal, Protocol, runtime_checkable

from crat_contracts.hardware import UartMode
from crat_contracts.measurements import MeasurementSource, Quality


class DriverError(RuntimeError):
    """Infrastructure failure. Never convert this to a DUT timeout or a grade."""

    def __init__(self, instrument: str, operation: str, reason: str):
        self.instrument = instrument
        self.operation = operation
        self.reason = reason
        super().__init__(f"{instrument}.{operation}: {reason}")


class Clock(Protocol):
    @property
    def now_ns(self) -> int: ...
    @property
    def clock_id(self) -> str: ...
    def wait_until(self, deadline_ns: int) -> None: ...


@dataclass(frozen=True)
class DeviceInfo:
    instrument: str
    driver: str
    version: str
    capabilities: frozenset[str]
    virtual: bool


class Instrument(Protocol):
    @property
    def info(self) -> DeviceInfo: ...
    def discover(self) -> bool: ...
    def initialize(self) -> None: ...
    def diagnose(self) -> None: ...
    def cancel(self) -> None: ...
    def safe_state(self) -> None: ...
    def close(self) -> None: ...


@dataclass(frozen=True, kw_only=True)
class Record:
    source: MeasurementSource
    clock_id: str
    start_ns: int
    end_ns: int
    quality: Quality


@dataclass(frozen=True, kw_only=True)
class Level(Record):
    value: bool


@dataclass(frozen=True)
class Edge:
    at_ns: int
    level: bool


@dataclass(frozen=True, kw_only=True)
class Trace(Record):
    initial: bool
    edges: tuple[Edge, ...]
    first_loss_ns: int | None = None
    last_loss_ns: int | None = None


class Capture(Protocol):
    def stop(self) -> Trace: ...
    def cancel(self) -> None: ...


@runtime_checkable
class DigitalInput(Protocol):
    def read(self, channel: str) -> Level: ...


@runtime_checkable
class DigitalOutput(Protocol):
    def write(self, channel: str, value: bool) -> None: ...
    def release(self, channel: str) -> None: ...


@runtime_checkable
class EdgeDetection(Protocol):
    def capture(self, channel: str) -> Capture: ...
    def wait_edge(
        self, channel: str, edge: Literal["rising", "falling", "both"], deadline_ns: int
    ) -> Trace: ...


@runtime_checkable
class PulseGeneration(Protocol):
    def pulse(self, channel: str, *, duration_ns: int, tolerance_ns: int) -> None: ...


class Waveform(Protocol):
    def stop(self) -> None: ...
    def cancel(self) -> None: ...


@runtime_checkable
class PwmGeneration(Protocol):
    def pwm(
        self, channel: str, *, frequency_hz: int, duty_percent: float, tolerance_ns: int
    ) -> Waveform: ...


@dataclass(frozen=True, kw_only=True)
class Samples(Record):
    channels: tuple[str, ...]
    sample_rate_hz: int
    sample_count: int
    data: bytes


class Sampling(Protocol):
    def stop(self) -> Samples: ...
    def cancel(self) -> None: ...


@runtime_checkable
class LogicCapture(Protocol):
    def sample(
        self,
        channels: tuple[str, ...],
        *,
        rate_hz: int,
        max_channel_skew_ns: int | None,
        duration_ns: int,
    ) -> Sampling: ...


@dataclass(frozen=True, kw_only=True)
class Transmission(Record):
    data: bytes


class SendDeadline(TimeoutError):
    """Only whole bytes sent before the local transmit deadline."""

    def __init__(self, transmission: Transmission):
        self.transmission = transmission
        super().__init__("Исчерпан лимит времени при передаче UART")


@dataclass(frozen=True, kw_only=True)
class Reception(Record):
    data: bytes
    byte_times_ns: tuple[int, ...]
    status: Literal["received", "timeout", "incomplete", "flushed"]
    deadline_ns: int | None = None
    first_loss_ns: int | None = None
    last_loss_ns: int | None = None


@dataclass(frozen=True, kw_only=True)
class BlockReception(Reception):
    """Ordered fragments of kernel reads. Their lengths also bind the journal digest."""

    block_sizes: tuple[int, ...]


class Receiver(Protocol):
    def wait(self, deadline_ns: int) -> Reception: ...
    def cancel(self) -> None: ...


@runtime_checkable
class Uart(Protocol):
    def configure(self, mode: UartMode) -> None: ...
    def flush(self) -> Reception: ...
    def receive(self, *, until: bytes | None = None, length: int | None = None) -> Receiver: ...
    def send(self, data: bytes, *, deadline_ns: int | None = None) -> Transmission: ...


@runtime_checkable
class Programmer(Protocol):
    def identify_target(self) -> str: ...
    def flash(self, image: bytes, *, address: int, sha256: str) -> None: ...
    def verify(self, image: bytes, *, address: int) -> None: ...


@runtime_checkable
class Reset(Protocol):
    def reset(self) -> None: ...
    def hold_reset(self) -> None: ...
