"""Static DUT routing. No driver discovery, OS addresses or physical admission here."""

from dataclasses import dataclass
from importlib.resources import files

from crat_contracts.hardware import (
    GpioLink,
    HardwareProfile,
    HardwareRequirements,
    HostGpio,
    PinNeed,
    Platform,
    Probe,
    ResetLink,
    SwdLink,
    UartLink,
    UartMode,
    UartNeed,
    UartRoute,
    UsbUart,
)

PLATFORMS = ("stm32f103c8t6", "stm32f411ceu6")
BCM_CHANNELS = frozenset(f"BCM{i}" for i in range(2, 28))


class HardwareError(ValueError):
    def __init__(self, code: str, path: str, message: str) -> None:
        self.code = code
        self.path = path
        super().__init__(f"{path} [{code}] {message}")


def get_platform(platform_id: str) -> Platform:
    if platform_id not in PLATFORMS:
        raise HardwareError("unknown_platform", "target.platform", platform_id)
    path = files("crat_scenario").joinpath("platforms", f"{platform_id}.json")
    return Platform.model_validate_json(path.read_bytes())


def _check_pin(platform: Platform, pin: str, path: str) -> None:
    if pin not in platform.gpio:
        raise HardwareError("unknown_pin", path, pin)
    if pin in platform.reserved:
        raise HardwareError("reserved_pin", path, f"{pin} ({platform.reserved[pin]})")


def _claim(used: dict[str, str], name: str, path: str) -> None:
    if name in used:
        raise HardwareError("resource_conflict", path, f"{name} уже занят в {used[name]}")
    used[name] = path


def validate_profile(profile: HardwareProfile) -> Platform:
    platform = get_platform(profile.target.platform)
    used: dict[str, str] = {}
    gpio: set[str] = set()
    uart_pins: dict[str, str] = {}
    for endpoint, links in profile.connections.items():
        for index, link in enumerate(links):
            path = f"connections.{endpoint}[{index}]"
            device = profile.instruments.get(link.instrument)
            if device is None:
                raise HardwareError("unknown_instrument", path, link.instrument)
            if isinstance(link, GpioLink) and isinstance(device, HostGpio):
                _check_pin(platform, endpoint, path)
                gpio.add(endpoint)
                if link.channel not in BCM_CHANNELS:
                    raise HardwareError("unknown_channel", path, link.channel)
                _claim(used, f"{link.instrument}.{link.channel}", path)
                if link.role == "drive":
                    _claim(used, f"drive.{endpoint}", path)
                    supported = "digital_output" in device.capabilities
                else:
                    supported = any(c != "digital_output" for c in device.capabilities)
                if not supported:
                    raise HardwareError("unsupported_role", path, link.role)
            elif isinstance(link, UartLink) and isinstance(device, UsbUart):
                if endpoint not in platform.uart:
                    raise HardwareError("unknown_uart", path, endpoint)
                route = UartRoute(dut_tx=link.dut_tx, dut_rx=link.dut_rx)
                if route not in platform.uart[endpoint]:
                    raise HardwareError("uart_route", path, f"TX={link.dut_tx}, RX={link.dut_rx}")
                _claim(used, f"uart.{link.instrument}", path)
                _claim(used, f"interface.{endpoint}", path)
                for pin in (link.dut_tx, link.dut_rx):
                    _claim(uart_pins, pin, path)
            elif isinstance(link, SwdLink) and isinstance(device, Probe):
                if endpoint != "SWD" or (link.swdio, link.swclk) != (
                    platform.swd.swdio,
                    platform.swd.swclk,
                ):
                    raise HardwareError("swd_route", path, "Неверные SWDIO или SWCLK")
                _claim(used, "SWD", path)
            elif isinstance(link, ResetLink) and isinstance(device, Probe):
                if endpoint != platform.reset:
                    raise HardwareError("reset_route", path, platform.reset)
                _claim(used, platform.reset, path)
            else:
                raise HardwareError("wrong_driver", path, f"{device.driver}: {link.role}")

    for pin, path in uart_pins.items():
        if pin in gpio:
            raise HardwareError("resource_conflict", path, f"{pin} занят как GPIO")
    for endpoint in ("SWD", platform.reset):
        if endpoint not in used:
            raise HardwareError("missing_connection", f"connections.{endpoint}", endpoint)
    return platform


