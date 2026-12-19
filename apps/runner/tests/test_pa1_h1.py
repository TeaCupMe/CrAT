"""H1 with mock credentials, temporary files and the passive diagnostics' synthetic Pi."""

import json
import os
import stat
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from typing import Any
from unittest.mock import Mock
from uuid import uuid4

import pytest
from apps.runner.tests.test_pi_diagnostics import (
    EXAMPLES,
    MAP,
    PROBE,
    PROFILE,
    SCENARIO,
    SERIAL,
    Rig,
)
from apps.runner.tests.test_pi_diagnostics import rig as rig

from crat_runner import jlink_capture
from crat_runner import pa1_h1 as h1
from crat_runner.cli import main

TEMPLATE = EXAMPLES / "bench/blackpill-pa1-h1.template.json"
CHECKS = (
    "wiring_verified",
    "swd_nrst_verified",
    "bcm16_disconnected",
    "levels_compatible",
    "common_ground",
    "protection_verified",
    "no_backfeed",
    "boot_conflict_free",
    "exclusive_use",
    "readable_without_unlock",
    "automatic_unlock_disabled",
)


@dataclass
class Kit:
    source: h1.Readiness
    decision: Path
    values: dict[str, Any]
    serials: dict[Path, str]
    fake_process: Mock

    def save(self, **changes: object) -> None:
        self.decision.write_text(json.dumps({**self.values, **changes}))

    def cli(self) -> int:
        return main(
            [
                "check-pa1-h1",
                str(self.source.scenario),
                "--profile",
                str(self.source.profile),
                "--map",
                str(self.source.mapping),
                "--kit-id",
                str(self.source.kit_id),
            ]
        )


