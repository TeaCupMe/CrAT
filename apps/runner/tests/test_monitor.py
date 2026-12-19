"""Monitor-only enrollment and presence checks. No device calls, even on Linux."""

import json
import os
import sys
from hashlib import sha256
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest

from crat_contracts import api
from crat_runner import monitor
from crat_runner.bench_map import BenchMap, Inventory
from crat_runner.claims import HTTPSMonitor, Rejected
from crat_runner.cli import main
from crat_runner.pi_inventory import PiInventory

EXAMPLES = Path(__file__).resolve().parents[3] / "examples"
MAP = EXAMPLES / "bench/pi3-map.json"
SELECTORS = BenchMap.model_validate_json(MAP.read_bytes())
SNAPSHOT = Inventory.model_validate_json((EXAMPLES / "bench/synthetic-inventory.json").read_bytes())
PROFILE = (EXAMPLES / "profiles/blackpill_basic.yaml").read_bytes()
JOB = api.Assignment.model_validate(
    json.loads((EXAMPLES / "contracts/runner.json").read_bytes())["assignment"]
)
AUTH = api.RunnerCredentials(
    schema_version="1.0",
    runner_id=uuid4(),
    bench_id=JOB.run.bench_id,
    token="SECRET-credential",
    protocol_version="1.1",
    timing=api.RunnerTiming(),
    profile=JOB.profile.model_copy(update={"sha256": sha256(PROFILE).hexdigest()}),
)
ACK = api.HeartbeatAck(
    schema_version="1.0",
    profile=AUTH.profile,
    protocol_version=AUTH.protocol_version,
    timing=AUTH.timing,
    action="MAINTENANCE",
)


@pytest.mark.parametrize(
    ("issue", "probe", "serial", "gpio"),
    [
        ("ok", "DETECTED", "DETECTED", "DETECTED"),
        ("missing", "MISSING", "MISSING", "DETECTED"),
        ("probe", "MISSING", "DETECTED", "DETECTED"),
        ("serial", "DETECTED", "MISSING", "DETECTED"),
        ("multiple", "AMBIGUOUS", "AMBIGUOUS", "AMBIGUOUS"),
        ("denied", "INACCESSIBLE", "INACCESSIBLE", "INACCESSIBLE"),
        ("port", "UNKNOWN", "DETECTED", "DETECTED"),
        ("driver", "DETECTED", "UNKNOWN", "DETECTED"),
        ("chip", "DETECTED", "DETECTED", "MISSING"),
        ("timeout", "UNKNOWN", "UNKNOWN", "UNKNOWN"),
    ],
)
def test_monitor_transmits_role_only(issue: str, probe: str, serial: str, gpio: str) -> None:
    state = SNAPSHOT.model_copy(deep=True)
    devices = state.usb_candidates
    if issue in ("missing", "probe"):
        devices.probe.clear()
    if issue in ("missing", "serial"):
        devices.serial.clear()
    if issue == "multiple":
        devices.probe.append(devices.probe[0])
        devices.serial.append(devices.serial[0])
        state.problems.append("gpio_ambiguous")
    elif issue == "denied":
        for role in ("probe", "serial"):
            state.usb_access[role] = state.usb_access[role].model_copy(
                update={"status": "access_denied"}
            )
        state.problems.append("gpio_access_denied")
    elif issue == "port":
        devices.probe[0] = devices.probe[0].model_copy(update={"port": "9-5"})
    elif issue == "driver":
        devices.serial[0].drivers.clear()
    elif issue == "chip":
        state.gpio.clear()
        state.problems.append("gpio_controller_unresolved")
    heartbeat = monitor.presence(AUTH, SELECTORS, None if issue == "timeout" else state)
    assert heartbeat.state == "INITIALIZING" and heartbeat.self_test == "PENDING"
    assert [i.presence for i in heartbeat.instruments] == [probe, serial, gpio]
    assert all(
        set(i.model_dump()) == {"instrument", "driver", "presence"} for i in heartbeat.instruments
    )
    encoded = heartbeat.model_dump_json()
    assert not any(
        text in encoded
        for text in ("SECRET", "ttyUSB", "gpiochip", "2-2.1", "BCM27", "/dev/", "CP2102")
    )


def test_monitor_is_not_a_work_client() -> None:
    client = HTTPSMonitor("https://test.invalid")
    assert not callable(client)
    assert not any(
        hasattr(client, op)
        for op in ("renew", "file", "flashing", "progress", "complete", "manifest")
    )


