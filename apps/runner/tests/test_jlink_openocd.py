"""In-memory implementation of the restricted OpenOCD pipe. Never spawns a process."""

import re
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from hashlib import sha256
from pathlib import Path
from struct import pack, unpack
from uuid import uuid4

import pytest

from crat_runner import jlink_openocd as ocd
from crat_runner import jlink_program as jp
from crat_runner.instruments import DriverError

REFERENCE = pack("<II", 0x20020000, 0x08000009) + b"model reference!"
PARTIAL = REFERENCE[:12]
UID = pack("<III", 123, 456, 789)
OPTIONS = 0x0FFFAAFD
SERIAL = "123456789"
GEOMETRY = """#0 : stm32f2x at 0x08000000, size 0x00080000, buswidth 0, chipwidth 0
    #  0: 0x00000000 (0x4000 16kB) not protected
    #  1: 0x00004000 (0x4000 16kB) not protected
    #  2: 0x00008000 (0x4000 16kB) not protected
    #  3: 0x0000c000 (0x4000 16kB) not protected
    #  4: 0x00010000 (0x10000 64kB) not protected
    #  5: 0x00020000 (0x20000 128kB) not protected
    #  6: 0x00040000 (0x20000 128kB) not protected
    #  7: 0x00060000 (0x20000 128kB) not protected
device id = 0x10006431"""
CONFIG_START = b"if {[catch {"
CONFIG_END = b'} result]} {set reply ERR} else {set reply "OK:$result"}\x1a'


@dataclass
class MemoryPipe:
    simulated: bool = True
    commands: list[str] = field(default_factory=list[str])
    memory: bytearray = field(default_factory=lambda: bytearray(b"\x55" * (512 * 1024)))
    state: str = "running"
    closed: bool = False
    config: bytes = b""
    payload: bytes = b""
    geometry: str = GEOMETRY
    uid: bytes = UID
    idcode: int = 0x10006431
    size: int = 512
    options: int = OPTIONS
    control: int = 0x80000000
    status: int = 0
    inject: Callable[[str, bytes], bytes] = lambda command, reply: reply

    def start(self, argv: tuple[str, ...], image: bytes, config: bytes, check: ocd.Check) -> None:
        check()
        assert not self.config and not self.closed
        assert argv == ("/usr/bin/openocd", "-f", "/proc/self/fd/4")
        assert b"gdb_port disabled\ntelnet_port disabled\ntcl_port pipe\n" in config
        assert b"adapter driver jlink\nadapter serial 123456789\ntransport select swd\n" in config
        assert b"adapter speed 1000\n" in config
        assert all(key not in config for key in (b"source", b"unlock", b"erase", b"load", b"mww"))
        self.config = config
        self.payload = image

    def request(self, frame: bytes, check: ocd.Check) -> bytes:
        check()
        assert self.config and not self.closed
        assert frame.startswith(CONFIG_START) and frame.endswith(CONFIG_END)
        command = frame[len(CONFIG_START) : -len(CONFIG_END)].decode()
        self.commands.append(command)
        return self.inject(command, b"OK:" + self.handle(command).encode() + b"\x1a")

    def handle(self, command: str) -> str:
        if command.startswith("read_memory "):
            _, address, width, count = command.split()
            start = int(address, 16)
            if start == 0xE0042000:
                assert (width, count) == ("32", "1")
                return str(self.idcode)
            if start == 0x1FFF7A22:
                assert (width, count) == ("16", "1")
                return hex(self.size)
            if start == 0x1FFF7A10:
                assert (width, count) == ("32", "3")
                return " ".join(map(hex, unpack("<III", self.uid)))
            if start == 0x40023C0C:
                assert (width, count) == ("32", "3")
                return f"{self.status} {self.control} {self.options}"
            offset = start - 0x08000000
            assert self.state == "halted" and 0 <= offset <= len(self.memory) - 4096
            assert (width, count) == ("32", "1024")
            return " ".join(map(hex, unpack("<1024I", self.memory[offset : offset + 4096])))
        if command == "flash info 0":
            return self.geometry
        if command == "pa1.cpu curstate":
            return self.state
        if command in ("halt 1000", "reset halt", "reset run"):
            self.state = "running" if command == "reset run" else "halted"
        elif command == f"pa1.cpu arp_waitstate {self.state} 1000":
            pass
        elif match := re.fullmatch(r"flash erase_sector 0 ([0-3]) \1", command):
            assert self.state == "halted"
            offset = int(match[1]) * 16384
            self.memory[offset : offset + 16384] = b"\xff" * 16384
        else:
            assert command == "flash write_bank 0 /proc/self/fd/3 0"
            assert self.state == "halted" and self.memory[:65536] == b"\xff" * 65536
            self.memory[: len(self.payload)] = self.payload
        return ""

    def close(self) -> None:
        self.closed = True


