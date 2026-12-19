"""Exercise the local H2 CLI with a synthetic sysfs, approvals and fake Commander."""

import json
import os
import subprocess
import sys
from contextlib import nullcontext
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from struct import pack
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, Mock

import pytest
from apps.runner.tests.test_pa1_h1 import Kit
from apps.runner.tests.test_pa1_h1 import kit as kit
from apps.runner.tests.test_pi_diagnostics import PROBE, Rig
from apps.runner.tests.test_pi_diagnostics import rig as rig
from tools import check_f411_images as offline

from crat_runner import jlink_capture as link
from crat_runner import pa1_h2 as h2
from crat_runner import pi_diagnostics as pi
from crat_runner.cli import main


@dataclass
class Bench:
    kit: Kit
    process: MagicMock
    build: Path
    records: Path
    release: Path
    contents: dict[str, bytes]
    selected: str | None = None
    expect: bytes = b""
    device: int = 0x10006431
    density: int = 512
    corrupt: bool = False

    def respond(self, *, timeout: float) -> int:
        assert 0 < timeout <= 0.1
        args, options = self.kit.fake_process.Popen.call_args
        assert args[0][1:5] == ["-USB", "123456789", "-Device", "STM32F411CE"]
        assert options["stdout"] == options["stderr"] == subprocess.DEVNULL
        path = Path(options["cwd"])
        script = (path / "inspect.jlink").read_text().splitlines()
        expected = ["SaveBin idcode.bin 0xE0042000 4", "SaveBin flash-kib.bin 0x1FFF7A22 2"]
        if self.selected:
            expected.append(f"SaveBin readback.bin 0x08000000 0x{len(self.expect):X}")
            (path / "readback.bin").write_bytes(
                b"x" * len(self.expect) if self.corrupt else self.expect
            )
        assert script == [*expected, "Exit"]
        (path / "idcode.bin").write_bytes(pack("<I", self.device))
        (path / "flash-kib.bin").write_bytes(pack("<H", self.density))
        return 0

    def run(self, role: str | None = None, *, trial: bool = False, save: bool = False) -> int:
        self.selected = role
        source = self.kit.source
        args = [
            "capture-pa1-h2",
            str(source.scenario),
            "--profile",
            str(source.profile),
            "--map",
            str(source.mapping),
            "--kit-id",
            str(source.kit_id),
        ]
        if role is None:
            args.append("--identity-only")
        else:
            self.expect = self.contents[("pa1-brr136-" if trial else "") + role]
            args.extend(["--image", role, "--build", str(self.build)])
        if save:
            args.extend(["--readbacks", str(self.records)])
        if trial:
            args.append("--pa1-brr136")
        return main(args)


