from pathlib import Path

from tools.bench_inventory import inventory


def put(root: Path, path: str, text: str = "") -> None:
    file = root / path
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(text, encoding="utf-8")


def test_missing(tmp_path: Path):
    assert inventory(tmp_path)["problems"] == [
        "host_model",
        "host_os",
        "gpio_missing",
        "probe_missing",
        "serial_missing",
    ]


def test_candidates(tmp_path: Path):
    put(tmp_path, "proc/device-tree/model", "Raspberry Pi 3 Model B Rev 1.2\0")
    put(tmp_path, "etc/os-release", 'ID=ubuntu\nVERSION_ID="24.04"\n')
    put(tmp_path, "dev/gpiochip0")
    put(tmp_path, "sys/bus/usb/devices/1-1/product", "J-Link")
    put(tmp_path, "sys/bus/usb/devices/1-2/product", "CP2102 USB to UART Bridge Controller")
    put(tmp_path, "dev/ttyUSB0")
    assert inventory(tmp_path)["problems"] == ["tty_unresolved"]
    put(tmp_path, "sys/bus/usb/devices/1-3/product", "CP210x USB UART")
    assert inventory(tmp_path)["problems"] == ["serial_ambiguous"]


def test_detects_port_without_opening_it(tmp_path: Path):
    import pytest

    put(tmp_path, "proc/device-tree/model", "Raspberry Pi 3 Model B")
    put(tmp_path, "etc/os-release", 'ID=ubuntu\nVERSION_ID="24.04"\n')
    put(tmp_path, "dev/gpiochip0")
    put(tmp_path, "sys/bus/usb/devices/1-1/product", "J-Link")
    put(tmp_path, "sys/bus/usb/devices/1-2/product", "CP2102")
    put(tmp_path, "dev/ttyUSB1")
    tty = tmp_path / "sys/class/tty/ttyUSB1"
    tty.parent.mkdir(parents=True)
    try:
        tty.symlink_to(tmp_path / "sys/bus/usb/devices/1-2/ttyUSB1", target_is_directory=True)
    except OSError:
        pytest.skip("Cannot create symlinks")
    result = inventory(tmp_path)
    assert result["problems"] == []
    assert result["admission"] == "requires_engineer"
    put(tmp_path, "sys/bus/usb/devices/1-4/product", "J-Link")
    assert inventory(tmp_path)["problems"] == ["probe_ambiguous"]
