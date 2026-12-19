"""H5/H6 reads synthetic documents only, even with apparently healthy adapters."""

import json
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from tools.check_bench_map import main

EXAMPLES = Path(__file__).resolve().parents[2] / "examples"
MAP = EXAMPLES / "bench/pi3-map.json"
INVENTORY = EXAMPLES / "bench/synthetic-inventory.json"
BLACK = str(EXAMPLES / "profiles/blackpill_basic.yaml")
BLUE = str(EXAMPLES / "profiles/bluepill_basic.yaml")
F411 = str(EXAMPLES / "scenarios/uart_gpio_control_f411.yaml")
F103 = str(EXAMPLES / "scenarios/uart_gpio_control.yaml")
type Data = dict[str, Any]


@pytest.fixture
def snapshot() -> Data:
    return json.loads(INVENTORY.read_bytes())


def check(
    folder: Path,
    capture: pytest.CaptureFixture[str],
    snapshot: Data | str,
    *,
    profile: str = BLACK,
    scenario: str = F411,
    selectors: Path = MAP,
    matches: bool = False,
) -> Data:
    path = folder / "sample.json"
    path.write_text(
        snapshot if isinstance(snapshot, str) else json.dumps(snapshot), encoding="utf8"
    )
    argv = [profile, scenario, "--inventory", str(path), "--map", str(selectors)]
    with patch("tools.bench_inventory.inventory", side_effect=AssertionError):
        assert main(argv) == int(not matches)
    out = capture.readouterr()
    assert not out.err
    assert all(
        private not in out.out
        for private in ("/dev/", "ttyUSB", "ttyACM", "private-value", "2-2.1", "2-2.2")
    )
    report = json.loads(out.out)
    assert report["snapshot_matches"] is matches
    assert report["admission"] == "requires_engineer" and report["dut_verified"] is False
    assert set(report["engineering_checks"]) == {"H1", "H2", "H5"}
    return report


@pytest.mark.parametrize(("profile", "scenario"), [(BLACK, F411), (BLUE, F103)])
def test_binding_ignores_enumeration_order(
    profile: str, scenario: str, snapshot: Data, tmp_path: Path, capsys: pytest.CaptureFixture[str]
):
    def run() -> Data:
        return check(tmp_path, capsys, snapshot, profile=profile, scenario=scenario, matches=True)

    before = run()
    assert before["instruments"]["probe"]["channels"] == ["NRST", "SWD"]
    assert before["instruments"]["serial"]["channels"] == ["USART1"]
    assert before["instruments"]["gpio"]["channels"] == ["BCM27"]
    assert not before["excluded"] and not before["problems"]
    snapshot["gpio"] = snapshot["gpio_candidates"] = ["gpiochip0"]
    snapshot["gpio_info"] = {
        "gpiochip0": dict(snapshot["gpio_info"]["gpiochip7"], name="gpiochip0")
    }
    snapshot["gpio_labels"] = {"gpiochip0": "pinctrl-bcm2835"}
    snapshot["usb_candidates"]["probe"][0].update(product="private-value", tty=[], drivers=[])
    snapshot["usb_candidates"]["serial"][0]["tty"] = ["ttyUSB0"]
    snapshot["usb_access"]["serial"]["path"] = "/dev/ttyUSB0"
    snapshot["usb_access"]["probe"]["path"] = "/dev/bus/usb/002/115"
    assert run() == before


@pytest.mark.parametrize("scope", ["bench", "host"])
def test_observed_extra_chip_denials_do_not_hide_known_controller(
    scope: str, snapshot: Data, tmp_path: Path, capsys: pytest.CaptureFixture[str]
):
    extra = {"gpiochip1": {"error": "EACCES"}, "gpiochip2": {"error": "EACCES"}}
    warnings = [f"{name}_access_denied" for name in extra]
    snapshot.update(
        scope=scope,
        host="Raspberry Pi 3 Model B Rev 1.2",
        gpio=["gpiochip0", *extra],
        gpio_info={
            "gpiochip0": {"name": "gpiochip0", "label": "pinctrl-bcm2835", "lines": 54},
            **extra,
        },
        gpio_labels={"gpiochip0": "pinctrl-bcm2835", "gpiochip1": "", "gpiochip2": ""},
        gpio_candidates=["gpiochip0"],
        problems=["gpio_info_unavailable"] if scope == "bench" else [],
        warnings=warnings if scope == "host" else [],
    )
    if scope == "host":
        snapshot.pop("usb_access")
        snapshot["usb_candidates"] = {"probe": [], "serial": []}
    report = check(tmp_path, capsys, snapshot)
    assert report["instruments"]["gpio"]["status"] == "candidate"
    assert report["warnings"] == warnings
    assert "partial_gpio_inventory" in report["problems"]
    assert report["excluded"] == ([] if scope == "bench" else ["probe", "serial"])


