"""H3 saved evidence only. Never invoke a probe or runner."""

import json
from hashlib import sha256
from pathlib import Path
from struct import pack

import pytest
from tools import check_f411_images as h2
from tools import check_f411_recovery as h3

FLASH = 65536
RAM = 131072
REFERENCE = pack("<II", 0x20020000, 0x08000009) + b"reference payload"
PARTIAL = pack("<II", 0x20020000, 0x08000009) + b"partial"
EVENTS = [
    "reference_verified",
    "dut_hung",
    "signals_stopped",
    "nrst_reset",
    "jlink_reconnected",
    "programming_access_verified",
    "configuration_restored",
    "full_self_test_passed",
    "memory_cleared",
    "partial_verified",
    "partial_check_passed",
    "idle_restored",
]


def _record(folder: Path, **changes: object) -> None:
    path = folder / "recovery.json"
    data = json.loads(path.read_text())
    data.update(changes)
    path.write_text(json.dumps(data))


def _fixture(
    folder: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    trial: bool = False,
    length: int = FLASH,
    reference: bytes = REFERENCE,
) -> tuple[Path, Path]:
    build = folder / "build"
    records = folder / "records"
    build.mkdir()
    records.mkdir()
    manifest = folder / "trusted"
    entries: list[str] = []
    for name, content in [("reference", reference), ("partial", PARTIAL)]:
        filename = ("pa1-brr136-" if trial else "") + name + ".bin"
        (build / filename).write_bytes(content)
        entries.append(f"{sha256(content).hexdigest()}  {filename}")
    manifest.write_text("\n".join(entries))
    monkeypatch.setattr(h2, "TRIAL" if trial else "BASELINE", manifest)
    cleared = b"\xff" * length
    after = PARTIAL.ljust(length, b"\xff")
    (records / "erased.flash.bin").write_bytes(cleared)
    (records / "cleared.sram.bin").write_bytes(bytes(RAM))
    (records / "next.flash.bin").write_bytes(after)
    (records / "recovery.json").write_text(
        json.dumps(
            {
                "schema": "crat.f411.recovery/1",
                "platform": "stm32f411ceu6",
                "profile": "blackpill_pa1",
                "profile_version": 1,
                "flash": {"start": 0x08000000, "size_bytes": length},
                "sram": {"start": 0x20000000, "size_bytes": RAM},
                "reference_sha256": sha256(reference).hexdigest(),
                "partial_sha256": sha256(PARTIAL).hexdigest(),
                "erased_flash_sha256": sha256(cleared).hexdigest(),
                "next_flash_sha256": sha256(after).hexdigest(),
                "cleared_sram_sha256": sha256(bytes(RAM)).hexdigest(),
                "manual_intervention": False,
                "power_cycle": False,
                "events": EVENTS,
            }
        )
    )
    return build, records