@dataclass(frozen=True)
class Binding:
    capability: str
    endpoint: str
    instrument: str
    channel: str


def _select(profile: HardwareProfile, need: UartNeed | PinNeed, path: str) -> Binding:
    endpoint = need.interface if isinstance(need, UartNeed) else need.pins[0]
    instrument = need.instrument
    candidates: list[Binding] = []
    for link in profile.connections.get(endpoint, ()):
        if instrument is not None and link.instrument != instrument:
            continue
        device = profile.instruments[link.instrument]
        if isinstance(need, UartNeed) and isinstance(device, UsbUart):
            if need.mode in device.modes:
                candidates.append(Binding("uart", endpoint, link.instrument, endpoint))
        elif (
            isinstance(need, PinNeed)
            and isinstance(link, GpioLink)
            and isinstance(device, HostGpio)
        ):
            role = "drive" if need.capability == "digital_output" else "observe"
            if link.role == role and need.capability in device.capabilities:
                candidates.append(Binding(need.capability, endpoint, link.instrument, link.channel))
    if not candidates:
        code = "unsupported_mode" if endpoint in profile.connections else "not_connected"
        detail = f"{endpoint}: {need.capability}"
        if instrument:
            detail += f" ({instrument})"
        if isinstance(need, UartNeed):
            detail += f" {need.mode}"
        raise HardwareError(code, path, detail)
    return min(
        candidates,
        key=lambda b: (profile.instruments[b.instrument].priority, b.instrument, b.channel),
    )


def check_hardware(profile: HardwareProfile, request: HardwareRequirements) -> tuple[Binding, ...]:
    """Resolve a whole set of static requirements without changing any DUT endpoints."""
    platform = validate_profile(profile)
    if request.target.platform != platform.id:
        raise HardwareError("platform_mismatch", "target.platform", request.target.platform)

    bindings = [
        Binding("flash", "SWD", profile.connections["SWD"][0].instrument, "SWD"),
        Binding("reset", "NRST", profile.connections["NRST"][0].instrument, "NRST"),
    ]
    modes: dict[str, UartMode] = {}
    # Merge explicit constraints before considering preferences, even if specified last.
    needs: dict[tuple[str, str], tuple[UartNeed | PinNeed, str]] = {}
    for i, need in enumerate(request.requirements):
        path = f"requirements[{i}]"
        if need.instrument is not None and need.instrument not in profile.instruments:
            raise HardwareError("unknown_instrument", f"{path}.instrument", need.instrument)
        if isinstance(need, UartNeed):
            endpoint = need.interface
            if endpoint not in platform.uart:
                raise HardwareError("unknown_uart", f"{path}.interface", endpoint)
            if modes.setdefault(endpoint, need.mode) != need.mode:
                raise HardwareError("resource_conflict", path, f"{endpoint}: разные режимы UART")
        else:
            for j, pin in enumerate(need.pins):
                _check_pin(platform, pin, f"{path}.pins[{j}]")
            if not isinstance(need, PinNeed):
                # Neither independent GPIO reads nor edge events guarantee sampled capture.
                raise HardwareError("unsupported_mode", path, f"{need.capability}: {need.pins}")
            endpoint = need.pins[0]

        key = (need.capability, endpoint)
        if key in needs:
            previous, _ = needs[key]
            if need.instrument is None:
                continue
            if previous.instrument is not None and previous.instrument != need.instrument:
                raise HardwareError("resource_conflict", path, f"{endpoint}: разные приборы")
        needs[key] = (need, path)

    for requirement, location in needs.values():
        bindings.append(_select(profile, requirement, location))
    return tuple(bindings)