@pytest.fixture
def bench(kit: Kit, rig: Rig, monkeypatch: pytest.MonkeyPatch) -> Bench:
    release = rig.root / "releases" / ("a" * 20)
    (release / "venv").mkdir(parents=True)
    build, records = rig.root / "build", rig.root / "copies"
    build.mkdir()
    records.mkdir(mode=0o700)
    trusted: dict[str, bytes] = {}
    for prefix, manifest in (("", "f411.sha256"), ("pa1-brr136-", "f411-pa1-brr136.sha256")):
        rows: list[str] = []
        for role in ("reference", "partial"):
            name = prefix + role
            data = pack("<II", 0x20020000, 0x08000009) + b"SECRET-FIRMWARE" + name.encode()
            trusted[name] = data
            (build / (name + ".bin")).write_bytes(data)
            rows.append(f"{sha256(data).hexdigest()}  {name}.bin")
        (release / manifest).write_text("\n".join(rows))
    monkeypatch.setattr(offline, "BASELINE", release / "f411.sha256")
    monkeypatch.setattr(offline, "TRIAL", release / "f411-pa1-brr136.sha256")
    monkeypatch.setattr(h2, "_RELEASES", release.parent)
    monkeypatch.setattr(h2, "sys", SimpleNamespace(prefix=str(release / "venv"), platform="linux"))
    monkeypatch.setattr(h2, "exclusive_session", nullcontext)
    monkeypatch.setattr(link, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setattr(link, "os", SimpleNamespace(geteuid=lambda: 1155))
    kit.fake_process.TimeoutExpired = subprocess.TimeoutExpired
    kit.fake_process.DEVNULL = subprocess.DEVNULL
    process = MagicMock()
    kit.fake_process.Popen.return_value = process
    process.__enter__.return_value = process
    process.poll.return_value = 0
    value = Bench(kit, process, build, records, release, trusted)
    process.wait.side_effect = value.respond
    return value


@pytest.mark.parametrize("trial", [False, True])
def test_both_saved_and_offline_compatible(
    bench: Bench, trial: bool, capsys: pytest.CaptureFixture[str]
) -> None:
    for name in ("reference", "partial"):
        assert bench.run(name, trial=trial, save=True) == 0
        out = capsys.readouterr().out
        assert all(
            item not in out
            for item in (
                "SECRET",
                "123456789",
                str(bench.kit.source.kit_id),
                str(bench.build),
                "sha256",
                "synthetic-engineer",
            )
        )
        entry = json.loads(out)
        assert entry["saved"] and entry["ok"] and entry["image"] == name
        assert not entry["write_authorized"] and not entry["jobs_authorized"]
    copies = list(bench.records.iterdir())
    assert len(copies) == 6
    if os.name == "posix":
        assert all(p.stat().st_mode & 0o777 == 0o600 for p in copies)
    args = [str(bench.build), "--readbacks", str(bench.records)]
    if trial:
        args.append("--pa1-brr136")
    assert offline.main(args) == 0
    assert json.loads(capsys.readouterr().out)["readbacks"] == "matched"
    assert bench.run("partial", trial=trial, save=True) == 1
    assert json.loads(capsys.readouterr().out)["problem"] == "output_conflict"
    assert bench.kit.fake_process.Popen.call_count == 2


def test_no_persistent_copies_and_registers_only(
    bench: Bench, capsys: pytest.CaptureFixture[str]
) -> None:
    for role in (None, "reference"):
        assert bench.run(role) == 0
        report = json.loads(capsys.readouterr().out)
        assert report["ok"] and not report["saved"]
        assert not list(bench.records.iterdir())
        assert not bench.kit.fake_process.Popen.call_args.kwargs["cwd"].exists()
    with pytest.raises(SystemExit):
        bench.run(save=True)
    assert bench.kit.fake_process.Popen.call_count == 2


@pytest.mark.parametrize(
    "failure",
    ["corrupt", "id", "density", "unknown_role", "revoked", "replace", "manifest", "overflow"],
)
def test_refusals(bench: Bench, failure: str) -> None:
    if failure == "corrupt":
        bench.corrupt = True
    if failure == "id":
        bench.device = 0x410
    if failure == "density":
        bench.density = 256
    if failure == "unknown_role":
        assert not h2.capture(bench.kit.source, image="fake", build=bench.build)["ok"]
    elif failure == "revoked":
        bench.kit.save(decision="REVOKED")
    elif failure == "replace":
        # A digest provided alongside a replacement companion is not trusted.
        data = bench.contents["reference"]
        (bench.build / "partial.bin").write_bytes(data)
        (bench.build / "SHA256SUMS").write_text(sha256(data).hexdigest() + "  partial.bin")
    elif failure == "manifest":
        (bench.release / "f411.sha256").unlink()
    elif failure == "overflow":
        (bench.build / "reference.bin").write_bytes(b"x" * 65537)
    if failure != "unknown_role":
        assert bench.run("reference", save=True) == 1
    if failure not in {"corrupt", "id", "density"}:
        bench.kit.fake_process.Popen.assert_not_called()
    assert not list(bench.records.iterdir())


def test_wrong_set_and_revision(bench: Bench) -> None:
    assert bench.run("reference", save=True) == 0
    before = {path: path.read_bytes() for path in bench.records.iterdir()}
    assert bench.run("partial", trial=True, save=True) == 1
    assert bench.kit.fake_process.Popen.call_count == 1
    bench.device = 0x20000431
    assert bench.run("partial", save=True) == 1
    assert {path: path.read_bytes() for path in bench.records.iterdir()} == before


def test_revocation_while_waiting(bench: Bench) -> None:
    def revoke(**kwargs: Any) -> int:
        bench.kit.save(decision="REVOKED")
        raise subprocess.TimeoutExpired("mock", 0.1)

    bench.process.poll.return_value = None
    bench.process.wait.side_effect = revoke
    assert bench.run("partial", save=True) == 1
    bench.process.kill.assert_called_once()
    assert not list(bench.records.iterdir())


def test_inflight_poll_refreshes_identity_without_recompiling_dsl(
    bench: Bench, rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = pi.parse_scenario
    parser = Mock(wraps=original)
    monkeypatch.setattr(pi, "parse_scenario", parser)
    # Use a distinct source to exercise a cold cache.
    scenario = bench.kit.source.scenario
    data = scenario.read_bytes() + b"\n# H2 poll test\n"
    scenario.write_bytes(data)
    bench.kit.save(scenario_sha256=sha256(data).hexdigest())

    def timeout(**kwargs: Any) -> int:
        if bench.process.wait.call_count <= 3:
            raise subprocess.TimeoutExpired("mock", 0.1)
        return bench.respond(**kwargs)

    bench.process.wait.side_effect = timeout
    assert bench.run("reference") == 0
    assert parser.call_count == 1
    assert rig.monitored.count(PROBE + "/descriptors") >= 7
    assert rig.timers[:4] == [10, 0, 1, 0]


def test_late_process_success_is_rejected(bench: Bench, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(link, "monotonic", Mock(side_effect=[0.0, 14.99, 15.01]))
    assert bench.run("reference", save=True) == 1
    assert not list(bench.records.iterdir())


def test_revocation_at_export_rolls_back(bench: Bench, monkeypatch: pytest.MonkeyPatch) -> None:
    original = os.link

    def revoke(src: Path, dst: Path) -> None:
        original(src, dst)
        if dst.name.endswith("readback.bin"):
            bench.kit.save(decision="REVOKED")

    monkeypatch.setattr(os, "link", revoke)
    assert bench.run("reference", save=True) == 1
    assert not list(bench.records.iterdir())


def test_service_lock(kit: Kit, rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    if sys.platform != "linux":
        pytest.skip("Linux only")
    import fcntl

    state = rig.root / "state"
    state.mkdir(mode=0o700)
    monkeypatch.setattr(h2, "STATE", state)
    fd = os.open(state, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        result = h2.capture(kit.source, image=None, build=None)
        assert result["problem"] == "session_busy"
        kit.fake_process.Popen.assert_not_called()
    finally:
        os.close(fd)
