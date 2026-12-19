"""Pin one set of instrument capabilities for an entire run."""

from collections.abc import Mapping
from contextlib import ExitStack
from importlib.metadata import version
from types import MappingProxyType, TracebackType
from typing import Literal, Self

from crat_contracts.attempts import VersionRef
from crat_contracts.hardware import (
    GpioLink,
    HardwareProfile,
    HardwareRequirements,
    HostGpio,
    UartNeed,
    UsbUart,
)
from crat_contracts.runs import InstrumentUse, RunHardware
from crat_scenario.hardware import Binding, check_hardware, get_platform

from .instruments import (
    Capture,
    Clock,
    DigitalInput,
    DigitalOutput,
    DriverError,
    EdgeDetection,
    Instrument,
    Level,
    LogicCapture,
    Programmer,
    PulseGeneration,
    PwmGeneration,
    Reset,
    Sampling,
    Trace,
    Uart,
    Waveform,
)
from .simulation import Simulation, VirtualDut
from .timing import TimedGpio, timed_bindings
from .virtual import VirtualGpio, VirtualInstrument, VirtualProgrammer
from .virtual_uart import VirtualUart

_PROTOCOLS: dict[str, type] = {
    "digital_input": DigitalInput,
    "digital_output": DigitalOutput,
    "edge_detection": EdgeDetection,
    "uart": Uart,
    "flash": Programmer,
    "reset": Reset,
    "pulse_generation": PulseGeneration,
    "pwm_generation": PwmGeneration,
    "logic_capture": LogicCapture,
}


class Bench:
    def __init__(
        self,
        clock: Clock,
        bindings: tuple[Binding, ...],
        drivers: Mapping[str, Instrument],
        requirements: HardwareRequirements,
    ):
        self.clock = clock
        self.bindings = bindings
        self.drivers = MappingProxyType(dict(drivers))
        self._routes = {(b.capability, b.endpoint): b for b in bindings}
        self.requirements = requirements
        self._resources: ExitStack | None = None

    def __enter__(self) -> Self:
        if self._resources is not None:
            raise RuntimeError("Стенд уже открыт")
        with ExitStack() as resources:
            for name in dict.fromkeys(b.instrument for b in self.bindings):
                driver = self.drivers.get(name)
                if driver is None or not driver.discover():
                    raise DriverError(name, "discover", "unavailable")
                if driver.info.instrument != name:
                    raise DriverError(name, "discover", "instrument_mismatch")
                resources.callback(driver.close)
                driver.initialize()
                driver.diagnose()
            for binding in self.bindings:
                driver = self.drivers[binding.instrument]
                protocol = _PROTOCOLS.get(binding.capability)
                if (
                    binding.capability not in driver.info.capabilities
                    or protocol is None
                    or not isinstance(driver, protocol)
                ):
                    raise DriverError(binding.instrument, "initialize", binding.capability)
            if self.programmer.identify_target() != self.requirements.target.platform:
                raise DriverError(
                    self._routes[("flash", "SWD")].instrument, "identify", "platform_mismatch"
                )
            for need in self.requirements.requirements:
                if isinstance(need, UartNeed):
                    self.uart(need.interface).configure(need.mode)
            self._resources = resources.pop_all()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.close()

    def close(self) -> None:
        if self._resources is not None:
            resources, self._resources = self._resources, None
            resources.close()

    def cancel(self) -> None:
        # A failed cancellation must never leave the other receivers or captures armed.
        with ExitStack() as pending:
            for driver in reversed(tuple(self.drivers.values())):
                pending.callback(driver.cancel)

    def hardware(self, profile: VersionRef) -> RunHardware:
        uses: list[InstrumentUse] = []
        for name, driver in self.drivers.items():
            channels = tuple(
                dict.fromkeys(b.channel for b in self.bindings if b.instrument == name)
            )
            if channels:
                uses.append(
                    InstrumentUse(
                        instrument=name,
                        driver=driver.info.driver,
                        driver_version=driver.info.version,
                        channels=channels,
                    )
                )
        return RunHardware(
            profile=profile, runner_version=version("crat-runner"), instruments=tuple(uses)
        )

    def _resolve[T](self, capability: str, endpoint: str, protocol: type[T]) -> tuple[T, str]:
        binding = self._routes.get((capability, endpoint))
        if binding is None:
            raise ValueError(f"Нет привязки {capability} к {endpoint}")
        driver = self.drivers[binding.instrument]
        if not isinstance(driver, protocol):
            raise DriverError(binding.instrument, capability, "unsupported")
        return driver, binding.channel

    @property
    def programmer(self) -> Programmer:
        return self._resolve("flash", "SWD", Programmer)[0]

    def reset(self) -> None:
        self._resolve("reset", "NRST", Reset)[0].reset()

    def uart(self, interface: str) -> Uart:
        return self._resolve("uart", interface, Uart)[0]

    def read(self, pin: str) -> Level:
        driver, channel = self._resolve("digital_input", pin, DigitalInput)
        return driver.read(channel)

    def write(self, pin: str, value: bool) -> None:
        driver, channel = self._resolve("digital_output", pin, DigitalOutput)
        driver.write(channel, value)

    def release(self, pin: str) -> None:
        driver, channel = self._resolve("digital_output", pin, DigitalOutput)
        driver.release(channel)

    def capture(self, pin: str) -> Capture:
        driver, channel = self._resolve("edge_detection", pin, EdgeDetection)
        return driver.capture(channel)

    def pulse(self, pin: str, duration_ns: int, tolerance_ns: int) -> None:
        driver, channel = self._resolve("pulse_generation", pin, PulseGeneration)
        driver.pulse(channel, duration_ns=duration_ns, tolerance_ns=tolerance_ns)

    def pwm(self, pin: str, hz: int, duty: float, tolerance_ns: int) -> Waveform:
        driver, channel = self._resolve("pwm_generation", pin, PwmGeneration)
        return driver.pwm(channel, frequency_hz=hz, duty_percent=duty, tolerance_ns=tolerance_ns)

    def sample(self, pins: tuple[str, ...], rate: int, skew: int | None, duration: int) -> Sampling:
        routes = [self._resolve("logic_capture", pin, LogicCapture) for pin in pins]
        driver = routes[0][0]
        if any(device is not driver for device, _ in routes):
            raise ValueError("Для захвата нужен один прибор")
        return driver.sample(
            tuple(channel for _, channel in routes),
            rate_hz=rate,
            max_channel_skew_ns=skew,
            duration_ns=duration,
        )

    def wait_edge(
        self, pin: str, edge: Literal["rising", "falling", "both"], deadline_ns: int
    ) -> Trace:
        driver, channel = self._resolve("edge_detection", pin, EdgeDetection)
        return driver.wait_edge(channel, edge, deadline_ns)


