from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from crat_contracts.hardware import HardwareProfile, HardwareRequirements, UartRoute
from crat_scenario.check_hardware import main, read_document
from crat_scenario.hardware import (
    Binding,
    HardwareError,
    check_hardware,
    get_platform,
    validate_profile,
)

EXAMPLES = Path(__file__).resolve().parents[3] / "examples"
PROFILE = EXAMPLES / "profiles/bluepill_basic.yaml"
REQUEST = EXAMPLES / "requirements/uart_gpio_control.yaml"


@pytest.fixture
def profile() -> HardwareProfile:
    return read_document(PROFILE, HardwareProfile)


@pytest.fixture
def request_data() -> dict[str, Any]:
    return read_document(REQUEST, HardwareRequirements).model_dump(mode="json")


def test_platform_catalog() -> None:
    target = get_platform("stm32f103c8t6")
    assert target.package == "LQFP48"
    assert len(set(target.gpio)) == len(target.gpio) == 37
    assert (target.flash.start, target.flash.size_bytes) == (0x08000000, 64 * 1024)
    assert (target.sram.start, target.sram.size_bytes) == (0x20000000, 20 * 1024)
    assert set(target.uart) == {"USART1", "USART2", "USART3"}
    assert target.uart["USART1"] == (
        UartRoute(dut_tx="PA9", dut_rx="PA10"),
        UartRoute(dut_tx="PB6", dut_rx="PB7"),
    )
    for routes in target.uart.values():
        for route in routes:
            assert {route.dut_tx, route.dut_rx} <= set(target.gpio) - set(target.reserved)
    with pytest.raises(HardwareError, match="unknown_platform"):
        get_platform("../unknown")


def test_all_eight_lines(profile: HardwareProfile, request_data: dict[str, Any]) -> None:
    assert set(profile.instruments) == {"host_gpio", "serial", "probe"}
    for i, channel in enumerate((12, 16, 20, 21, 17, 27, 22, 23)):
        capability = "digital_output" if i < 4 else "digital_input"
        pin = f"PA{i}"
        request_data["requirements"] = [{"capability": capability, "pins": [pin]}]
        actual = check_hardware(profile, HardwareRequirements.model_validate(request_data))
        assert actual[-1] == Binding(capability, pin, "host_gpio", f"BCM{channel}")


@pytest.mark.parametrize(
    ("endpoint", "change", "code"),
    [
        ("USART1", {"dut_tx": "PA10", "dut_rx": "PA9"}, "uart_route"),
        ("USART1", {"dut_rx": "PB7"}, "uart_route"),
        ("SWD", {"swclk": "PA13"}, "swd_route"),
        ("NRST", {"instrument": "serial"}, "wrong_driver"),
        ("PA5", {"instrument": "serial"}, "wrong_driver"),
        ("PA5", {"instrument": "missing"}, "unknown_instrument"),
        ("PA0", {"channel": "BCM27"}, "resource_conflict"),
        ("PA4", {"channel": "BCM99"}, "unknown_channel"),
    ],
)
def test_invalid_wiring(
    profile: HardwareProfile, endpoint: str, change: dict[str, str], code: str
) -> None:
    raw = profile.model_dump(mode="json")
    raw["connections"][endpoint][0].update(change)
    with pytest.raises(HardwareError) as error:
        validate_profile(HardwareProfile.model_validate(raw))
    assert error.value.code == code
    assert error.value.path.startswith("connections.")


@pytest.mark.parametrize("endpoint", ["SWD", "NRST"])
def test_required_probe_lines(profile: HardwareProfile, endpoint: str) -> None:
    raw = profile.model_dump(mode="json")
    del raw["connections"][endpoint]
    with pytest.raises(HardwareError, match="missing_connection"):
        validate_profile(HardwareProfile.model_validate(raw))


@pytest.mark.parametrize(
    ("pin", "code"),
    [
        ("PA13", "reserved_pin"),
        ("PA14", "reserved_pin"),
        ("PC0", "unknown_pin"),
        ("PA9", "resource_conflict"),
    ],
)
def test_unavailable_gpio(profile: HardwareProfile, pin: str, code: str) -> None:
    raw = profile.model_dump(mode="json")
    raw["connections"][pin] = raw["connections"].pop("PA0")
    with pytest.raises(HardwareError, match=code):
        validate_profile(HardwareProfile.model_validate(raw))


def test_remap_is_a_pair(profile: HardwareProfile) -> None:
    raw = profile.model_dump(mode="json")
    raw["connections"]["USART1"][0].update(dut_tx="PB6", dut_rx="PB7")
    validate_profile(HardwareProfile.model_validate(raw))


def test_no_substitution_of_uart(profile: HardwareProfile) -> None:
    raw = profile.model_dump(mode="json")
    wires = raw["connections"]
    wires["USART2"] = wires.pop("USART1")
    wires["USART2"][0].update(dut_tx="PA2", dut_rx="PA3")
    with pytest.raises(HardwareError, match="resource_conflict"):
        validate_profile(HardwareProfile.model_validate(raw))
    del wires["PA2"], wires["PA3"]
    with pytest.raises(HardwareError, match="not_connected.*USART1"):
        check_hardware(
            HardwareProfile.model_validate(raw), read_document(REQUEST, HardwareRequirements)
        )


@pytest.mark.parametrize(
    ("change", "code"),
    [
        ({"interface": "UART9"}, "unknown_uart"),
        ({"interface": "USART2"}, "not_connected"),
        ({"interface": "USART3"}, "not_connected"),
        ({"instrument": "another"}, "unknown_instrument"),
        ({"instrument": "host_gpio"}, "unsupported_mode"),
    ],
)
def test_uart_request(
    profile: HardwareProfile, request_data: dict[str, Any], change: dict[str, str], code: str
) -> None:
    request_data["requirements"][0].update(change)
    with pytest.raises(HardwareError, match=code) as error:
        check_hardware(profile, HardwareRequirements.model_validate(request_data))
    assert error.value.path.startswith("requirements[0]")


