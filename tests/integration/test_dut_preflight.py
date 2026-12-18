import hashlib
import json
from pathlib import Path
from struct import pack
from unittest.mock import patch

import pytest
from tools.check_dut import main

EXAMPLES = Path(__file__).resolve().parents[2] / "examples"
BLACK = str(EXAMPLES / "profiles/blackpill_basic.yaml")
BLUE = str(EXAMPLES / "profiles/bluepill_basic.yaml")
F411 = str(EXAMPLES / "scenarios/uart_gpio_control_f411.yaml")
F103 = str(EXAMPLES / "scenarios/uart_gpio_control.yaml")


def test_preflight_without_hardware(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    image = pack("<II", 0x20020000, 0x08000009) + b"\0\0"
    path = tmp_path / "lab.bin"
    path.write_bytes(image)
    with patch("tools.check_dut.inventory") as detect:
        assert main([BLACK, F411, "--firmware", str(path)]) == 0
        detect.assert_not_called()
    data = json.loads(capsys.readouterr().out)
    assert data["declared_platform"] == "stm32f411ceu6"
    assert not data["dut_verified"] and data["admission"] == "requires_engineer"
    assert data["firmware"] == {"size_bytes": 10, "sha256": hashlib.sha256(image).hexdigest()}
    assert {b["endpoint"] for b in data["bindings"]} >= {"SWD", "USART1", "NRST", "PA5"}
    assert main([BLUE, F103, "--firmware", str(path)]) == 1
    assert path.read_bytes() == image
    path.write_bytes(image.ljust(65537, b"\0"))
    assert main([BLACK, F411, "--firmware", str(path)]) == 1


@pytest.mark.parametrize(("profile", "scenario"), [(BLACK, F103), (BLUE, F411)])
def test_preflight_wrong_target(profile: str, scenario: str, capsys: pytest.CaptureFixture[str]):
    with patch("tools.check_dut.inventory") as detect:
        assert main([profile, scenario, "--expect-usb", "1-1.5", "1-1.4"]) == 1
        detect.assert_not_called()
    assert "platform_mismatch" in json.loads(capsys.readouterr().out)["error"]


@pytest.mark.parametrize("problems", [[], ["serial_access_unavailable"]])
def test_usb_preflight_never_authorizes_dut(
    problems: list[str], capsys: pytest.CaptureFixture[str]
):
    with patch("tools.check_dut.inventory", return_value={"problems": problems}) as detect:
        assert main([BLACK, F411, "--expect-usb", "1-1.5", "1-1.4"]) == int(bool(problems))
        detect.assert_called_once_with(Path("/"), usb_access=True, expect_usb=("1-1.5", "1-1.4"))
    data = json.loads(capsys.readouterr().out)
    assert data["host_inventory"]["problems"] == problems
    assert data["firmware"] is None and data["admission"] == "requires_engineer"
    assert not data["dut_verified"]