@dataclass
class Rig:
    build: Path
    pipe: MemoryPipe
    settings: ocd.Bench
    permit: jp.TrialPermit
    revoked: bool = False

    def grant(self) -> jp.TrialPermit | None:
        return None if self.revoked else self.permit

    def driver(self) -> jp.TrialProgrammer:
        return jp.TrialProgrammer(
            ocd.OpenOcdTransport(self.settings, self.build, self.pipe, self.build),
            self.build,
            authorize=self.grant,
            clock=lambda: 0,
        )


@pytest.fixture
def rig(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Rig:
    tmp_path.chmod(0o700)
    lines: list[str] = []
    for role, image in (("reference", REFERENCE), ("partial", PARTIAL)):
        name = f"pa1-brr136-{role}.bin"
        (tmp_path / name).write_bytes(image)
        lines.append(sha256(image).hexdigest() + "  " + name)

    def manifest(trial: bool) -> bytes:
        assert trial is True
        return "\n".join(lines).encode()

    monkeypatch.setattr(jp, "installed_manifest", manifest)
    settings = ocd.Bench(uuid4(), uuid4(), sha256(UID).hexdigest(), SERIAL, True)
    permit = jp.TrialPermit(
        uuid4(),
        settings.kit_id,
        settings.target_id,
        "reference",
        sha256(pack("<I", OPTIONS)).hexdigest(),
        jp.ORIGIN,
        jp.END,
        10**18,
    )
    return Rig(tmp_path, MemoryPipe(), settings, permit)


def flash(driver: jp.TrialProgrammer, image: bytes = REFERENCE) -> None:
    driver.flash(image, address=jp.ORIGIN, sha256=sha256(image).hexdigest())


def test_binding_without_halt_or_bank(rig: Rig) -> None:
    info = ocd.read_binding(SERIAL, rig.pipe, lambda: None)
    assert info == ocd.Binding(rig.settings.uid_sha256, rig.permit.expected_options_sha256)
    assert rig.pipe.closed and len(rig.pipe.commands) == 4
    assert all(cmd.startswith("read_memory ") for cmd in rig.pipe.commands)
    assert not rig.pipe.payload and b"flash bank" not in rig.pipe.config
    assert SERIAL not in repr(rig.settings) and info.uid_sha256 not in repr(info)


@pytest.mark.parametrize(
    "serial", ["", "0", "-10", "123\ninit", "42;reset", " 123", "4294967296", "１２３"]
)
def test_invalid_serial(rig: Rig, serial: str) -> None:
    with pytest.raises(DriverError, match="invalid_probe"):
        ocd.read_binding(serial, rig.pipe, lambda: None)
    assert not rig.pipe.config


@pytest.mark.parametrize(
    "reply",
    [
        b"",
        b"ERR\x1a",
        b"OK:0",
        b"OK:0\x1a\x1a",
        b"OK:\x00\x1a",
        b"OK:\xff\x1a",
        b"OK:0x10006431 hi\x1a",
        b"OK:-1\x1a",
        b"OK:4294967296\x1a",
        b"OK:" + b"0" * 32768 + b"\x1a",
    ],
)
def test_malformed(rig: Rig, reply: bytes) -> None:
    rig.pipe.inject = lambda command, original: reply
    with pytest.raises(DriverError):
        ocd.read_binding(SERIAL, rig.pipe, lambda: None)
    assert rig.pipe.closed


@pytest.mark.parametrize(
    ("attr", "value"),
    [
        ("status", 2),
        ("status", 65536),
        ("control", 0),
        ("options", OPTIONS & ~1),
        ("options", OPTIONS | 2),
        ("options", OPTIONS ^ 0x100),
        ("options", OPTIONS ^ 0x80000000),
        ("options", OPTIONS ^ 0x800000),
        ("options", OPTIONS ^ 0x20),
        ("size", 256),
        ("idcode", 0x20006431),
        ("uid", bytes(12)),
        ("uid", b"u" * 12),
    ],
)
def test_target_fault_before_halt(rig: Rig, attr: str, value: object) -> None:
    setattr(rig.pipe, attr, value)
    driver = rig.driver()
    with pytest.raises(DriverError):
        driver.initialize()
    assert rig.pipe.closed and "halt 1000" not in rig.pipe.commands
    assert (rig.build / "pa1-trial.pending").exists()


@pytest.mark.parametrize(
    "description",
    [
        "",
        GEOMETRY.replace("16kB", "64kB"),
        GEOMETRY.replace("stm32f2x", "stm32f1x"),
        GEOMETRY.replace("not protected", "protected"),
        GEOMETRY.replace("0x00060000", "0x00050000"),
        GEOMETRY + "\n#1 : extra bank",
    ],
)
def test_wrong_geometry(rig: Rig, description: str) -> None:
    rig.pipe.geometry = description
    with pytest.raises(DriverError):
        rig.driver().initialize()
    assert rig.pipe.commands[-1] == "flash info 0" and rig.pipe.closed


def test_pair_and_five_resets(rig: Rig) -> None:
    original = rig.pipe.memory[65536:]
    for role, image in (("reference", REFERENCE), ("partial", PARTIAL)):
        rig.pipe = MemoryPipe(memory=rig.pipe.memory)
        rig.permit = replace(rig.permit, request_id=uuid4(), role=role)
        driver = rig.driver()
        driver.initialize()
        flash(driver, image)
        driver.verify(image, address=jp.ORIGIN)
        for _ in range(5):
            driver.reset_run()
            assert rig.pipe.state == "running"
        driver.close()
        assert rig.pipe.closed and rig.pipe.state == "halted"
        assert (
            rig.pipe.commands.count("reset run") == 5 and rig.pipe.commands.count("reset halt") == 1
        )
        assert rig.pipe.commands.count("read_memory 0x08010000 32 1024") == 3
        assert rig.pipe.commands.count("read_memory 0x08000000 32 1024") == 3
        assert rig.pipe.memory[:65536] == image.ljust(65536, b"\xff")
        assert rig.pipe.memory[65536:] == original
        with pytest.raises(DriverError, match="claim_denied"):
            rig.driver().initialize()


def test_reset_forbidden_before_verify(rig: Rig) -> None:
    driver = rig.driver()
    driver.initialize()
    flash(driver)
    with pytest.raises(DriverError, match="invalid_state"):
        driver.reset_run()
    driver.close()
    assert "reset run" not in rig.pipe.commands
    assert (rig.build / "pa1-trial.pending").exists()


@pytest.mark.parametrize(
    "event", ["revoke", "outside", "incomplete", "reply", "uid", "protection", "write"]
)
def test_abort_blocks_restart(rig: Rig, event: str) -> None:
    def inject(command: str, reply: bytes) -> bytes:
        if command == "flash erase_sector 0 0 0":
            if event == "revoke":
                rig.revoked = True
            if event == "outside":
                rig.pipe.memory[-1] ^= 1
            if event == "incomplete":
                rig.pipe.memory[0] = 0
            if event == "uid":
                rig.pipe.uid = b"X" * 12
            if event == "protection":
                rig.pipe.options ^= 0x10000
            if event == "reply":
                return b"ERR\x1a"
        if command.startswith("flash write_bank") and event == "write":
            rig.pipe.memory[8192] = 0
        return reply

    rig.pipe.inject = inject
    driver = rig.driver()
    driver.initialize()
    with pytest.raises(DriverError):
        flash(driver)
    driver.close()
    assert rig.pipe.closed and driver.stage == jp.Stage.FAULTED
    if event not in ("outside", "incomplete", "write"):
        assert "flash erase_sector 0 1 1" not in rig.pipe.commands
    if event != "write":
        assert not any(cmd.startswith("flash write_bank") for cmd in rig.pipe.commands)
    rig.revoked = False
    rig.permit = replace(rig.permit, request_id=uuid4())
    with pytest.raises(DriverError, match="claim_denied"):
        rig.driver().initialize()


def test_busy_session_and_swapped_backend(rig: Rig) -> None:
    driver = rig.driver()
    driver.initialize()
    with pytest.raises(DriverError, match="claim_denied"):
        rig.driver().initialize()
    rig.pipe.simulated = False
    with pytest.raises(DriverError, match="unavailable"):
        flash(driver)
    driver.close()
    assert rig.pipe.closed


def test_physical_factory_inert_and_requires_permission(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig.pipe.simulated = False
    monkeypatch.setattr(ocd, "OpenOcdPipe", lambda: rig.pipe)
    rig.revoked = True
    driver = ocd.physical_programmer(rig.settings, rig.build, rig.build, authorize=rig.grant)
    assert not driver.info.virtual and driver.info.driver == "linux.openocd_jlink"
    with pytest.raises(DriverError, match="trial_permit_required"):
        driver.initialize()
    assert not rig.pipe.config
