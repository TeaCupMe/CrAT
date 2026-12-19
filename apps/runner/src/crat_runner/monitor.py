"""Dedicated presence monitor. No job polling, firmware access or line requests."""

import json
import os
import re
import signal
import sqlite3
import stat
import struct
import sys
import warnings
from collections.abc import Generator
from contextlib import closing, contextmanager
from getpass import GetPassWarning, getpass
from hashlib import sha256
from importlib.metadata import version
from pathlib import Path
from tempfile import NamedTemporaryFile
from time import sleep
from typing import Literal

from crat_contracts import api
from crat_contracts.common import Contract
from crat_contracts.hardware import GpioLink, HardwareProfile
from crat_contracts.rest import SUPPORTED
from crat_scenario.check_hardware import parse_document
from crat_scenario.hardware import validate_profile

from .bench_map import Adapter, BenchMap, Inventory, map_issues
from .claims import ClaimError, HTTPSMonitor, MonitorProtocolError, Rejected
from .pi_diagnostics import Expired, read_map
from .pi_inventory import PiInventory, text

type Presence = Literal["DETECTED", "MISSING", "AMBIGUOUS", "INACCESSIBLE", "UNKNOWN"]


class MonitorIdentity(Contract):
    kind: Literal["pi-monitor"]
    origin: str
    credentials: api.RunnerCredentials


def _private(path: Path, *, directory: bool = False) -> None:
    info = path.lstat()
    expected = stat.S_ISDIR if directory else stat.S_ISREG
    if not expected(info.st_mode) or (
        os.name == "posix"
        and (
            info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) != (0o700 if directory else 0o600)
        )
    ):
        raise ValueError("Expected private monitor state")


@contextmanager
def _exclusive(directory: Path) -> Generator[Path]:
    _private(directory, directory=True)
    if any(
        (directory / name).exists() or (directory / name).is_symlink()
        for name in (
            "identity.json",
            "owner.sqlite",
            "controller.sqlite",
        )
    ):
        raise ValueError("Virtual state in monitor directory")
    lock = directory / "monitor-owner.sqlite"
    if lock.is_symlink() or (lock.exists() and not lock.is_file()):
        raise ValueError("Invalid monitor lock")
    with closing(sqlite3.connect(lock, timeout=0)) as db:
        db.execute("BEGIN EXCLUSIVE")
        yield directory / "monitor-identity.json"


def register_monitor(directory: Path, origin: str, ca_file: str | None) -> int:
    try:
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        with _exclusive(directory) as path:
            if path.exists() or path.is_symlink():
                raise ValueError("Already registered")
            remote = HTTPSMonitor(origin, ca_file=ca_file)
            with warnings.catch_warnings():
                warnings.simplefilter("error", GetPassWarning)
                token = (
                    getpass("Токен монитора: ") if sys.stdin.isatty() else sys.stdin.readline(4097)
                )
            if len(token) > 4096 or not token.strip():
                raise ValueError("Invalid token")
            credentials = remote.register(
                api.Registration(
                    schema_version="1.0",
                    token=token.strip(),
                    runner_version=version("crat-runner"),
                    supported_protocols=SUPPORTED.runner_protocols,
                    supported_schemas=SUPPORTED.document_versions,
                )
            )
            identity = MonitorIdentity(kind="pi-monitor", origin=origin, credentials=credentials)
            pending = NamedTemporaryFile(dir=directory, delete=False)
            try:
                with pending as output:
                    output.write(identity.model_dump_json().encode())
                    output.flush()
                    os.fsync(output.fileno())
                os.link(pending.name, path)  # atomic and never overwrite an existing registration
            finally:
                Path(pending.name).unlink(missing_ok=True)
        print(credentials.runner_id)
        return 0
    except (ClaimError, OSError, ValueError, sqlite3.Error, EOFError, GetPassWarning):
        print(
            "Не удалось зарегистрировать монитор. Проверьте приглашение и каталог.", file=sys.stderr
        )
        return 2
    except KeyboardInterrupt:
        return 130


def _adapter(inventory: Inventory, selectors: BenchMap, role: Adapter) -> Presence:
    matches = inventory.usb_candidates.probe if role == "probe" else inventory.usb_candidates.serial
    expected = selectors.probe if role == "probe" else selectors.serial
    if not matches:
        return "UNKNOWN" if f"{role}_identity_unavailable" in inventory.problems else "MISSING"
    if len(matches) != 1:
        return "AMBIGUOUS"
    device = matches[0]
    if (device.port, device.vid, device.pid) != (expected.port, expected.vid, expected.pid):
        return "UNKNOWN"
    if role == "serial":
        if len(device.tty) > 1:
            return "AMBIGUOUS"
        if (
            not device.tty
            or "cp210x" not in device.drivers
            or not re.fullmatch("ttyUSB[0-9]+", device.tty[0])
        ):
            return "UNKNOWN"
    access = inventory.usb_access.get(role)
    if access and access.status in ("access_denied", "node_unavailable"):
        return "INACCESSIBLE"
    if not access or access.status != "rw" or not access.path:
        return "UNKNOWN"
    if role == "serial" and access.path != "/dev/" + device.tty[0]:
        return "UNKNOWN"
    if role == "probe":
        node = re.fullmatch(r"/dev/bus/usb/([0-9]{3})/([0-9]{3})", access.path)
        if not node or int(node[1]) != int(expected.port.partition("-")[0]) or not int(node[2]):
            return "UNKNOWN"
    if any(problem.startswith(role + "_") for problem in inventory.problems):
        return "UNKNOWN"
    return "DETECTED"


