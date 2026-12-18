import struct
from pathlib import Path
from unittest.mock import patch

from tools.bench_inventory import decode_chip, inventory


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


def test_reported_pi_disconnected(tmp_path: Path):
    put(tmp_path, "proc/device-tree/model", "Raspberry Pi 3 Model B Rev 1.2\0")
    put(tmp_path, "etc/os-release", 'ID=ubuntu\nVERSION_ID="24.04"\n')
    for chip in range(3):
        put(tmp_path, f"dev/gpiochip{chip}")
    put(tmp_path, "sys/bus/gpio/devices/gpiochip0/label", "test")
    assert inventory(tmp_path)["problems"] == ["probe_missing", "serial_missing"]
    report = inventory(tmp_path, host_only=True)
    assert report["scope"] == "host"
    assert report["problems"] == []
    assert report["gpio_labels"] == {"gpiochip0": "test", "gpiochip1": "", "gpiochip2": ""}
    assert report["admission"] == "requires_engineer"
    put(tmp_path, "etc/os-release", "ID=other")
    assert inventory(tmp_path, host_only=True)["problems"] == ["host_os"]


def test_other_usb_does_not_supply_admission_or_expose_serial(tmp_path: Path):
    usb = "sys/bus/usb/devices/1-1.2/"
    for key, value in {
        "idVendor": "abcd",
        "idProduct": "1234",
        "serial": "private",
        "product": "Unknown private device",
    }.items():
        put(tmp_path, usb + key, value)
    report = inventory(tmp_path)
    assert report["other_usb"] == [
        {"port": "1-1.2", "vid": "abcd", "pid": "1234", "product": "", "drivers": [], "tty": []}
    ]
    assert "private" not in str(report)
    assert report["usb_candidates"] == {"probe": [], "serial": []}


def test_optional_chip_info(tmp_path: Path):
    put(tmp_path, "dev/gpiochip0")
    put(tmp_path, "dev/gpiochip1")
    data = struct.pack("=32s32sI", b"gpiochip0", b"controller\0padding", 54)
    info = decode_chip(data)
    assert info == {"name": "gpiochip0", "label": "controller", "lines": 54}
    with patch("tools.bench_inventory.chip_info", side_effect=[info, {"error": "EACCES"}]) as read:
        assert inventory(tmp_path)["gpio_info"] == {}
        read.assert_not_called()
        report = inventory(tmp_path, host_only=True, gpio_info=True)
        assert read.call_count == 2
    assert report["gpio_info"] == {"gpiochip0": info, "gpiochip1": {"error": "EACCES"}}
    assert report["gpio_labels"] == {"gpiochip0": "controller", "gpiochip1": ""}
    assert "gpio_info_unavailable" in str(report["problems"])
    assert report["admission"] == "requires_engineer"


def test_observed_pi_partial_access_is_only_accepted_for_host_inventory(tmp_path: Path):
    put(tmp_path, "proc/device-tree/model", "Raspberry Pi 3 Model B Rev 1.2")
    put(tmp_path, "etc/os-release", 'ID=ubuntu\nVERSION_ID="24.04"\n')
    for index in range(3):
        put(tmp_path, f"dev/gpiochip{index}")
    denied = {"error": "EACCES"}
    bcm = {"name": "gpiochip0", "label": "pinctrl-bcm2835", "lines": 54}
    info = [bcm, denied, denied]
    with patch("tools.bench_inventory.chip_info", side_effect=info):
        result = inventory(tmp_path, gpio_info=True, host_only=True)
        assert result["problems"] == []
        assert result["gpio_candidates"] == ["gpiochip0"]
        assert result["warnings"] == ["gpiochip1_access_denied", "gpiochip2_access_denied"]
        assert result["admission"] == "requires_engineer"
    with patch("tools.bench_inventory.chip_info", side_effect=info):
        assert "gpio_info_unavailable" in str(inventory(tmp_path, gpio_info=True)["problems"])
    for first, second, error in [
        (denied, denied, "gpio_controller_missing"),
        (bcm, dict(bcm, name="gpiochip1"), "gpio_controller_ambiguous"),
        (bcm, {"error": "EIO"}, "gpio_info_unavailable"),
    ]:
        with patch("tools.bench_inventory.chip_info", side_effect=[first, second, denied]):
            report = inventory(tmp_path, gpio_info=True, host_only=True)
            assert error in str(report["problems"])


def test_segger_exact_usb_id_even_without_product(tmp_path: Path):
    put(tmp_path, "sys/bus/usb/devices/1-1.5/idVendor", "1366")
    put(tmp_path, "sys/bus/usb/devices/1-1.5/idProduct", "0105")
    put(tmp_path, "sys/bus/usb/devices/1-1.6/idVendor", "1366")
    put(tmp_path, "sys/bus/usb/devices/1-1.6/idProduct", "ffff")
    assert "probe_" not in str(inventory(tmp_path)["problems"])
    put(tmp_path, "sys/bus/usb/devices/1-1.6/product", "J-Link")
    assert "probe_ambiguous" in str(inventory(tmp_path)["problems"])


