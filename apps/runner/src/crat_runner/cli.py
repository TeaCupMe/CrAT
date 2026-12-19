import hashlib
import json
import sys
from argparse import ArgumentParser
from importlib.metadata import version
from pathlib import Path

from crat_contracts.hardware import HardwareProfile
from crat_scenario import load_scenario
from crat_scenario.check_hardware import read_document

from .bench import VirtualBench
from .diagnostic import CASES, diagnose
from .execution import execute
from .service import register, serve
from .simulation import Firmware, Simulation


def main(argv: list[str] | None = None) -> int:
    parser = ArgumentParser(prog="crat-runner", description="Агент стенда CrAT")
    parser.add_argument("--version", action="version", version=version("crat-runner"))
    commands = parser.add_subparsers(dest="command")
    virtual = commands.add_parser(
        "virtual", help="Один диагностический обмен на виртуальном стенде"
    )
    virtual.add_argument("--profile", type=Path, required=True)
    virtual.add_argument("--case", choices=CASES, default="normal")
    run = commands.add_parser("run-virtual", help="Выполнить YAML-сценарий на виртуальном стенде")
    run.add_argument("scenario", type=Path)
    run.add_argument("--profile", type=Path, required=True)
    run.add_argument(
        "--virtual-timing", action="store_true", help="Имитировать синхронный захват и генератор"
    )
    run.add_argument("--firmware", choices=list(Firmware), default=Firmware.REFERENCE)
    run.add_argument(
        "--silent-command",
        type=int,
        action="append",
        default=[],
        help="Подавить ответ на команду с указанным номером (с 1)",
    )
    registration = commands.add_parser(
        "register-virtual", help="Регистрация виртуального стенда K2"
    )
    registration.add_argument("--origin", required=True)
    service = commands.add_parser("serve-virtual", help="Выполнять задания K2 на симуляторе")
    service.add_argument("--once", action="store_true")
    for command in (registration, service):
        command.add_argument("--state", required=True, type=Path)
        command.add_argument("--ca-file")
    args = parser.parse_args(argv)
    if args.command == "register-virtual":
        return register(args.state, args.origin, args.ca_file)
    if args.command == "serve-virtual":
        return serve(args.state, args.ca_file, args.once)
    if args.command is None:
        parser.print_help()
        return 0
    try:
        profile = read_document(args.profile, HardwareProfile)
        if args.command == "run-virtual":
            parsed = load_scenario(args.scenario)
            if not args.virtual_timing:
                parsed.check_profile(profile)
            model = Simulation(
                firmware=Firmware(args.firmware), silent_commands=frozenset(args.silent_command)
            )
            bench = VirtualBench(
                profile, parsed.requirements, model, virtual_timing=args.virtual_timing
            )
            image = f"CrAT virtual fixture {model.firmware}".encode()
            execution = execute(parsed, bench, image, sha256=hashlib.sha256(image).hexdigest())
            report = execution.to_dict()
            report.update(
                virtual=True,
                platform=profile.target.platform,
                profile=profile.id,
                profile_version=profile.version,
                firmware=model.firmware,
                silent_commands=sorted(model.silent_commands),
            )
        else:
            report = diagnose(profile, args.case)
    except (ValueError, OSError) as error:
        print(error, file=sys.stderr)
        return 2
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["status"] in ("ok", "completed") else 1
