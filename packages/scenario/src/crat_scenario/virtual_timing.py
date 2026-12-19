"""Opt-in virtual timing. Never advertise these simulated capabilities to a physical bench."""

from dataclasses import replace

from crat_contracts.hardware import (
    CaptureNeed,
    GenerationNeed,
    GpioLink,
    HardwareProfile,
    HardwareRequirements,
    Need,
    PinNeed,
    PulseNeed,
)

from .hardware import Binding, HardwareError, check_hardware

NS = 1_000_000_000
MAX_RECORDS = 1_000_000
MAX_RATE = 4_000_000
DEFAULT_RATE = 1_000_000
MAX_PWM_HZ = 1_000_000
MAX_CHANNELS = 8


def timed_bindings(profile: HardwareProfile, request: HardwareRequirements) -> tuple[Binding, ...]:
    """Require real routes in the supplied wiring diagram, even on a model."""
    projected: list[Need] = []
    routes: list[tuple[CaptureNeed | GenerationNeed | PulseNeed, str]] = []
    for i, need in enumerate(request.requirements):
        if not isinstance(need, (CaptureNeed, GenerationNeed, PulseNeed)):
            projected.append(need)
            continue
        location = f"requirements[{i}]"
        if isinstance(need, CaptureNeed):
            if (
                max(len(need.pins), need.min_channels or 0) > MAX_CHANNELS
                or (need.min_sample_rate_hz or 0) > MAX_RATE
                or (need.duration_ns or 0) * (need.min_sample_rate_hz or DEFAULT_RATE)
                > NS * MAX_RECORDS
            ):
                raise HardwareError("unsupported_mode", location, "Предел виртуального захвата")
        elif isinstance(need, GenerationNeed) and need.frequency_hz > MAX_PWM_HZ:
            raise HardwareError("unsupported_mode", location, "Предел виртуального генератора")
        capability = "edge_detection" if isinstance(need, CaptureNeed) else "digital_output"
        for pin in need.pins:
            projected.append(
                PinNeed(capability=capability, pins=(pin,), instrument=need.instrument)
            )
        routes.append((need, capability))
    physical = check_hardware(
        profile, request.model_copy(update={"requirements": tuple(projected)})
    )
    selected = {(b.capability, b.endpoint): b for b in physical}
    for route, capability in routes:
        operation = route.capability
        group = [selected[capability, pin] for pin in route.pins]
        if len({b.instrument for b in group}) != 1:
            raise HardwareError("resource_conflict", operation, "Нужен один синхронный прибор")
        if isinstance(route, CaptureNeed) and route.min_channels:
            inputs = {
                link.channel
                for links in profile.connections.values()
                for link in links
                if isinstance(link, GpioLink)
                and link.role == "observe"
                and link.instrument == group[0].instrument
            }
            if len(inputs) < route.min_channels:
                raise HardwareError(
                    "unsupported_mode", operation, "Недостаточно входов для захвата"
                )
        for binding in group:
            selected[operation, binding.endpoint] = replace(binding, capability=operation)
    return tuple(selected.values())
