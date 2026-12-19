"""Install the virtual runner on Ubuntu. No hardware discovery or registration here."""

import argparse
import fcntl
import grp
import hashlib
import json
import os
import platform
import pwd
import shutil
import stat
import struct
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

REPO = Path(__file__).resolve().parents[2]
APP = Path("/opt/crat-runner")
STATE = Path("/var/lib/crat-runner")
USER = "crat-runner"
UNIT = Path("/etc/systemd/system/crat-runner.service")
UV = Path("/opt/crat-runner-tools/bin/uv")
UV_VERSION = "0.12.23"
H2_MANIFESTS = {"SHA256SUMS": "f411.sha256", "pa1-brr136/SHA256SUMS": "f411-pa1-brr136.sha256"}
PROFILES = ("bluepill_basic.yaml", "blackpill_basic.yaml")
PI_EXAMPLES = ("scenarios/uart_gpio_control_f411.yaml", "bench/pi3-map.json")
SYSTEM_PATH = "/usr/sbin:/usr/bin:/sbin:/bin"


def run(*args: str | Path, **env: str) -> str:
    result = subprocess.run(
        args,
        env={"PATH": SYSTEM_PATH, "LANG": "C.UTF-8", **env},
        cwd=REPO if args[0] == UV else "/",
        check=True,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        text=True,
    )
    return result.stdout.strip()


def platform_check() -> str:
    release = platform.freedesktop_os_release()
    if release.get("ID") != "ubuntu" or release.get("VERSION_ID") != "24.04":
        raise ValueError("Требуется Ubuntu 24.04")
    arch = run("dpkg", "--print-architecture")
    if (
        arch not in ("arm64", "amd64")
        or struct.calcsize("P") != 8
        or run("getconf", "LONG_BIT") != "64"
    ):
        raise ValueError("Нужна 64-разрядная система arm64 или amd64")
    if sys.version_info[:2] != (3, 12):
        raise ValueError("Запустите установщик системным Python 3.12")
    return arch


def check() -> None:
    arch = platform_check()
    for command in ("systemctl", "systemd-analyze", "useradd", "runuser"):
        if not shutil.which(command, path=SYSTEM_PATH):
            raise ValueError(f"Не найдена команда {command}")
    if not Path("/run/systemd/system").is_dir():
        raise ValueError("Системный менеджер systemd не запущен")
    if not Path("/etc/ssl/certs/ca-certificates.crt").is_file():
        raise ValueError("Установите пакет ca-certificates")
    if not UV.is_file() or UV.stat().st_uid != 0 or UV.stat().st_mode & 0o022:
        raise ValueError(f"Нужен установленный администратором {UV}")
    if run(UV, "--version").split()[:2] != ["uv", UV_VERSION]:
        raise ValueError(f"Требуется uv {UV_VERSION}")
    print(f"Ubuntu 24.04 {arch}, uv {UV_VERSION}, Python {python_version()}")


def python_version() -> str:
    return (REPO / ".python-version").read_text().strip()


def account(*, create: bool) -> tuple[int, int]:
    try:
        user = pwd.getpwnam(USER)
    except KeyError:
        if not create:
            raise ValueError("Учётная запись службы не найдена") from None
        run(
            "useradd",
            "--system",
            "--user-group",
            "--no-create-home",
            "--home-dir",
            STATE,
            "--shell",
            "/usr/sbin/nologin",
            USER,
        )
        user = pwd.getpwnam(USER)
    group = grp.getgrgid(user.pw_gid)
    if (
        not user.pw_uid
        or not group.gr_gid
        or group.gr_name != USER
        or user.pw_shell != "/usr/sbin/nologin"
        or user.pw_dir != str(STATE)
        or set(os.getgrouplist(USER, user.pw_gid)) != {user.pw_gid}
    ):
        raise ValueError("Нужна отдельная учётная запись без входа и дополнительных групп")
    return user.pw_uid, user.pw_gid


def state(*, create: bool) -> None:
    uid, gid = account(create=create)
    if create and not STATE.exists() and not STATE.is_symlink():
        STATE.mkdir(mode=0o700)
        os.chown(STATE, uid, gid)
    info = STATE.lstat()
    if (
        not stat.S_ISDIR(info.st_mode)
        or stat.S_IMODE(info.st_mode) != 0o700
        or (info.st_uid, info.st_gid) != (uid, gid)
    ):
        raise ValueError("Нужен закрытый каталог состояния с правами 0700 и владельцем службы")
    identity = STATE / "identity.json"
    try:
        info = identity.lstat()
    except FileNotFoundError:
        print("Регистрация отсутствует")
        return
    if not stat.S_ISREG(info.st_mode) or info.st_uid != uid or stat.S_IMODE(info.st_mode) != 0o600:
        raise ValueError("Нужен обычный файл регистрации с правами 0600 и владельцем службы")
    print("Файл регистрации найден")


