"""BlackPill is a separate lab target, even where the selected pins coincide."""

from pathlib import Path
from struct import pack

import pytest

from crat_contracts.hardware import HardwareProfile, HardwareRequirements
from crat_scenario import ScenarioError, load_scenario
from crat_scenario.check_hardware import read_document
from crat_scenario.hardware import HardwareError, check_hardware, get_platform, validate_profile
from crat_scenario.image import MAX_FIRMWARE_BYTES, image_error

EXAMPLES = Path(__file__).resolve().parents[3] / "examples"
F411 = get_platform("stm32f411ceu6")
F103 = get_platform("stm32f103c8t6")


def test_f411_ufqfpn48_catalog() -> None:
    assert F411.package == "UFQFPN48"
    assert (F411.flash.start, F411.flash.size_bytes) == (0x08000000, 512 * 1024)
    assert (F411.sram.start, F411.sram.size_bytes) == (0x20000000, 128 * 1024)
    assert len(set(F411.gpio)) == len(F411.gpio) == 36
    assert not set(F411.gpio).intersection(("PB11", "PD0", "PD1"))
    assert {"PH0", "PH1", "PA1", "PA5", "PA9", "PA10"} <= set(F411.gpio)
    assert F411.reserved == {"PA13": "SWDIO", "PA14": "SWCLK"}
    assert set(F411.uart) == {"USART1", "USART2", "USART6"}
    for routes in F411.uart.values():
        for route in routes:
            assert {route.dut_tx, route.dut_rx} <= set(F411.gpio) - set(F411.reserved)


@pytest.mark.parametrize("board", ["bluepill", "blackpill"])
@pytest.mark.parametrize("scenario", ["uart_gpio_control", "uart_gpio_control_f411"])
def test_lab_compatibility_matrix(board: str, scenario: str) -> None:
    profile = read_document(EXAMPLES / f"profiles/{board}_basic.yaml", HardwareProfile)
    requirements = read_document(EXAMPLES / f"requirements/{scenario}.yaml", HardwareRequirements)
    lab = load_scenario(EXAMPLES / f"scenarios/{scenario}.yaml")
    assert lab.model.metadata.id == scenario
    assert lab.requirements == requirements
    if (board == "blackpill") != scenario.endswith("_f411"):
        with pytest.raises(HardwareError, match="platform_mismatch"):
            check_hardware(profile, requirements)
        with pytest.raises(ScenarioError, match="platform_mismatch"):
            lab.check_profile(profile)
        return
    assert profile.target.platform == (F411.id if board == "blackpill" else F103.id)
    bindings = lab.check_profile(profile)
    assert bindings == check_hardware(profile, requirements)
    observed = {(b.endpoint, b.channel) for b in bindings if b.capability == "digital_input"}
    assert observed == {("PA1" if board == "blackpill" else "PA5", "BCM27")}
    assert len(lab.model.tests) == 5 and lab.operations == 140 and len(lab.metric_order) == 28


@pytest.mark.parametrize(
    ("pin", "error"),
    [
        ("PA13", "reserved_pin"),
        ("PA14", "reserved_pin"),
        ("PA9", "resource_conflict"),
        ("PA10", "resource_conflict"),
        ("PB11", "unknown_pin"),
    ],
)
def test_f411_wiring_conflict(pin: str, error: str) -> None:
    profile = read_document(EXAMPLES / "profiles/blackpill_basic.yaml", HardwareProfile)
    raw = profile.model_dump(mode="json")
    wires = raw["connections"]
    wires[pin] = wires.pop("PA1")
    with pytest.raises(HardwareError, match=error):
        validate_profile(HardwareProfile.model_validate(raw))


def test_f411_stack_and_lab_file_limit() -> None:
    good = pack("<II", 0x20020000, 0x08000009) + bytes(2)
    assert image_error(good, F411) is None
    assert image_error(good, F103)
    assert MAX_FIRMWARE_BYTES == 65536
    full = good.ljust(MAX_FIRMWARE_BYTES, b"\0")
    assert image_error(full, F411) is None
    for image in (
        b"",
        full + b"x",
        pack("<II", 0x20020004, 0x08000009) + bytes(2),
        pack("<II", 0x20020000, 0x08000008) + bytes(2),
        pack("<II", 0x20020000, 0x0800000B) + bytes(2),
    ):
        assert image_error(image, F411)