@pytest.fixture
def data(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    return _fixture(tmp_path, monkeypatch)


@pytest.mark.parametrize(("trial", "length"), [(False, FLASH), (True, 524288)])
def test_cli(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    trial: bool,
    length: int,
) -> None:
    build, records = _fixture(tmp_path, monkeypatch, trial=trial, length=length)
    args = [str(build), str(records), "--user-flash-bytes", str(length)]
    if trial:
        args.append("--pa1-brr136")
    assert h3.main(args) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["ok"] and result["recovery"] == "reported_only"
    assert not result["hardware_access"] and result["admission"] == "requires_engineer"
    assert result["checked_tail_bytes"] == length - len(PARTIAL)
    assert result["flash"]["size_bytes"] == length and result["sram"]["size_bytes"] == RAM
    assert not h3.verify(build, records, length, pa1_brr136=not trial)["ok"]


@pytest.mark.parametrize(
    ("name", "key", "position", "reason"),
    [
        ("erased.flash.bin", "erased_flash_sha256", 0, "flash_not_erased"),
        ("erased.flash.bin", "erased_flash_sha256", FLASH - 1, "flash_not_erased"),
        ("cleared.sram.bin", "cleared_sram_sha256", 0, "sram_not_clear"),
        ("cleared.sram.bin", "cleared_sram_sha256", RAM - 1, "sram_not_clear"),
        ("next.flash.bin", "next_flash_sha256", len(PARTIAL) - 1, "partial_mismatch"),
        ("next.flash.bin", "next_flash_sha256", len(PARTIAL), "residual_flash"),
        ("next.flash.bin", "next_flash_sha256", len(REFERENCE) - 1, "residual_flash"),
        ("next.flash.bin", "next_flash_sha256", FLASH - 1, "residual_flash"),
    ],
)
def test_residue_even_with_matching_digest(
    data: tuple[Path, Path], name: str, key: str, position: int, reason: str
) -> None:
    build, records = data
    path = records / name
    content = bytearray(path.read_bytes())
    content[position] ^= 1
    path.write_bytes(content)
    assert h3.verify(build, records, FLASH)["problem"] == "snapshot_digest_mismatch"
    _record(records, **{key: sha256(content).hexdigest()})
    result = h3.verify(build, records, FLASH)
    assert result["stage"] == name and result["problem"] == reason


@pytest.mark.parametrize("name", ["erased.flash.bin", "next.flash.bin", "cleared.sram.bin"])
def test_exact_snapshot_lengths(data: tuple[Path, Path], name: str) -> None:
    build, records = data
    path = records / name
    content = path.read_bytes()
    for payload in (b"", content[:-1], content + b"x"):
        path.write_bytes(payload)
        assert h3.verify(build, records, FLASH)["problem"] == "invalid_length"
    path.unlink()
    assert not h3.verify(build, records, FLASH)["ok"]


@pytest.mark.parametrize("event", EVENTS)
def test_missing_event(data: tuple[Path, Path], event: str) -> None:
    build, records = data
    _record(records, events=[s for s in EVENTS if s != event])
    assert h3.verify(build, records, FLASH)["problem"] == "invalid_recovery_sequence"


@pytest.mark.parametrize(
    "changes",
    [
        {"manual_intervention": True},
        {"power_cycle": True},
        {"power_cycle": 0},
        {"profile_version": True},
        {"profile_version": 2},
        {"profile": "blackpill_basic"},
        {"platform": "stm32f103c8t6"},
        {"schema": "unknown"},
        {"issued": True},
        {"events": EVENTS[::-1]},
        {"events": [*EVENTS, "FAULTED"]},
        {"events": [*EVENTS[:6], "configuration_failed", *EVENTS[7:]]},
        {"flash": {"start": 0x08000001, "size_bytes": FLASH}},
        {"flash": {"start": 0x08000000, "size_bytes": FLASH - 1}},
        {"sram": {"start": 0x20000000, "size_bytes": RAM - 1}},
        {"reference_sha256": sha256(PARTIAL).hexdigest()},
        {"partial_sha256": sha256(REFERENCE).hexdigest()},
    ],
)
def test_reject_report(data: tuple[Path, Path], changes: dict[str, object]) -> None:
    build, records = data
    _record(records, **changes)
    result = h3.verify(build, records, FLASH)
    assert not result["ok"] and result["stage"] == "recovery.json"


def test_bad_input_redacted(data: tuple[Path, Path], capsys: pytest.CaptureFixture[str]) -> None:
    build, records = data
    assert not h3.verify(build, build, FLASH)["ok"]
    for length in (0, FLASH - 1, 131072, 524289):
        assert not h3.verify(build, records, length)["ok"]
    path = records / "recovery.json"
    duplicate = b'{"power_cycle":true,' + path.read_bytes()[1:]
    for content in (duplicate, b'{"private":"not_for_output"}', bytes(8193), b"\xff"):
        path.write_bytes(content)
        assert h3.main([str(build), str(records), "--user-flash-bytes", str(FLASH)]) == 1
        output = capsys.readouterr().out
        assert "not_for_output" not in output and str(records) not in output
        assert not json.loads(output)["ok"]


@pytest.mark.parametrize("image", [PARTIAL[:-1], PARTIAL[:-1] + b"z", PARTIAL + b"\xff" * 10])
def test_no_real_tail(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, image: bytes) -> None:
    build, records = _fixture(tmp_path, monkeypatch, reference=image)
    assert h3.verify(build, records, FLASH)["problem"] == "no_distinct_tail"


def test_preserved_old_bytes_outside_partial(data: tuple[Path, Path]) -> None:
    build, records = data
    payload = (PARTIAL + REFERENCE[len(PARTIAL) :]).ljust(FLASH, b"\xff")
    (records / "next.flash.bin").write_bytes(payload)
    _record(records, next_flash_sha256=sha256(payload).hexdigest())
    assert h3.verify(build, records, FLASH)["problem"] == "residual_flash"


def test_build_corruption_rejected_by_h2(data: tuple[Path, Path]) -> None:
    build, records = data
    (build / "reference.bin").write_bytes(PARTIAL)
    result = h3.verify(build, records, FLASH)
    assert result["stage"] == "images" and result["problem"] == "unknown_reference"
