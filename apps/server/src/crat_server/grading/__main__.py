"""Local rubric preview. Never publishes a grade."""

import sys
from argparse import ArgumentParser
from pathlib import Path

from crat_contracts.attempts import CheckVersion, GradeScale

from ..analysis import Analysis
from . import ENGINE_VERSION, evaluate


def main(argv: list[str] | None = None) -> int:
    parser = ArgumentParser(prog="crat-grade", description="Применить рубрику к одному анализу E3")
    parser.add_argument("rubric", type=Path)
    parser.add_argument("analysis", type=Path)
    parser.add_argument("--maximum", default="100", help="Максимум шкалы LMS на момент сдачи")
    parser.add_argument("--check", type=Path, help="Снимок CheckVersion в JSON")
    parser.add_argument("--engine-version", default=ENGINE_VERSION)
    args = parser.parse_args(argv)
    try:
        analysis = Analysis.model_validate_json(args.analysis.read_bytes())
        check = CheckVersion.model_validate_json(args.check.read_bytes()) if args.check else None
        result = evaluate(
            analysis,
            args.rubric.read_bytes().decode("utf-8"),
            scale=GradeScale(maximum=args.maximum),
            check=check,
            engine_version=args.engine_version,
        )
    except (OSError, ValueError) as exc:
        print(exc, file=sys.stderr)
        return 2
    print(result.model_dump_json(indent=2))
    return 0 if result.grade is not None else 1


if __name__ == "__main__":
    sys.exit(main())
