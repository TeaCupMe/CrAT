"""Replay one saved runner journal without a database or hardware."""

import json
import sys
from argparse import ArgumentParser
from pathlib import Path

from crat_scenario import load_scenario

from . import analyze


def main(argv: list[str] | None = None) -> int:
    parser = ArgumentParser(prog="crat-analyze", description="Анализ измерений первой лабораторной")
    parser.add_argument("scenario", type=Path)
    parser.add_argument("report", type=Path, help="Отчёт JSON команды crat-runner run-virtual")
    args = parser.parse_args(argv)
    try:
        result = analyze(load_scenario(args.scenario), json.loads(args.report.read_bytes()))
    except (OSError, ValueError) as error:
        print(error, file=sys.stderr)
        return 2
    print(result.model_dump_json(indent=2))
    return 0 if result.status == "ok" else 1


if __name__ == "__main__":
    sys.exit(main())