def test_scan_uses_passive_inventory_only(monkeypatch: pytest.MonkeyPatch) -> None:
    timers: list[int] = []
    monkeypatch.setattr(monitor, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setattr(
        monitor,
        "os",
        SimpleNamespace(geteuid=lambda: 1001, uname=lambda: SimpleNamespace(machine="aarch64")),
    )
    monkeypatch.setattr(
        monitor,
        "signal",
        SimpleNamespace(signal=Mock(), alarm=timers.append, SIGALRM=14, SIG_DFL=0),
    )
    monkeypatch.setattr(
        monitor, "text", Mock(side_effect=[SNAPSHOT.host, 'ID=ubuntu\nVERSION_ID="24.04"'] * 2)
    )
    collect = Mock(side_effect=[(SNAPSHOT, "not_requested"), monitor.Expired])
    monkeypatch.setattr(PiInventory, "collect", collect)
    assert monitor.scan(SELECTORS) == SNAPSHOT
    collect.assert_called_once_with(SNAPSHOT.host, SNAPSHOT.os, False)
    assert monitor.scan(SELECTORS) is None
    assert timers == [10, 0, 10, 0]


@pytest.fixture
def peer(monkeypatch: pytest.MonkeyPatch) -> Mock:
    server = Mock(spec=HTTPSMonitor)
    server.register.return_value = AUTH
    server.profile.return_value = PROFILE
    server.heartbeat.return_value = ACK
    monkeypatch.setattr(monitor, "HTTPSMonitor", Mock(return_value=server))
    monkeypatch.setattr(monitor, "scan", Mock(return_value=SNAPSHOT))
    monkeypatch.setattr(sys, "stdin", StringIO("SECRET-invite\n"))
    return server


def provision(folder: Path) -> int:
    return main(["register-monitor-pi", "--origin", "https://test.invalid", "--state", str(folder)])


def command(folder: Path, *, once: bool = True) -> int:
    return main(
        ["monitor-pi", "--state", str(folder), "--map", str(MAP), *(["--once"] if once else [])]
    )


def test_enrollment_and_restart(
    tmp_path: Path, peer: Mock, capsys: pytest.CaptureFixture[str]
) -> None:
    folder = tmp_path / "monitor"
    assert provision(folder) == 0
    assert provision(folder) == 2
    peer.register.assert_called_once()
    assert peer.register.call_args.args[0].token == "SECRET-invite"
    assert not (folder / "identity.json").exists()
    assert command(folder) == command(folder) == 0
    assert peer.heartbeat.call_count == 2 and not (folder / "controller.sqlite").exists()
    output = capsys.readouterr()
    assert "SECRET" not in output.err + output.out
    assert "DETECTED" in output.out
    assert main(["serve-virtual", "--state", str(folder), "--once"]) == 2
    assert (
        main(["register-virtual", "--state", str(folder), "--origin", "https://test.invalid"]) == 2
    )
    assert not (folder / "owner.sqlite").exists()
    if os.name == "posix":
        token = folder / "monitor-identity.json"
        assert token.stat().st_mode & 0o777 == 0o600
        token.chmod(0o644)
        assert command(folder) == 2


def test_never_use_virtual_state(tmp_path: Path, peer: Mock) -> None:
    folder = tmp_path / "virtual"
    folder.mkdir(mode=0o700)
    (folder / "identity.json").write_text("SECRET")
    assert command(folder) == provision(folder) == 2
    assert not peer.mock_calls and not (folder / "monitor-owner.sqlite").exists()


def test_invalid_profile_prevents_scan(
    tmp_path: Path, peer: Mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    forbidden = Mock(side_effect=AssertionError("probe before verification"))
    monkeypatch.setattr(monitor, "scan", forbidden)
    folder = tmp_path / "monitor"
    assert provision(folder) == 0
    peer.profile.return_value = PROFILE + b" "
    assert command(folder) == 2
    peer.profile.side_effect = Rejected(404, "not_found")
    assert command(folder, once=False) == 2
    forbidden.assert_not_called()
    peer.heartbeat.assert_not_called()


def test_pi3_pa1_map_rejects_unwired_observation_before_scan(
    tmp_path: Path, peer: Mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = tmp_path / "monitor"
    assert provision(folder) == 0
    source = (EXAMPLES / "bench/blackpill-pa1-pi3.json").read_text("utf8")
    selectors = BenchMap.model_validate_json(source)
    assert (selectors.probe.port, selectors.serial.port) == ("1-1.5", "1-1.4")
    scan = Mock(return_value=None)
    monkeypatch.setattr(monitor, "scan", scan)
    mapping = tmp_path / "map.json"
    args = ["monitor-pi", "--state", str(folder), "--map", str(mapping), "--once"]
    mapping.write_text(source.replace("BCM27", "BCM16"), encoding="utf8")
    assert main(args) == 2
    scan.assert_not_called()
    peer.heartbeat.assert_not_called()
    mapping.write_text(source, encoding="utf8")
    assert main(args) == 0
    scan.assert_called_once_with(selectors)


def test_loop_resamples_on_retry_and_stops_on_revocation(
    tmp_path: Path, peer: Mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = tmp_path / "monitor"
    assert provision(folder) == 0
    offline = SNAPSHOT.model_copy(deep=True)
    offline.usb_candidates.serial.clear()
    monkeypatch.setattr(monitor, "scan", Mock(side_effect=[SNAPSHOT, offline, SNAPSHOT]))
    waits: list[int] = []
    monkeypatch.setattr(monitor, "sleep", waits.append)
    peer.heartbeat.side_effect = [Rejected(503, "busy", 3), ACK, Rejected(401, "revoked")]
    assert command(folder, once=False) == 2
    assert waits == [3, ACK.timing.heartbeat_seconds]
    assert [c.args[1].instruments[1].presence for c in peer.heartbeat.call_args_list] == [
        "DETECTED",
        "MISSING",
        "DETECTED",
    ]
    peer.profile.assert_called_once()