@pytest.fixture
def kit(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> Kit:
    # The Rig forbids open() on serial files or devices. Only supply synthetic labels.
    identity = {
        Path("/etc/machine-id"): "1" * 32,
        Path("/" + PROBE + "/serial"): "000123456789",
        Path("/" + SERIAL + "/serial"): "private-cp2102",
    }
    probe = Mock()
    monkeypatch.setattr(jlink_capture, "subprocess", probe)
    monkeypatch.setattr(h1, "service_group", lambda: 1234)
    monkeypatch.setattr(h1, "check_ownership", Mock())
    installation = rig.root / "opt/SEGGER/JLink"
    monkeypatch.setattr(h1, "_COMMANDER", installation / "JLinkExe")
    monkeypatch.setattr(h1, "text", identity.__getitem__)
    monkeypatch.setattr(h1, "_now", lambda: datetime(2026, 1, 2, tzinfo=UTC))
    decision = rig.root / "decision.json"
    monkeypatch.setattr(h1, "_DECISION", decision)
    source = h1.Readiness(
        rig.put("installed/scenario.yaml", SCENARIO.read_bytes()),
        rig.put("installed/profile.yaml", PROFILE.read_bytes()),
        rig.put("installed/map.json", MAP.read_bytes()),
        uuid4(),
    )
    data: dict[str, Any] = {
        "schema": "crat.blackpill.pa1.h1/1",
        "decision": "ALLOW_H2_READ_ONLY",
        "engineer": "synthetic-engineer",
        "kit_id": str(source.kit_id),
        "valid_from": "2026-01-02T00:00:00Z",
        "valid_until": "2026-01-02T03:00:00Z",
        "marking": "STM32F411CEU6",
        "pcb_revision": "mock-v1",
        "schematic": "fixture",
        "bootloader": "absent",
        "power_source": "fixture-power",
        "clock_source": "fixture-clock",
        "pa1_series_ohm": 999,
        **dict.fromkeys(CHECKS, True),
        "commander_sha256": sha256((installation / "JLinkExe").read_bytes()).hexdigest(),
        "libjlinkarm_sha256": sha256((installation / "libjlinkarm.so").read_bytes()).hexdigest(),
        "scenario_sha256": sha256(SCENARIO.read_bytes()).hexdigest(),
        "profile_sha256": sha256(PROFILE.read_bytes()).hexdigest(),
        "map_sha256": sha256(MAP.read_bytes()).hexdigest(),
        "host_sha256": sha256(("1" * 32).encode()).hexdigest(),
        "jlink_sha256": sha256(b"000123456789").hexdigest(),
        "cp2102_sha256": sha256(b"private-cp2102").hexdigest(),
    }
    item = Kit(source, decision, data, identity, probe)
    item.save()
    return item


def test_template_is_not_approval(kit: Kit, rig: Rig) -> None:
    template = json.loads(TEMPLATE.read_bytes())
    assert template.keys() == kit.values.keys()
    assert template.pop("decision") == "UNDECIDED"
    assert template.pop("schema") == kit.values["schema"] and set(template.values()) == {None}
    kit.decision.write_bytes(TEMPLATE.read_bytes())
    assert kit.cli() == 1
    kit.decision.unlink()
    assert not kit.source.check()["h2_read_ready"]
    with pytest.raises(PermissionError):
        kit.source.reader()
    assert not rig.checked


def test_cli_is_passive_and_redacted(
    kit: Kit, rig: Rig, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    constructor = Mock()
    monkeypatch.setattr(h1, "Commander", constructor)
    assert kit.cli() == 0
    out = capsys.readouterr().out
    status = json.loads(out)
    assert status["h2_read_ready"] and not status["dut_access"]
    assert not status["jobs_authorized"] and not status["write_authorized"]
    assert all(
        word not in out
        for word in (
            *kit.serials.values(),
            "123456789",
            str(kit.source.kit_id),
            "synthetic-engineer",
            "SECRET",
        )
    )
    assert rig.gpio and rig.timers == [10, 0]
    assert PROBE + "/descriptors" in rig.monitored
    constructor.assert_not_called()
    kit.fake_process.Popen.assert_not_called()


@pytest.mark.parametrize(
    "changes",
    [
        {"valid_from": "2026-01-02T00:00:01Z"},
        {"valid_from": "2026-01-01T00:00:00Z", "valid_until": "2026-01-02T00:00:00Z"},
        {"valid_until": "2026-01-02T03:00:00"},
        {"valid_until": "2026-02-31T00:00:00Z"},
        {"decision": "REVOKED"},
        {"decision": "ALLOW"},
        {"allow_flash": True},
        {"engineer": " "},
        {"kit_id": str(uuid4())},
        {"marking": "STM32F411CE"},
        {"pcb_revision": None},
        {"pcb_revision": "UNKNOWN"},
        {"pcb_revision": "неизвестна"},
        {"schematic": ""},
        {"power_source": "TBD"},
        {"clock_source": "?"},
        {"bootloader": "unsure"},
        {"pa1_series_ohm": True},
        {"pa1_series_ohm": 0},
        {"pa1_series_ohm": -1},
        {"wiring_verified": 1},
        *[{key: False} for key in CHECKS],
    ],
)
def test_incomplete_or_invalid_decision(kit: Kit, rig: Rig, changes: dict[str, object]) -> None:
    kit.save(**changes)
    assert not kit.source.check()["h2_read_ready"]
    assert not rig.checked


def test_ambiguous_files(kit: Kit, rig: Rig) -> None:
    original = kit.decision.read_bytes()
    for content in (b'{"decision":"REVOKED",' + original[1:], b"x" * 16385, b"\xff", b"[]"):
        kit.decision.write_bytes(content)
        assert not kit.source.check()["h2_read_ready"]
    assert not rig.checked


@pytest.mark.parametrize("target", ["scenario", "profile", "mapping"])
def test_digest_before_diagnostics(kit: Kit, rig: Rig, target: str) -> None:
    document: Path = getattr(kit.source, target)
    document.write_bytes(document.read_bytes() + b"\n")
    assert kit.source.check()["problem"] == "document_changed"
    assert not rig.checked


def test_wiring_cannot_be_overridden_by_digest(kit: Kit, rig: Rig) -> None:
    data = kit.source.profile.read_bytes().replace(b"PA1:", b"PA5:")
    kit.source.profile.write_bytes(data)
    kit.save(profile_sha256=sha256(data).hexdigest())
    assert kit.source.check()["problem"] == "unsupported_wiring"
    assert not rig.checked


@pytest.mark.parametrize("name", ["JLinkExe", "libjlinkarm.so"])
def test_reader_invalidated_by_new_jlink_software(kit: Kit, rig: Rig, name: str) -> None:
    reader = kit.source.reader()
    assert reader.authorize()
    path = rig.root / "opt" / "SEGGER" / "JLink" / name
    original = path.read_bytes()
    path.write_bytes(original + b"changed")
    assert not reader.authorize()
    assert kit.source.check()["problem"] == "jlink_installation_changed"
    path.write_bytes(original)
    assert not reader.authorize()
    assert kit.source.reader().authorize()
    kit.fake_process.Popen.assert_not_called()


def test_reader_rechecks_probe_and_revocation(kit: Kit, rig: Rig) -> None:
    reader = kit.source.reader()
    assert reader.serial == "123456789" and reader.speed_khz == 1000
    assert reader.serial not in repr(reader)
    assert reader.authorize()
    assert rig.monitored.count(PROBE + "/descriptors") == 2
    kit.save(decision="REVOKED")
    assert not reader.authorize()
    kit.save()
    assert not reader.authorize()
    fresh = kit.source.reader()
    rig.put(PROBE + "/descriptors", b"x" * 18)
    assert not fresh.authorize()
    kit.fake_process.Popen.assert_not_called()


@pytest.mark.parametrize("which", [0, 1, 2])
def test_live_identity_required(kit: Kit, which: int) -> None:
    reader = kit.source.reader()
    key = list(kit.serials)[which]
    kit.serials[key] += "5"
    assert not reader.authorize()
    assert not kit.source.check()["h2_read_ready"]


def test_monotonic_expiry_and_decision_replacement(
    kit: Kit, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(h1, "monotonic", lambda: 20.0)
    reader = kit.source.reader()
    monkeypatch.setattr(h1, "monotonic", lambda: 20.0 + 3 * 3600)
    assert not reader.authorize()
    other = kit.source.reader()
    kit.save(valid_until="2026-01-04T00:00:00Z")
    assert not other.authorize()


def test_revocation_during_scan(kit: Kit, monkeypatch: pytest.MonkeyPatch) -> None:
    scan = h1.diagnose

    def withdrawing(*args: Any, **kwargs: Any) -> dict[str, Any]:
        data = scan(*args, **kwargs)
        kit.decision.unlink()
        return data

    monkeypatch.setattr(h1, "diagnose", withdrawing)
    assert not kit.source.check()["h2_read_ready"]


def test_diagnostics_fail_closed(kit: Kit, rig: Rig) -> None:
    rig.tty_driver = "other"
    assert kit.source.check()["problem"] == "diagnostics_failed"
    rig.tty_driver = "cp210x"
    rig.uid = 0
    assert not kit.source.check()["h2_read_ready"]


@pytest.mark.parametrize(
    ("mode", "uid", "gid", "count"),
    [
        (0o644, 0, 22, 1),
        (0o660, 0, 22, 1),
        (0o640, 1, 22, 1),
        (0o640, 0, 23, 1),
        (0o640, 0, 22, 2),
    ],
)
def test_untrusted_decision_permissions(mode: int, uid: int, gid: int, count: int) -> None:
    h1.check_ownership(
        os.stat_result((stat.S_IFREG | 0o640, 1, 1, 1, 0, 22, 10, 0, 0, 0)), private_group=22
    )
    info = os.stat_result((stat.S_IFREG | mode, 1, 1, count, uid, gid, 10, 0, 0, 0))
    with pytest.raises(ValueError):
        h1.check_ownership(info, private_group=22)
    with pytest.raises(ValueError):
        h1.check_ownership(
            os.stat_result((stat.S_IFDIR | 0o775, 1, 1, 1, 0, 22, 10, 0, 0, 0)), folder=True
        )


def test_reenumeration_and_profile_change(kit: Kit, rig: Rig) -> None:
    reader = kit.source.reader()
    rig.put(PROBE + "/devnum", "7")
    assert not reader.authorize()
    rig.put(PROBE + "/devnum", "6")
    assert not reader.authorize()
    reader = kit.source.reader()
    kit.source.mapping.write_bytes(MAP.read_bytes() + b"\n")
    assert not reader.authorize()


def test_expiry_during_diagnostics(kit: Kit, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        h1,
        "_now",
        Mock(side_effect=[datetime(2026, 1, 2, tzinfo=UTC), datetime(2026, 1, 2, 3, tzinfo=UTC)]),
    )
    assert kit.source.check()["problem"] == "outside_validity"