def test_pi_usb_tree_uses_nearest_device(tmp_path: Path):
    import pytest

    put(tmp_path, "proc/device-tree/model", "Raspberry Pi 3 Model B Rev 1.2")
    put(tmp_path, "etc/os-release", 'ID=ubuntu\nVERSION_ID="24.04"\n')
    put(tmp_path, "dev/gpiochip0")
    hub = "sys/bus/usb/devices/1-1"
    put(tmp_path, hub + "/idVendor", "0424")
    put(tmp_path, hub + "/idProduct", "9514")
    for port, vid, pid, product, tty in [
        ("1-1.4", "10c4", "ea60", "CP2102 USB to UART Bridge Controller", "ttyUSB0"),
        ("1-1.5", "1366", "0105", "", "ttyACM0"),
    ]:
        base = hub + "/" + port
        put(tmp_path, base + "/idVendor", vid)
        put(tmp_path, base + "/idProduct", pid)
        put(tmp_path, base + "/product", product)
        put(tmp_path, "dev/" + tty)
        node = tmp_path / base / "interface" / "tty" / tty
        node.mkdir(parents=True)
        link = tmp_path / "sys/class/tty" / tty
        link.parent.mkdir(parents=True, exist_ok=True)
        try:
            (tmp_path / "sys/bus/usb/devices" / port).symlink_to(
                tmp_path / base, target_is_directory=True
            )
            link.symlink_to(node, target_is_directory=True)
        except OSError:
            pytest.skip("Cannot create symlinks")
    result = inventory(tmp_path)
    assert result["problems"] == []
    assert result["admission"] == "requires_engineer"
    assert result["usb_candidates"] == {
        "probe": [
            {
                "port": "1-1.5",
                "product": "",
                "drivers": [],
                "vid": "1366",
                "pid": "0105",
                "tty": ["ttyACM0"],
            }
        ],
        "serial": [
            {
                "port": "1-1.4",
                "product": "CP2102 USB to UART Bridge Controller",
                "drivers": [],
                "vid": "10c4",
                "pid": "ea60",
                "tty": ["ttyUSB0"],
            }
        ],
    }
    assert result["other_usb"] == [
        {"port": "1-1", "product": "", "drivers": [], "vid": "0424", "pid": "9514", "tty": []}
    ]

    assert "usb_access" not in result
    ports = ("1-1.5", "1-1.4")
    put(tmp_path, hub + "/1-1.4/product", "")
    assert inventory(tmp_path, expect_usb=ports)["problems"] == []
    with patch("tools.bench_inventory.adapter_access") as access:
        swapped = inventory(tmp_path, expect_usb=("1-1.4", "1-1.5"), usb_access=True)
        assert swapped["problems"] == ["probe_binding_mismatch", "serial_binding_mismatch"]
        access.assert_not_called()
    assert swapped["admission"] == "requires_engineer"
    put(tmp_path, hub + "/1-1.5/busnum", "1")
    put(tmp_path, hub + "/1-1.5/devnum", "12")
    probe = tmp_path / "dev/bus/usb/001/012"
    serial = tmp_path / "dev/ttyUSB0"
    with (
        patch("tools.bench_inventory.stat.S_ISCHR", return_value=True),
        patch("tools.bench_inventory.os.access", side_effect=[False, True]) as check,
    ):
        put(tmp_path, "dev/bus/usb/001/012")
        result = inventory(tmp_path, usb_access=True)
        assert [call.args[0] for call in check.call_args_list] == [probe, serial]
    assert result["usb_access"] == {
        "probe": {"path": "/dev/bus/usb/001/012", "status": "access_denied"},
        "serial": {"path": "/dev/ttyUSB0", "status": "rw"},
    }
    assert result["admission"] == "requires_engineer"
    assert result["problems"] == ["probe_access_unavailable"]
    put(tmp_path, hub + "/1-1.5/devnum", "../123")
    result = inventory(tmp_path, usb_access=True)
    assert result["usb_access"] == {
        "probe": {"status": "usb_address_unavailable"},
        "serial": {"path": "/dev/ttyUSB0", "status": "not_character_device"},
    }
    assert result["problems"] == ["probe_access_unavailable", "serial_access_unavailable"]


def test_access_ambiguous_probe_and_missing_tty(tmp_path: Path):
    for port, product in enumerate(("J-Link", "J-Link", "CP2102")):
        put(tmp_path, f"sys/bus/usb/devices/1-{port}/product", product)
    assert inventory(tmp_path, usb_access=True)["usb_access"] == {}


def test_binding_checks_id_even_if_product_matches(tmp_path: Path):
    import pytest

    base = "sys/bus/usb/devices/1-1.4/"
    put(tmp_path, base + "product", "CP2102")
    put(tmp_path, base + "idVendor", "10c4")
    put(tmp_path, base + "idProduct", "ffff")
    ports = ("1-1.5", "1-1.4")
    assert "serial_binding_mismatch" in str(inventory(tmp_path, expect_usb=ports)["problems"])
    with pytest.raises(ValueError):
        inventory(tmp_path, expect_usb=ports, host_only=True)
