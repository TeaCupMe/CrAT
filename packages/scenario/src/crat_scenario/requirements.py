"""Collect DUT needs from validated operations and explicit constraints."""

from crat_contracts import hardware as hw
from crat_contracts import scenario as dsl

from .hardware import HardwareError, get_platform
from .source import Address, Source
from .values import quantity


def uart_mode(config: dsl.Interface) -> hw.UartMode:
    return hw.UartMode(
        baudrate=config.baudrate,
        data_bits=config.data_bits,
        parity=config.parity,
        stop_bits="1" if config.stop_bits == 1 else "2" if config.stop_bits == 2 else "1.5",
    )


class Requirements:
    def __init__(self, doc: dsl.Scenario, source: Source):
        self.source = source
        self.doc = doc
        self.needs: dict[hw.Need, Address] = {}
        try:
            self.platform = get_platform(doc.target.platform)
        except HardwareError as error:
            source.fail(("target", "platform"), error.code, doc.target.platform)
        for name in doc.interfaces:
            if name not in self.platform.uart:
                source.fail(("interfaces", name), "unknown_uart", name, key=True)

    def pin(self, pin: str, path: Address) -> None:
        if pin not in self.platform.gpio:
            self.source.fail(path, "unknown_pin", pin)
        if pin in self.platform.reserved:
            self.source.fail(path, "reserved_pin", f"{pin} ({self.platform.reserved[pin]})")

    def add(self, need: hw.Need, path: Address) -> None:
        if not isinstance(need, hw.UartNeed):
            if len(set(need.pins)) != len(need.pins):
                self.source.fail(path, "duplicate_pin", "Вывод указан дважды")
            for index, name in enumerate(need.pins):
                self.pin(name, (*path, index) if (*path, index) in self.source.values else path)
        self.needs.setdefault(need, path)

    def uart(
        self,
        name: str,
        path: Address,
        mode: dsl.Interface | None = None,
        instrument: str | None = None,
    ) -> None:
        if name not in self.platform.uart:
            self.source.fail(path, "unknown_uart", name)
        config = mode or self.doc.interfaces.get(name)
        if config is None:
            self.source.fail(path, "missing_interface", f"Не задан режим {name}")
        self.add(
            hw.UartNeed(
                capability="uart", interface=name, mode=uart_mode(config), instrument=instrument
            ),
            path,
        )

    def explicit(self, item: dsl.ExtraRequirement, path: Address) -> None:
        cap = item.capability
        if cap != "logic_capture" and (item.min_sample_rate or item.min_channels):
            self.source.fail(
                path, "requirement", "Частота захвата и число каналов относятся к logic_capture"
            )
        if cap == "uart":
            if item.pins or not item.interface:
                self.source.fail(path, "requirement", "Укажите интерфейс UART")
            self.uart(item.interface, (*path, "interface"), instrument=item.instrument)
            return
        if item.interface or not item.pins:
            self.source.fail(path, "requirement", "Требуется список выводов DUT")
        if cap == "logic_capture":
            rate = (
                quantity(
                    self.source, (*path, "min_sample_rate"), item.min_sample_rate, {}, "frequency"
                )
                if item.min_sample_rate
                else None
            )
            self.add(
                hw.CaptureNeed(
                    capability=cap,
                    pins=item.pins,
                    min_sample_rate_hz=rate,
                    min_channels=item.min_channels,
                    instrument=item.instrument,
                ),
                (*path, "pins"),
            )
        elif cap in ("pulse_generation", "pwm_generation"):
            for pin in item.pins:
                match = next(
                    (
                        n
                        for n in self.needs
                        if isinstance(n, (hw.GenerationNeed, hw.PulseNeed))
                        and n.capability == cap
                        and pin in n.pins
                    ),
                    None,
                )
                if match is None:
                    self.source.fail(path, "requirement", f"Нет операции {cap} на {pin}")
                self.add(match.model_copy(update={"instrument": item.instrument}), path)
        else:
            for index, pin in enumerate(item.pins):
                self.add(
                    hw.PinNeed(capability=cap, pins=(pin,), instrument=item.instrument),
                    (*path, "pins", index),
                )

    def finish(self) -> hw.HardwareRequirements:
        for i, item in enumerate(self.doc.requirements):
            self.explicit(item, ("requirements", i))
        return hw.HardwareRequirements(
            schema_version="1.0",
            kind="hardware_requirements",
            target=self.doc.target,
            requirements=tuple(self.needs),
        )
