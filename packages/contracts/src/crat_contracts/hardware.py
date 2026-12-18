"""Platform, fixture and normalized DUT requirements for static checks."""

from typing import Annotated, Literal

from pydantic import Field

from .common import Contract, Count, Document, PositiveCount, Text


class MemoryRegion(Contract):
    start: Count
    size_bytes: PositiveCount


class UartRoute(Contract):
    dut_tx: Text
    dut_rx: Text


class SwdRoute(Contract):
    swdio: Text
    swclk: Text


class Platform(Document):
    kind: Literal["platform"]
    id: Text
    package: Text
    flash: MemoryRegion
    sram: MemoryRegion
    gpio: tuple[Text, ...]
    reserved: dict[Text, Text]
    uart: dict[Text, Annotated[tuple[UartRoute, ...], Field(min_length=1)]]
    swd: SwdRoute
    reset: Literal["NRST"]


class Target(Contract):
    platform: Text


class UartMode(Contract):
    baudrate: PositiveCount
    data_bits: PositiveCount
    parity: Literal["none", "even", "odd", "mark", "space"]
    stop_bits: Literal["1", "1.5", "2"]


class Instrument(Contract):
    model: Text
    priority: Count = 0


class HostGpio(Instrument):
    driver: Literal["rpi_gpio"]
    capabilities: Annotated[
        tuple[Literal["digital_input", "digital_output", "edge_detection"], ...],
        Field(min_length=1),
    ]
    idle: Literal["high_impedance"]


class UsbUart(Instrument):
    driver: Literal["usb_uart"]
    modes: Annotated[tuple[UartMode, ...], Field(min_length=1)]


class Probe(Instrument):
    driver: Literal["jlink"]


class Connection(Contract):
    instrument: Text


class GpioLink(Connection):
    role: Literal["drive", "observe"]
    channel: Text


class UartLink(Connection, UartRoute):
    role: Literal["uart"]


class SwdLink(Connection, SwdRoute):
    role: Literal["program"]


class ResetLink(Connection):
    role: Literal["reset"]


type Link = Annotated[GpioLink | UartLink | SwdLink | ResetLink, Field(discriminator="role")]
type Device = Annotated[HostGpio | UsbUart | Probe, Field(discriminator="driver")]


class HardwareProfile(Document):
    kind: Literal["hardware_profile"]
    id: Text
    version: PositiveCount
    target: Target
    instruments: dict[Text, Device]
    connections: dict[Text, Annotated[tuple[Link, ...], Field(min_length=1)]]
    power_control: Literal[False]
    recovery: Literal["reset_and_reconnect"]


class Requirement(Contract):
    instrument: Text | None = None


class UartNeed(Requirement):
    capability: Literal["uart"]
    interface: Text
    mode: UartMode


class PinNeed(Requirement):
    capability: Literal["digital_input", "digital_output", "edge_detection"]
    pins: Annotated[tuple[Text, ...], Field(min_length=1, max_length=1)]


class CaptureNeed(Requirement):
    capability: Literal["logic_capture"]
    pins: Annotated[tuple[Text, ...], Field(min_length=1)]
    min_channels: PositiveCount | None = None
    min_sample_rate_hz: PositiveCount | None = None
    max_channel_skew_ns: Count | None = None
    duration_ns: PositiveCount | None = None


class GenerationNeed(Requirement):
    capability: Literal["pwm_generation"]
    pins: Annotated[tuple[Text, ...], Field(min_length=1)]
    frequency_hz: PositiveCount


class PulseNeed(Requirement):
    capability: Literal["pulse_generation"]
    pins: Annotated[tuple[Text, ...], Field(min_length=1)]
    duration_ns: PositiveCount | None = None
    frequency_hz: PositiveCount | None = None


type Need = Annotated[
    UartNeed | PinNeed | CaptureNeed | GenerationNeed | PulseNeed, Field(discriminator="capability")
]


class HardwareRequirements(Document):
    kind: Literal["hardware_requirements"]
    target: Target
    requirements: tuple[Need, ...]
