"""Verify the F411 H2 input pair and optionally previously saved, bounded readbacks."""

import argparse
import json
import re
import sys
from hashlib import sha256
from pathlib import Path

from crat_runner.jlink_capture import PLATFORM, check_identity
from crat_runner.pi_inventory import pinned
from crat_scenario.image import MAX_FIRMWARE_BYTES, image_error

BASELINE = Path(__file__).resolve().parents[1] / "firmware/f411/SHA256SUMS"
TRIAL = BASELINE.parent / "pa1-brr136/SHA256SUMS"
TRIAL_PREFIX = "pa1-brr136-"
PAIR = ("reference", "partial")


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


def baseline(*, pa1_brr136: bool = False) -> dict[str, str]:
    # Use the reviewed digest file from the checkout, never one next to an input.
    checksums: dict[str, str] = {}
    manifest = TRIAL if pa1_brr136 else BASELINE
    prefix = re.escape(TRIAL_PREFIX) if pa1_brr136 else ""
    pattern = re.compile(r"([0-9a-f]{64})  " + prefix + r"([a-z]+)\.bin")
    for row in _read(manifest, 4096).decode("ascii").splitlines():
        match = pattern.fullmatch(row)
        if not match or match[2] in checksums:
            raise CheckError("invalid_baseline")
        checksums[match[2]] = match[1]
    if any(key not in checksums for key in PAIR) or len(set(checksums.values())) != len(checksums):
        raise CheckError("invalid_baseline")
    return checksums


def known_pair(directory: Path, *, pa1_brr136: bool = False) -> dict[str, bytes]:
    checksums = baseline(pa1_brr136=pa1_brr136)
    prefix = TRIAL_PREFIX if pa1_brr136 else ""
    pair: dict[str, bytes] = {}
    for key in PAIR:
        data = _read(directory / (prefix + key + ".bin"), MAX_FIRMWARE_BYTES)
        if data[8:].startswith(b"CrAT SIMULATION ONLY"):
            raise CheckError("virtual_image")
        if image_error(data, PLATFORM):
            raise CheckError("invalid_vectors")
        if sha256(data).hexdigest() != checksums[key]:
            raise CheckError("unknown_" + key)
        pair[key] = data
    return pair


def verify_readbacks(pair: dict[str, bytes], records: Path) -> None:
    """Compare two saved snapshots. Files cannot establish provenance, H1 or H3."""
    for key in PAIR:
        idcode = _read(records / f"{key}.idcode.bin", 4)
        size_kib = _read(records / f"{key}.flash-kib.bin", 2)
        try:
            check_identity(idcode, size_kib)
        except ValueError as error:
            raise CheckError("unexpected_target") from error
        if _read(records / f"{key}.readback.bin", MAX_FIRMWARE_BYTES) != pair[key]:
            raise CheckError("readback_mismatch_" + key)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Сверить образы H2 и сохранённые копии Flash STM32F411CEU6"
    )
    parser.add_argument("directory", type=Path, help="Каталог сборки CMake")
    parser.add_argument(
        "--pa1-brr136",
        action="store_true",
        help="Ожидать отдельную пару pa1-brr136-*.bin для проверенного комплекта CP2102",
    )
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
        if args.pa1_brr136:
            report["image_set"] = "pa1-brr136"
        pair = known_pair(args.directory, pa1_brr136=args.pa1_brr136)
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
