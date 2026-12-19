"""Offline fixture coverage only. No device session is opened."""

import json
from hashlib import sha256
from pathlib import Path
from struct import pack

import pytest
from tools import check_f411_images as images

from crat_runner.demo import samples


@pytest.fixture
def pair(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    build = tmp_path / "build"
    copies = tmp_path / "copies"
    build.mkdir()
    copies.mkdir()
    checksums = tmp_path / "pinned"
    lines: list[str] = []
    for name in images.PAIR:
        data = pack("<II", 0x20020000, 0x08000009) + name.encode()
        (build / (name + ".bin")).write_bytes(data)
        (copies / f"{name}.idcode.bin").write_bytes(pack("<I", 0x10000431))
        (copies / f"{name}.flash-kib.bin").write_bytes(pack("<H", 512))
        (copies / f"{name}.readback.bin").write_bytes(data)
        lines.append(sha256(data).hexdigest() + "  " + name + ".bin")
    checksums.write_text("\n".join(lines), encoding="ascii")
    monkeypatch.setattr(images, "BASELINE", checksums)
    return build, copies


def test_baseline() -> None:
    assert set(images.baseline()) == {"reference", "partial", "empty", "fake", "selftest"}


def test_offline_only(pair: tuple[Path, Path], capsys: pytest.CaptureFixture[str]) -> None:
    build, copies = pair
    assert images.main([str(build)]) == 0
    assert json.loads(capsys.readouterr().out)["readbacks"] == "not_supplied"
    assert images.main([str(build), "--readbacks", str(copies)]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["readbacks"] == "matched" and not result["hardware_access"]
    assert result["admission"] == "requires_engineer"
    assert images.main([str(build), "--readbacks", str(build)]) == 1


@pytest.mark.parametrize(
    ("path", "payload"),
    [
        ("partial.idcode.bin", pack("<I", 0x410)),
        ("reference.idcode.bin", b"\x31\x04"),
        ("reference.flash-kib.bin", pack("<H", 256)),
        ("partial.readback.bin", b"x"),
        ("reference.readback.bin", b"x" * 65537),
    ],
)
def test_corrupt_copy(pair: tuple[Path, Path], path: str, payload: bytes) -> None:
    build, copies = pair
    (copies / path).write_bytes(payload)
    assert images.main([str(build), "--readbacks", str(copies)]) == 1


def test_mixed_and_virtual_images_fail(pair: tuple[Path, Path]) -> None:
    build, _ = pair
    (build / "reference.bin").write_bytes((build / "partial.bin").read_bytes())
    (build / "SHA256SUMS").write_text("untrusted", encoding="ascii")
    with pytest.raises(images.CheckError, match="unknown_reference"):
        images.known_pair(build)
    for sample in samples(images.PLATFORM).values():
        (build / "reference.bin").write_bytes(sample)
        with pytest.raises(images.CheckError, match="virtual_image"):
            images.known_pair(build)