@pytest.mark.parametrize(
    "change", [{"baudrate": 9600}, {"parity": "even"}, {"data_bits": 7}, {"stop_bits": "2"}]
)
def test_exact_mode(
    profile: HardwareProfile, request_data: dict[str, Any], change: dict[str, Any]
) -> None:
    request_data["requirements"][0]["mode"].update(change)
    with pytest.raises(HardwareError, match="unsupported_mode"):
        check_hardware(profile, HardwareRequirements.model_validate(request_data))


def test_incompatible_modes(profile: HardwareProfile, request_data: dict[str, Any]) -> None:
    uart = request_data["requirements"][0]
    other = uart | {"mode": uart["mode"] | {"baudrate": 9600}}
    request_data["requirements"].append(other)
    raw = profile.model_dump(mode="json")
    raw["instruments"]["serial"]["modes"].append(other["mode"])
    with pytest.raises(HardwareError, match="resource_conflict"):
        check_hardware(
            HardwareProfile.model_validate(raw), HardwareRequirements.model_validate(request_data)
        )


@pytest.mark.parametrize(
    "need",
    [
        {"capability": "digital_input", "pins": ["PA0"]},
        {"capability": "digital_output", "pins": ["PA5"]},
        {"capability": "edge_detection", "pins": ["PA1"]},
        {"capability": "logic_capture", "pins": ["PA4", "PA6"], "max_channel_skew_ns": 1000},
        {"capability": "logic_capture", "pins": ["PA6"], "min_sample_rate_hz": 1000000},
        {"capability": "pwm_generation", "pins": ["PA0"], "frequency_hz": 100},
        {"capability": "pulse_generation", "pins": ["PA1"], "frequency_hz": 100},
    ],
)
def test_no_unverified_modes(
    profile: HardwareProfile, request_data: dict[str, Any], need: dict[str, Any]
) -> None:
    request_data["requirements"] = [need]
    with pytest.raises(HardwareError, match="unsupported_mode"):
        check_hardware(profile, HardwareRequirements.model_validate(request_data))


def test_instrument_preference_and_explicit_requirement(
    profile: HardwareProfile, request_data: dict[str, Any]
) -> None:
    raw = profile.model_dump(mode="json")
    wires = raw["connections"]
    wires["PA5"].append({"role": "observe", "instrument": "host_gpio", "channel": "BCM24"})
    raw["instruments"]["alt"] = raw["instruments"]["host_gpio"] | {"priority": 1}
    wires["PA5"].append({"role": "observe", "instrument": "alt", "channel": "BCM17"})
    extended = HardwareProfile.model_validate(raw)
    assert (
        check_hardware(extended, HardwareRequirements.model_validate(request_data))[-1].channel
        == "BCM24"
    )
    read = request_data["requirements"][-1]
    request_data["requirements"].append(read | {"instrument": "alt"})
    result = check_hardware(extended, HardwareRequirements.model_validate(request_data))
    assert result[-1].instrument == "alt"
    assert len(result) == 5


def test_drive_and_observe_are_distinct(
    profile: HardwareProfile, request_data: dict[str, Any]
) -> None:
    raw = profile.model_dump(mode="json")
    raw["connections"]["PA0"].append(
        {"role": "observe", "instrument": "host_gpio", "channel": "BCM24"}
    )
    request_data["requirements"] = [
        {"capability": cap, "pins": ["PA0"]} for cap in ("digital_input", "digital_output")
    ]
    result = check_hardware(
        HardwareProfile.model_validate(raw), HardwareRequirements.model_validate(request_data)
    )
    assert [b.channel for b in result[-2:]] == ["BCM24", "BCM12"]
    raw["connections"]["PA0"][1]["role"] = "drive"
    with pytest.raises(HardwareError, match="resource_conflict"):
        validate_profile(HardwareProfile.model_validate(raw))


def test_platform_mismatch(profile: HardwareProfile, request_data: dict[str, Any]) -> None:
    request_data["target"]["platform"] = "other"
    with pytest.raises(HardwareError, match="platform_mismatch"):
        check_hardware(profile, HardwareRequirements.model_validate(request_data))


def test_no_os_binding_or_power_control(profile: HardwareProfile) -> None:
    raw = profile.model_dump(mode="json")
    with pytest.raises(ValidationError):
        HardwareProfile.model_validate(raw | {"power_control": True})
    raw["instruments"]["serial"]["path"] = "/dev/ttyUSB0"
    with pytest.raises(ValidationError):
        HardwareProfile.model_validate(raw)


@pytest.mark.parametrize("extra", ["version: 2", "x: &loop [*loop]", "x: !!python/tuple [1]"])
def test_invalid_yaml(tmp_path: Path, extra: str) -> None:
    path = tmp_path / "invalid.yaml"
    path.write_text(PROFILE.read_text(encoding="utf8") + "\n" + extra, encoding="utf8")
    with pytest.raises(ValueError, match="invalid.yaml"):
        read_document(path, HardwareProfile)


def test_cli(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main([str(PROFILE)]) == 0
    assert main([str(PROFILE), str(REQUEST)]) == 0
    assert "PA5 digital_input -> host_gpio.BCM27" in capsys.readouterr().out
    path = tmp_path / "wrong.yaml"
    path.write_text(REQUEST.read_text(encoding="utf8").replace("USART1", "USART2"), encoding="utf8")
    assert main([str(PROFILE), str(path)]) == 1
    assert "requirements[0] [not_connected] USART2" in capsys.readouterr().err