def revision() -> str:
    files = [
        REPO / name
        for name in (
            ".python-version",
            "pyproject.toml",
            "uv.lock",
            "apps/server/pyproject.toml",
            "deploy/runner/install.py",
            "deploy/runner/crat-runner.service",
        )
    ]
    files.extend(REPO / "firmware/f411" / name for name in H2_MANIFESTS)
    files.extend(REPO / "examples/profiles" / name for name in PROFILES)
    files.extend(REPO / "examples" / name for name in PI_EXAMPLES)
    for package in ("apps/runner", "packages/contracts", "packages/scenario"):
        files.append(REPO / package / "pyproject.toml")
        files.extend(
            p
            for p in (REPO / package / "src").rglob("*")
            if p.is_file() and "__pycache__" not in p.parts
        )
    digest = hashlib.sha256()
    for path in sorted(files):
        digest.update(str(path.relative_to(REPO)).encode() + b"\0")
        digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()[:20]


def build(target: Path) -> None:
    target.mkdir(parents=True, exist_ok=True)
    run(
        UV,
        "--no-config",
        "sync",
        "--locked",
        "--no-dev",
        "--no-editable",
        "--package",
        "crat-runner",
        "--managed-python",
        "--python",
        python_version(),
        HOME="/root",
        UV_PROJECT_ENVIRONMENT=str(target / "venv"),
        UV_LINK_MODE="copy",
        UV_PYTHON_INSTALL_DIR=str(APP / "python"),
    )
    for name in PROFILES:
        shutil.copyfile(REPO / "examples/profiles" / name, target / name)
    for source, name in H2_MANIFESTS.items():
        shutil.copyfile(REPO / "firmware/f411" / source, target / name)
    for name in PI_EXAMPLES:
        shutil.copyfile(REPO / "examples" / name, target / Path(name).name)


def diagnose(target: Path) -> None:
    tool = target / "venv/bin/crat-runner"
    prefix = ("runuser", "-u", USER, "--")
    if run(*prefix, tool.parent / "python", "-I", "--version") != f"Python {python_version()}":
        raise ValueError("Неверная версия интерпретатора раннера")
    for name in PROFILES:
        result = json.loads(
            run(*prefix, tool, "virtual", "--profile", target / name, "--case", "normal")
        )
        if result.get("virtual") is not True or result.get("status") != "ok":
            raise ValueError("Не пройдена диагностика виртуального стенда")
        print(f"{name} OK")


def install(*, update: bool) -> None:
    current = APP / "current"
    if update and not current.is_dir():
        raise ValueError("Обновляемая установка не найдена")
    try:
        active = run("systemctl", "show", UNIT.name, "--property=ActiveState", "--value")
    except subprocess.CalledProcessError as error:
        # systemctl may report an unknown unit (LSB 4) before first installation.
        if error.returncode != 4 or UNIT.exists() or update:
            raise
        active = "inactive"
    if active not in ("inactive", "failed"):
        raise ValueError("Сначала завершите задания и остановите службу")
    state(create=not update)
    target = APP / "releases" / revision()
    if not (target / "ready").is_file():
        build(target)
    diagnose(target)
    source = (REPO / "deploy/runner" / UNIT.name).read_text()
    with TemporaryDirectory(dir=APP) as tmp:
        candidate = Path(tmp) / UNIT.name
        candidate.write_text(source.replace("/opt/crat-runner/current", str(target)))
        run("systemd-analyze", "verify", candidate)
        (target / "ready").touch()
        link = Path(tmp) / "current"
        link.symlink_to(target, target_is_directory=True)
        with TemporaryDirectory(dir=UNIT.parent) as stage:
            pending = Path(stage) / UNIT.name
            pending.write_text(source)
            pending.chmod(0o644)
            os.replace(pending, UNIT)
        os.replace(link, current)
    run("systemctl", "daemon-reload")
    print(f"Установлена виртуальная служба {UNIT.name} ({target.name}). Автозапуск не изменён.")


def main() -> int:
    parser = argparse.ArgumentParser(description="Виртуальная служба CrAT для Ubuntu 24.04")
    parser.add_argument("command", choices=("check", "install", "update", "diagnose"))
    command = parser.parse_args().command
    try:
        check()
        if command == "check":
            return 0
        if os.geteuid() != 0:
            raise ValueError("Требуются права администратора")
        os.umask(0o022)
        if command == "diagnose":
            state(create=False)
            diagnose(APP / "current")
            return 0
        APP.mkdir(mode=0o755, exist_ok=True)
        info = APP.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
            raise ValueError("Нужен каталог приложения, доступный для записи только root")
        with (APP / "install.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            install(update=command == "update")
        return 0
    except (OSError, ValueError, KeyError, subprocess.CalledProcessError) as error:
        print(f"Ошибка установки CrAT. {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
