"""Validate a scenario locally, optionally against a concrete fixture profile."""

import argparse
import sys
from pathlib import Path

from crat_contracts.hardware import HardwareProfile

from .check_hardware import read_document
from .parser import load_scenario


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Проверка сценария CrAT DSL 1.0")
    parser.add_argument("scenario", type=Path)
    parser.add_argument("--profile", type=Path, help="Проверить совместимость с YAML-профилем")
    parser.add_argument("--emit", choices=("model", "requirements"), help="Вывести JSON в stdout")
    args = parser.parse_args(argv)
    try:
        parsed = load_scenario(args.scenario)
        if args.profile is not None:
            parsed.check_profile(read_document(args.profile, HardwareProfile))
        if args.emit:
            doc = parsed.model if args.emit == "model" else parsed.requirements
            print(doc.model_dump_json(by_alias=True, exclude_none=True, indent=2))
        else:
            print(
                f"{parsed.model.metadata.id}: тестов {len(parsed.model.tests)}, "
                f"операций до {parsed.operations}, метрик {len(parsed.metric_order)}."
            )
            if args.profile is not None:
                print("Статически совместим с профилем. Физический допуск не проверялся.")
    except (ValueError, OSError) as error:
        print(error, file=sys.stderr)
        return 1
    return 0