@pytest.mark.parametrize(
    ("role", "fault", "reason"),
    [
        ("probe", "missing", "missing"),
        ("probe", "duplicate", "ambiguous"),
        ("probe", "moved", "binding_mismatch"),
        ("probe", "id", "binding_mismatch"),
        ("probe", "com", "wrong_usb_node"),
        ("probe", "denied", "access_unavailable"),
        ("serial", "missing", "missing"),
        ("serial", "duplicate", "ambiguous"),
        ("serial", "id", "binding_mismatch"),
        ("serial", "moved", "binding_mismatch"),
        ("serial", "driver", "driver_missing"),
        ("serial", "tty", "tty_unresolved"),
        ("serial", "hub", "tty_unresolved"),
        ("serial", "com", "wrong_tty_node"),
        ("serial", "denied", "access_unavailable"),
        ("serial", "conflict", "inventory_conflict"),
    ],
)
def test_adapter_failure_is_local(
    role: str,
    fault: str,
    reason: str,
    snapshot: Data,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
):
    devices = snapshot["usb_candidates"][role]
    usb = devices[0]
    if fault == "missing":
        devices.clear()
    elif fault == "duplicate":
        devices.append(dict(usb, port="2-2.3"))
    elif fault == "moved":
        usb["port"] = "2-2.3"
    elif fault == "id":
        usb.update(vid="ffff", product="J-Link" if role == "probe" else "CP2102")
    elif fault == "com":
        snapshot["usb_access"][role]["path"] = "/dev/ttyACM7"
    elif fault == "driver":
        usb["drivers"] = ["cdc_acm"]
    elif fault == "tty":
        usb["tty"].append("ttyUSB9")
    elif fault == "hub":
        snapshot["other_usb"] = [dict(usb, port="2-2", vid="0001", pid="0002")]
    elif fault == "conflict":
        snapshot["problems"] = ["serial_binding_mismatch"]
    else:
        snapshot["usb_access"][role]["status"] = "access_denied"
    report = check(tmp_path, capsys, snapshot)
    assert report["excluded"] == [role]
    assert reason in report["instruments"][role]["issues"]
    assert all(v["status"] == "candidate" for k, v in report["instruments"].items() if k != role)


@pytest.mark.parametrize(
    "fault", ["missing", "ambiguous", "EIO", "EACCES", "lines", "summary", "label"]
)
def test_gpio_is_recomputed_and_not_inferred_from_label_or_index(
    fault: str, snapshot: Data, tmp_path: Path, capsys: pytest.CaptureFixture[str]
):
    chips = snapshot["gpio_info"]
    if fault == "missing":
        chips.clear()
    elif fault in ("ambiguous", "EIO", "EACCES"):
        snapshot["gpio"].append("gpiochip8")
        chips["gpiochip8"] = (
            dict(chips["gpiochip7"], name="gpiochip8") if fault == "ambiguous" else {"error": fault}
        )
        if fault == "EACCES":
            snapshot["gpio_labels"]["gpiochip8"] = "pinctrl-bcm2835"
    elif fault == "lines":
        chips["gpiochip7"]["lines"] = 48
    elif fault == "summary":
        snapshot["gpio_candidates"] = ["gpiochip8"]
    else:
        snapshot["gpio_labels"]["gpiochip7"] = "unknown"
    assert check(tmp_path, capsys, snapshot)["excluded"] == ["gpio"]


def test_missing_permission_evidence_and_wrong_host(
    snapshot: Data, tmp_path: Path, capsys: pytest.CaptureFixture[str]
):
    snapshot.pop("usb_access")
    snapshot.update(host="Other SBC", os=["ubuntu", "22.04"])
    report = check(tmp_path, capsys, snapshot)
    assert report["excluded"] == ["probe", "serial"]
    assert report["problems"] == ["host_model", "host_os"]


def test_local_map_and_crossed_profiles(
    snapshot: Data, tmp_path: Path, capsys: pytest.CaptureFixture[str]
):
    for profile, scenario in ((BLACK, F103), (BLUE, F411)):
        report = check(tmp_path, capsys, snapshot, profile=profile, scenario=scenario)
        assert report["problems"] == ["platform_mismatch"]
    mapping = json.loads(MAP.read_bytes())
    selectors = tmp_path / "selectors.json"
    mapping["gpio"]["observe"] = ["BCM21"]
    selectors.write_text(json.dumps(mapping))
    assert check(tmp_path, capsys, snapshot, selectors=selectors)["excluded"] == ["gpio"]
    mapping["probe"]["port"] = mapping["serial"]["port"]
    selectors.write_text(json.dumps(mapping))
    assert check(tmp_path, capsys, snapshot, selectors=selectors)["problems"] == ["invalid_map"]


def test_invalid_or_sensitive_snapshot_is_not_reprinted(
    snapshot: Data, tmp_path: Path, capsys: pytest.CaptureFixture[str]
):
    for bad in (
        dict(snapshot, serial_number="private-value"),
        dict(snapshot, admission="approved"),
        dict(snapshot, schema="other"),
        '{"scope":"bench",' + json.dumps(snapshot)[1:],
        "x" * 1_048_577,
    ):
        assert check(tmp_path, capsys, bad)["problems"] == ["invalid_inventory"]
