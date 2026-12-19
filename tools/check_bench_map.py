"""Сопоставить файлы профиля, сценария, карты стенда и сохранённой инвентаризации."""

import argparse
import json
from pathlib import Path

from crat_contracts.hardware import HardwareProfile
from crat_runner.bench_map import BenchMap, Inventory, inspect
from crat_scenario import ScenarioError, parse_scenario
from crat_scenario.check_hardware import parse_document
from crat_scenario.hardware import HardwareError
from crat_scenario.source import MAX_BYTES


def _read(path: Path) -> str:
    if path.drive.startswith("\\\\") or path.is_symlink() or not path.is_file():
        raise ValueError("Expected local regular file")
    with path.open("rb") as source:
        data = source.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise ValueError("File exceeds input limit")
    return data.decode("utf-8-sig")


def _unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate key")
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("profile", type=Path)
    parser.add_argument("scenario", type=Path)
    parser.add_argument("--map", dest="mapping", type=Path, required=True)
    parser.add_argument("--inventory", type=Path, required=True)
    args = parser.parse_args(argv)
    report: dict[str, object] = {
        "schema": "crat.bench.diagnostics/1",
        "admission": "requires_engineer",
        "dut_verified": False,
        "snapshot_matches": False,
        "engineering_checks": {
            "H1": ["pcb_revision", "power_and_protection", "wiring_and_reset"],
            "H2": ["host_architecture", "driver_versions", "reference_images"],
            "H5": ["live_device_identity", "timing_and_loss", "safe_recovery"],
        },
    }
    stage = "profile"
    try:
        profile = parse_document(_read(args.profile), HardwareProfile)
        stage = "scenario"
        lab = parse_scenario(_read(args.scenario))
        stage = "map"
        selectors = BenchMap.model_validate(
            json.loads(_read(args.mapping), object_pairs_hook=_unique)
        )
        stage = "inventory"
        snapshot = Inventory.model_validate(
            json.loads(_read(args.inventory), object_pairs_hook=_unique)
        )
        stage = "bindings"
        report.update(inspect(profile, lab, selectors, snapshot))
    except (ScenarioError, HardwareError) as exc:
        report["problems"] = [exc.code]
    except (OSError, ValueError, RecursionError):
        # Neither a validation error nor a supplied path may expose private input.
        report["problems"] = [f"invalid_{stage}"]
    print(json.dumps(report, indent=2, ensure_ascii=False))
    return int(not report["snapshot_matches"])


if __name__ == "__main__":
    raise SystemExit(main())
