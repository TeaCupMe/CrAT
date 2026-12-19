"""Verify the F411 H2 input pair and optionally previously saved, bounded readbacks."""

import argparse
import json
import re
import sys
from hashlib import sha256
from pathlib import Path
from typing import Literal

from crat_runner.pi_inventory import pinned
from crat_scenario.hardware import get_platform
from crat_scenario.image import MAX_FIRMWARE_BYTES, image_error

BASELINE = Path(__file__).resolve().parents[1] / "firmware/f411/SHA256SUMS"
PAIR = ("reference", "partial")
PLATFORM = get_platform("stm32f411ceu6")


class CheckError(ValueError):
    pass


def _read(path: Path, limit: int) -> bytes:
    if path.is_symlink():
        raise CheckError("not_regular")
    with pinned(path) as selected:
        if not selected.is_file() or not 0 < selected.stat().st_size <= limit:
            raise CheckError("invalid_size")
        with selected.open("rb") as stream:
            data = stream.read(limit + 1)
    if not 0 < len(data) <= limit:
        raise CheckError("invalid_size")
    return data


def baseline() -> dict[str, str]:
    # Use the reviewed digest file from the checkout, never one next to an input.
    checksums: dict[str, str] = {}
    for row in _read(BASELINE, 4096).decode("ascii").splitlines():
        match = re.fullmatch(r"([0-9a-f]{64})  ([a-z]+)\.bin", row)
        if not match or match[2] in checksums:
            raise CheckError("invalid_baseline")
        checksums[match[2]] = match[1]
    if any(key not in checksums for key in PAIR) or len(set(checksums.values())) != len(checksums):
        raise CheckError("invalid_baseline")
    return checksums


def known_pair(directory: Path) -> dict[str, bytes]:
    checksums = baseline()
    pair: dict[str, bytes] = {}
    for key in PAIR:
        data = _read(directory / (key + ".bin"), MAX_FIRMWARE_BYTES)
        if data[8:].startswith(b"CrAT SIMULATION ONLY"):
            raise CheckError("virtual_image")
        if image_error(data, PLATFORM):
            raise CheckError("invalid_vectors")
        if sha256(data).hexdigest() != checksums[key]:
            raise CheckError("unknown_" + key)
        pair[key] = data
    return pair


def _register(path: Path, size: Literal[2, 4]) -> int:
    raw = _read(path, size)
    if len(raw) != size:
        raise CheckError("short_register")
    return int.from_bytes(raw, "little")


def verify_readbacks(pair: dict[str, bytes], records: Path) -> None:
    """Compare two saved snapshots. Files cannot establish provenance, H1 or H3."""
    for key in PAIR:
        # ST RM0383 and the CMSIS STM32F411xE device header.
        # Device ID is shared with xC. Confirm the Flash-size register separately.
        idcode = _register(records / f"{key}.idcode.bin", 4)
        size_kib = _register(records / f"{key}.flash-kib.bin", 2)
        if idcode & 0xFFF != 0x431 or size_kib * 1024 != PLATFORM.flash.size_bytes:
            raise CheckError("unexpected_target")
        if _read(records / f"{key}.readback.bin", MAX_FIRMWARE_BYTES) != pair[key]:
            raise CheckError("readback_mismatch_" + key)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Сверить образы H2 и сохранённые копии Flash STM32F411CEU6"
    )
    parser.add_argument("directory", type=Path, help="Каталог сборки CMake")
    parser.add_argument("--readbacks", type=Path, help="Отдельный каталог ранее записанных файлов")
    args = parser.parse_args(argv)
    report: dict[str, object] = {
        "schema": "crat.f411.images/1",
        "platform": PLATFORM.id,
        "admission": "requires_engineer",
        "hardware_access": False,
        "readbacks": "not_supplied",
        "ok": False,
    }
    try:
        pair = known_pair(args.directory)
        report["images"] = {
            key: {"size_bytes": len(data), "sha256": sha256(data).hexdigest()}
            for key, data in pair.items()
        }
        if args.readbacks is not None:
            report["readbacks"] = "unverified"
            if args.directory.resolve() == args.readbacks.resolve():
                raise CheckError("separate_readbacks_required")
            verify_readbacks(pair, args.readbacks)
            report["readbacks"] = "matched"
        report["ok"] = True
    except CheckError as error:
        report["problem"] = str(error)
    except (ValueError, OSError, RuntimeError):
        report["problem"] = "files_unavailable"
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
