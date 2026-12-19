"""Compare saved F411 H3 evidence offline. No device session or authorization."""

import argparse
import json
from hashlib import sha256
from pathlib import Path
from typing import Literal

from pydantic import Field
from tools.check_f411_images import CheckError, known_pair

from crat_contracts.common import Contract, PositiveCount, Sha256
from crat_contracts.hardware import MemoryRegion
from crat_runner.jlink_capture import PLATFORM
from crat_runner.pi_inventory import pinned
from crat_scenario.image import MAX_FIRMWARE_BYTES

# A recorded success path for this particular trial, never instructions for a runner.
EVENTS = (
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
)


class Recovery(Contract):
    format_id: Literal["crat.f411.recovery/1"] = Field(alias="schema")
    platform: str
    profile: Literal["blackpill_pa1"]
    profile_version: PositiveCount
    flash: MemoryRegion
    sram: MemoryRegion
    reference_sha256: Sha256
    partial_sha256: Sha256
    erased_flash_sha256: Sha256
    next_flash_sha256: Sha256
    cleared_sram_sha256: Sha256
    manual_intervention: bool
    power_cycle: bool
    events: list[str]


def _unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise CheckError("duplicate_report_key")
    return result


def _evidence(path: Path, size: int, *, exact: bool = True) -> bytes:
    """Bound even a concurrently growing file and never follow a snapshot symlink."""
    if path.is_symlink():
        raise CheckError("not_regular")
    with pinned(path) as selected:
        if not selected.is_file():
            raise CheckError("not_regular")
        length = selected.stat().st_size
        if not 0 < length <= size or (exact and length != size):
            raise CheckError("invalid_length")
        with selected.open("rb") as stream:
            data = stream.read(length + 1)
    if len(data) != length:
        raise CheckError("invalid_length")
    return data


def _report(path: Path) -> Recovery:
    raw = _evidence(path, 8192, exact=False)
    try:
        document = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique)
        return Recovery.model_validate(document, strict=True)
    except CheckError:
        raise
    except (ValueError, RecursionError) as error:
        raise CheckError("invalid_report") from error


def _snapshot(path: Path, size: int, digest: str) -> bytes:
    data = _evidence(path, size)
    if sha256(data).hexdigest() != digest:
        raise CheckError("snapshot_digest_mismatch")
    return data


def verify(
    build: Path, records: Path, flash_bytes: int, *, pa1_brr136: bool = False
) -> dict[str, object]:
    stage = "scope"
    result: dict[str, object] = {
        "schema": "crat.f411.recovery-check/1",
        "platform": PLATFORM.id,
        "image_set": "pa1-brr136" if pa1_brr136 else "baseline",
        "hardware_access": False,
        "admission": "requires_engineer",
        "recovery": "unverified",
        "ok": False,
    }
    try:
        if not MAX_FIRMWARE_BYTES <= flash_bytes <= PLATFORM.flash.size_bytes:
            raise CheckError("invalid_flash_range")
        for directory in (build, records):
            if directory.drive.startswith("\\\\") or any(
                entry.is_symlink() or entry.is_junction()
                for entry in reversed((directory, *directory.parents))
            ):
                raise CheckError("local_directories_required")
        if build.samefile(records):
            raise CheckError("separate_records_required")
        stage = "images"
        pair = known_pair(build, pa1_brr136=pa1_brr136)
        large, small = pair["reference"], pair["partial"]
        if not len(small) < len(large) <= flash_bytes or all(
            byte == 0xFF for byte in large[len(small) :]
        ):
            raise CheckError("no_distinct_tail")

        stage = "recovery.json"
        report = _report(records / stage)
        if report.platform != PLATFORM.id or report.profile_version != 1:
            raise CheckError("target_mismatch")
        if (
            report.flash.start != PLATFORM.flash.start
            or report.flash.size_bytes != flash_bytes
            or report.sram != PLATFORM.sram
        ):
            raise CheckError("memory_range_mismatch")
        if (
            report.reference_sha256 != sha256(large).hexdigest()
            or report.partial_sha256 != sha256(small).hexdigest()
        ):
            raise CheckError("image_digest_mismatch")
        if report.manual_intervention or report.power_cycle:
            raise CheckError("nonautomatic_recovery")
        if tuple(report.events) != EVENTS:
            raise CheckError("invalid_recovery_sequence")

        stage = "erased.flash.bin"
        erased = _snapshot(records / stage, flash_bytes, report.erased_flash_sha256)
        if erased.count(0xFF) != flash_bytes:
            raise CheckError("flash_not_erased")
        stage = "cleared.sram.bin"
        ram = _snapshot(records / stage, PLATFORM.sram.size_bytes, report.cleared_sram_sha256)
        if ram.count(0) != len(ram):
            raise CheckError("sram_not_clear")
        stage = "next.flash.bin"
        after = _snapshot(records / stage, flash_bytes, report.next_flash_sha256)
        if not after.startswith(small):
            raise CheckError("partial_mismatch")
        if after.count(0xFF, len(small)) != flash_bytes - len(small):
            raise CheckError("residual_flash")
        result.update(
            ok=True,
            recovery="reported_only",
            flash=report.flash.model_dump(),
            sram=report.sram.model_dump(),
            reference_bytes=len(large),
            partial_bytes=len(small),
            checked_tail_bytes=flash_bytes - len(small),
        )
    except CheckError as error:
        result.update(stage=stage, problem=str(error))
    except (OSError, RuntimeError, ValueError):
        result.update(stage=stage, problem="files_unavailable")
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Сверить сохранённые данные H3 без доступа к стенду"
    )
    parser.add_argument("build", type=Path, help="Каталог проверенной пары H2")
    parser.add_argument("records", type=Path, help="Отдельный каталог материалов H3")
    parser.add_argument(
        "--user-flash-bytes",
        type=int,
        required=True,
        help="Подтверждённая инженером длина проверяемой области Flash от 0x08000000",
    )
    parser.add_argument("--pa1-brr136", action="store_true", help="Использовать пару PA1 BRR 136")
    args = parser.parse_args(argv)
    result = verify(args.build, args.records, args.user_flash_bytes, pa1_brr136=args.pa1_brr136)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return int(not result["ok"])


if __name__ == "__main__":
    raise SystemExit(main())