def _controller(inventory: Inventory, selectors: BenchMap) -> Presence:
    if "gpio_ambiguous" in inventory.problems or len(inventory.gpio) > 1:
        return "AMBIGUOUS"
    if "gpio_access_denied" in inventory.problems or "gpio_node_unavailable" in inventory.problems:
        return "INACCESSIBLE"
    if not inventory.gpio:
        return "MISSING" if "gpio_controller_unresolved" in inventory.problems else "UNKNOWN"
    name = inventory.gpio[0]
    info = inventory.gpio_info.get(name)
    if (
        info
        and info.model_dump()
        == {"name": name, "label": selectors.gpio.label, "lines": selectors.gpio.lines}
        and not any(problem.startswith("gpio_") for problem in inventory.problems)
    ):
        return "DETECTED"
    return "UNKNOWN"


def _expired(*_: object) -> None:
    raise Expired


def scan(selectors: BenchMap) -> Inventory | None:
    if (
        sys.platform != "linux"
        or os.geteuid() == 0
        or os.uname().machine != "aarch64"
        or struct.calcsize("P") != 8
    ):
        raise ValueError("Unsupported monitor host")
    previous = signal.signal(signal.SIGALRM, _expired)
    try:
        signal.alarm(10)
        model = text(Path("/proc/device-tree/model"))
        release = dict(
            line.split("=", 1) for line in text(Path("/etc/os-release")).splitlines() if "=" in line
        )
        system = [release.get(k, "").strip('"') for k in ("ID", "VERSION_ID")]
        if not re.fullmatch(r"Raspberry Pi 3 Model B( Rev [0-9.]+)?", model) or system != [
            "ubuntu",
            "24.04",
        ]:
            raise ValueError("Wrong monitor host")
        try:
            snapshot, _ = PiInventory(Path("/"), selectors).collect(model, system, False)
            return snapshot
        except (ValueError, RuntimeError):
            return None
    except (OSError, Expired):
        return None
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous or signal.SIG_DFL)


def presence(
    auth: api.RunnerCredentials, selectors: BenchMap, snapshot: Inventory | None
) -> api.MonitorHeartbeat:
    return api.MonitorHeartbeat(
        schema_version="1.0",
        runner_version=version("crat-runner"),
        supported_protocols=SUPPORTED.runner_protocols,
        supported_schemas=SUPPORTED.document_versions,
        profile=auth.profile,
        state="INITIALIZING",
        self_test="PENDING",
        instruments=(
            api.MonitorInstrument(
                instrument=selectors.probe.instrument,
                driver="jlink",
                presence=_adapter(snapshot, selectors, "probe") if snapshot else "UNKNOWN",
            ),
            api.MonitorInstrument(
                instrument=selectors.serial.instrument,
                driver="usb_uart",
                presence=_adapter(snapshot, selectors, "serial") if snapshot else "UNKNOWN",
            ),
            api.MonitorInstrument(
                instrument=selectors.gpio.instrument,
                driver="rpi_gpio",
                presence=_controller(snapshot, selectors) if snapshot else "UNKNOWN",
            ),
        ),
    )


def _loop(
    remote: HTTPSMonitor, auth: api.RunnerCredentials, selectors: BenchMap, once: bool
) -> int:
    if auth.protocol_version not in SUPPORTED.runner_protocols:
        raise ValueError("Unsupported monitor protocol")
    verified = False
    while True:
        try:
            if not verified:
                raw = remote.profile(auth)
                if sha256(raw).hexdigest() != auth.profile.sha256:
                    raise ValueError("Profile digest mismatch")
                profile = parse_document(raw.decode("utf-8"), HardwareProfile)
                validate_profile(profile)
                observable = {
                    link.channel
                    for links in profile.connections.values()
                    for link in links
                    if isinstance(link, GpioLink)
                    and link.instrument == selectors.gpio.instrument
                    and link.role == "observe"
                }
                if (
                    profile.version != auth.profile.version
                    or map_issues(profile, (), selectors)
                    or not set(selectors.gpio.observe) <= observable
                ):
                    raise ValueError("Profile map mismatch")
                verified = True
            heartbeat = presence(auth, selectors, scan(selectors))
            ack = remote.heartbeat(auth, heartbeat)
        except ClaimError as exc:
            if (
                once
                or isinstance(exc, MonitorProtocolError)
                or (isinstance(exc, Rejected) and exc.status not in (429, 503))
            ):
                raise
            print("Не получено подтверждение монитора. Повтор с новым снимком.", file=sys.stderr)
            sleep((exc.retry_after if isinstance(exc, Rejected) else None) or 5)
            continue
        print(
            json.dumps({entry.instrument: entry.presence for entry in heartbeat.instruments}),
            flush=True,
        )
        if once:
            return 0
        sleep(ack.timing.heartbeat_seconds)


def monitor_pi(directory: Path, mapping: Path, ca_file: str | None, *, once: bool) -> int:
    try:
        with _exclusive(directory) as path:
            _private(path)
            if path.stat().st_size > 65_536:
                raise ValueError("Oversize identity")
            identity = MonitorIdentity.model_validate_json(path.read_bytes(), strict=True)
            remote = HTTPSMonitor(identity.origin, ca_file=ca_file)
            return _loop(remote, identity.credentials, read_map(mapping), once)
    except (OSError, ValueError, ClaimError, sqlite3.Error, RecursionError):
        print(
            "Не удалось передать состояние. Проверьте регистрацию, профиль, карту и доступ.",
            file=sys.stderr,
        )
        return 2
    except KeyboardInterrupt:
        return 130