def lab_output_pin(profile: HardwareProfile) -> str:
    """Keep F103 and previously published F411/PA5 assignments reproducible."""
    if profile.target.platform == "stm32f411ceu6" and any(
        isinstance(link, GpioLink) and link.role == "observe"
        for link in profile.connections.get("PA1", ())
    ):
        return "PA1"
    return "PA5"


class VirtualBench(Bench):
    """One simulated DUT with the wiring selected by the same checks as a real rig."""

    def __init__(
        self,
        profile: HardwareProfile,
        requirements: HardwareRequirements,
        simulation: Simulation | None = None,
        *,
        virtual_timing: bool = False,
    ):
        bindings = (timed_bindings if virtual_timing else check_hardware)(profile, requirements)
        simulation = simulation or Simulation()
        self.dut = VirtualDut(simulation, lab_output_pin(profile))
        self.platform = get_platform(profile.target.platform)
        devices: dict[str, VirtualInstrument] = {}
        for binding in bindings:
            name = binding.instrument
            if name in devices:
                continue
            config = profile.instruments[name]
            if isinstance(config, HostGpio):
                observe: dict[str, str] = {}
                drive: dict[str, str] = {}
                for pin, links in profile.connections.items():
                    for link in links:
                        if isinstance(link, GpioLink) and link.instrument == name:
                            channels = observe if link.role == "observe" else drive
                            channels[link.channel] = pin
                gpio = TimedGpio if virtual_timing else VirtualGpio
                capabilities = frozenset(config.capabilities) | frozenset(
                    b.capability for b in bindings if b.instrument == name
                )
                devices[name] = gpio(self.dut, name, capabilities, observe, drive)
            elif isinstance(config, UsbUart):
                devices[name] = VirtualUart(self.dut, name, binding.endpoint, config.modes)
            else:
                devices[name] = VirtualProgrammer(self.dut, name, self.platform)
        if simulation.failure and simulation.failure.instrument not in devices:
            raise ValueError("Сбой указан для незадействованного прибора")
        self.devices = MappingProxyType(devices)
        super().__init__(self.dut.clock, bindings, devices, requirements)
