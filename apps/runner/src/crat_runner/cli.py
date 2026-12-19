import hashlib
import json
import sys
from argparse import ArgumentParser
from importlib.metadata import version
from pathlib import Path
from uuid import UUID

from crat_contracts.hardware import HardwareProfile
from crat_scenario import load_scenario
from crat_scenario.check_hardware import read_document

from .bench import VirtualBench
from .diagnostic import CASES, diagnose
from .execution import execute
from .service import protect_result, register, serve
from .simulation import Firmware, Simulation
from .storage import MIB, StoragePolicy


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
    pi = commands.add_parser("diagnose-pi", help="Проверить Raspberry Pi без подключения к DUT")
    pi.add_argument("scenario", type=Path, nargs="?")
    pi.add_argument("--profile", type=Path)
    pi_input = pi.add_mutually_exclusive_group(required=True)
    pi_input.add_argument("--map", dest="mapping", type=Path)
    pi_input.add_argument(
        "--blackpill-usb",
        nargs=2,
        metavar=("JLINK", "CP2102"),
        help="Проверить установленный пример BlackPill на двух заданных USB-портах",
    )
    pi.add_argument("--timeout", type=int, default=10, help="Общий срок проверки в секундах, 1–60")
    pi.add_argument(
        "--verify-jlink", action="store_true", help="Сверить дескриптор USB через sysfs"
    )
    local_trial = commands.add_parser(
        "trial-pa1", help="Один разрешённый локальный запуск BlackPill через OpenOCD"
    )
    local_trial.add_argument("--request-id", type=UUID, required=True)
    h1 = commands.add_parser(
        "check-pa1-h1", help="Сверить локальное решение H1 без подключения к DUT"
    )
    h2 = commands.add_parser(
        "capture-pa1-h2", help="Локальное диагностическое чтение DUT через J-Link после H1"
    )
    for local in (h1, h2):
        local.add_argument("scenario", type=Path)
        local.add_argument("--profile", type=Path, required=True)
        local.add_argument("--map", dest="mapping", type=Path, required=True)
        local.add_argument("--kit-id", type=UUID, required=True)
    target = h2.add_mutually_exclusive_group(required=True)
    target.add_argument("--identity-only", action="store_true")
    target.add_argument("--image", choices=("reference", "partial"))
    h2.add_argument("--build", type=Path)
    h2.add_argument("--pa1-brr136", action="store_true")
    h2.add_argument("--readbacks", type=Path, help="Закрытый каталог проверенных копий")
    register_monitor = commands.add_parser(
        "register-monitor-pi", help="Отдельная регистрация пассивного монитора Raspberry Pi"
    )
    register_monitor.add_argument("--origin", required=True)
    monitor = commands.add_parser(
        "monitor-pi", help="Сообщать только присутствие приборов без запуска работ"
    )
    monitor.add_argument("--map", dest="mapping", type=Path, required=True)
    monitor.add_argument("--once", action="store_true")
    registration = commands.add_parser(
        "register-virtual", help="Регистрация виртуального стенда K2"
    )
    registration.add_argument("--origin", required=True)
    service = commands.add_parser("serve-virtual", help="Выполнять задания K2 на симуляторе")
    service.add_argument("--once", action="store_true")
    service.add_argument("--retention-hours", type=int, default=24)
    service.add_argument("--max-result-mib", type=int, default=16)
    service.add_argument("--disk-warning-percent", type=int, default=80)
    service.add_argument("--disk-critical-percent", type=int, default=95)
    hold = commands.add_parser(
        "protect-result", help="Защитить локальный результат от автоматической очистки"
    )
    hold.add_argument("--state", type=Path, required=True)
    hold.add_argument("--run-id", type=UUID, required=True)
    hold.add_argument("--release", action="store_true", help="Снять защиту локального результата")
    for command in (registration, service, register_monitor, monitor):
        command.add_argument("--state", required=True, type=Path)
        command.add_argument("--ca-file")
    args = parser.parse_args(argv)
    if args.command == "trial-pa1":
        from .instruments import DriverError
        from .pa1_trial import run_local

        try:
            print(json.dumps(run_local(args.request_id), indent=2))
            return 0
        except DriverError as exc:
            print(json.dumps({"status": "technical_error", "problem": exc.reason}))
        except (OSError, ValueError, RuntimeError):
            print(json.dumps({"status": "refused", "problem": "check_grant_and_bench"}))
        return 1
    if args.command == "capture-pa1-h2":
        from .pa1_h1 import Readiness
        from .pa1_h2 import capture

        if args.identity_only and (args.build or args.readbacks or args.pa1_brr136):
            h2.error("--identity-only допускает только сверку регистров без сохранения")
        if args.image and not args.build:
            h2.error("Для --image укажите --build")
        entry = capture(
            Readiness(args.scenario, args.profile, args.mapping, args.kit_id),
            image=args.image,
            build=args.build,
            pa1_brr136=args.pa1_brr136,
            records=args.readbacks,
        )
        print(json.dumps(entry, indent=2))
        return 0 if entry["ok"] else 1
    if args.command == "check-pa1-h1":
        from .pa1_h1 import Readiness

        status = Readiness(args.scenario, args.profile, args.mapping, args.kit_id).check()
        print(json.dumps(status, indent=2))
        return 0 if status["h2_read_ready"] else 1
    if args.command == "diagnose-pi":
        from .pi_diagnostics import diagnose as diagnose_pi

        ports = None
        if args.blackpill_usb:
            if args.scenario or args.profile:
                pi.error("--blackpill-usb использует установленный сценарий и профиль")
            release = Path(sys.prefix).resolve().parent
            args.scenario = release / "uart_gpio_control_f411.yaml"
            args.profile = release / "blackpill_basic.yaml"
            args.mapping = release / "pi3-map.json"
            ports = (args.blackpill_usb[0], args.blackpill_usb[1])
        elif not args.scenario or not args.profile:
            pi.error("Для --map укажите сценарий и --profile")
        result = diagnose_pi(
            args.scenario,
            args.profile,
            args.mapping,
            verify_jlink=args.verify_jlink,
            timeout=args.timeout,
            ports=ports,
        )
        print(json.dumps(result, indent=2, ensure_ascii=False))
        return 0 if result["ok"] else 1
    if args.command == "register-monitor-pi":
        from .monitor import register_monitor as enroll

        return enroll(args.state, args.origin, args.ca_file)
    if args.command == "monitor-pi":
        from .monitor import monitor_pi

        return monitor_pi(args.state, args.mapping, args.ca_file, once=args.once)
    if args.command == "register-virtual":
        return register(args.state, args.origin, args.ca_file)
    if args.command == "serve-virtual":
        try:
            policy = StoragePolicy(
                args.retention_hours,
                args.max_result_mib * MIB,
                args.disk_warning_percent,
                args.disk_critical_percent,
            )
        except ValueError:
            print("Проверьте срок хранения и лимиты диска", file=sys.stderr)
            return 2
        return serve(args.state, args.ca_file, args.once, storage=policy)
    if args.command == "protect-result":
        return protect_result(args.state, args.run_id, release=args.release)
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
