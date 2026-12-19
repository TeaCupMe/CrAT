"""Verify the F411 H2 input pair and optionally previously saved, bounded readbacks."""

import argparse
import json
import sys
from hashlib import sha256
from pathlib import Path

from crat_runner.f411_images import (
    PAIR,
    parse_manifest,
    read_bounded,
    validate_pair,
    verify_readback,
)
from crat_runner.f411_images import CheckError as CheckError
from crat_runner.jlink_capture import PLATFORM

BASELINE = Path(__file__).resolve().parents[1] / "firmware/f411/SHA256SUMS"
TRIAL = BASELINE.parent / "pa1-brr136/SHA256SUMS"


def _manifest(pa1_brr136: bool) -> bytes:
    return read_bounded(TRIAL if pa1_brr136 else BASELINE, 4096)


def baseline(*, pa1_brr136: bool = False) -> dict[str, str]:
    return parse_manifest(_manifest(pa1_brr136), pa1_brr136=pa1_brr136)


def known_pair(directory: Path, *, pa1_brr136: bool = False) -> dict[str, bytes]:
    return validate_pair(directory, _manifest(pa1_brr136), pa1_brr136=pa1_brr136)


def verify_readbacks(pair: dict[str, bytes], records: Path) -> None:
    for key in PAIR:
        verify_readback(key, pair[key], records)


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
