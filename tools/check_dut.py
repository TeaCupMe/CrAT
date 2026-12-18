"""Сверить профиль, сценарий и образ лабораторной №1 без записи на DUT."""

import argparse
import hashlib
import json
from dataclasses import asdict
from pathlib import Path

from tools.bench_inventory import inventory

from crat_contracts.hardware import HardwareProfile
from crat_scenario import load_scenario
from crat_scenario.check_hardware import read_document
from crat_scenario.hardware import get_platform
from crat_scenario.image import MAX_FIRMWARE_BYTES, image_error


def preflight(profile_path: Path, scenario_path: Path, firmware: Path | None) -> dict[str, object]:
    profile = read_document(profile_path, HardwareProfile)
    scenario = load_scenario(scenario_path)
    bindings = scenario.check_profile(profile)
    platform = get_platform(profile.target.platform)
    result: dict[str, object] = {
        "profile": profile.id,
        "profile_version": profile.version,
        "declared_platform": platform.id,
        "bindings": [asdict(binding) for binding in bindings],
        "firmware": None,
    }
    if firmware is not None:
        if firmware.suffix.lower() != ".bin" or not firmware.is_file():
            raise ValueError("Ожидается обычный файл .bin")
        with firmware.open("rb") as source:
            image = source.read(MAX_FIRMWARE_BYTES + 1)
        error = image_error(image, platform)
        if error:
            raise ValueError(error)
        result["firmware"] = {
            "size_bytes": len(image),
            "sha256": hashlib.sha256(image).hexdigest(),
        }
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("profile", type=Path)
    parser.add_argument("scenario", type=Path)
    parser.add_argument("--firmware", type=Path, help="Локальный файл .bin для проверки векторов")
    parser.add_argument(
        "--expect-usb",
        nargs=2,
        metavar=("JLINK_PORT", "CP2102_PORT"),
        help="На Raspberry Pi дополнительно сверить порты и права пользователя без открытия USB",
    )
    args = parser.parse_args(argv)
    report: dict[str, object] = {
        "schema": "crat.dut.preflight/1",
        "admission": "requires_engineer",
        "dut_verified": False,
    }
    try:
        report.update(preflight(args.profile, args.scenario, args.firmware))
        if args.expect_usb:
            host = inventory(Path("/"), usb_access=True, expect_usb=tuple(args.expect_usb))
            report["host_inventory"] = host
            if host["problems"]:
                raise ValueError("Проверьте host_inventory.problems")
    except (ValueError, OSError) as exc:
        report["error"] = str(exc)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return int("error" in report)


if __name__ == "__main__":
    raise SystemExit(main())
