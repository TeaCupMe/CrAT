"""Execute only the pinned PA1 / BRR 136 binaries. No access to real peripherals."""

import argparse
import struct
from collections import deque
from hashlib import sha256
from pathlib import Path

import yaml
from unicorn import (
    UC_ARCH_ARM,
    UC_HOOK_MEM_READ,
    UC_HOOK_MEM_WRITE,
    UC_MODE_MCLASS,
    UC_MODE_THUMB,
    UC_PROT_EXEC,
    UC_PROT_READ,
    Uc,
)
from unicorn.arm_const import UC_ARM_REG_PC, UC_ARM_REG_SP, UC_ARM_REG_XPSR, UC_CPU_ARM_CORTEX_M4

FLASH, RAM, GPIO, USART, RCC, VTOR = (
    0x08000000,
    0x20000000,
    0x40020000,
    0x40011000,
    0x40023800,
    0xE000ED08,
)
HERE = Path(__file__).resolve().parent
SCENARIO = HERE.parents[2] / "examples/scenarios/uart_gpio_control_f411.yaml"


def exercise(image, commands):
    """One reset per test group. Check every MMIO write, including transient states."""
    sp, start = struct.unpack_from("<II", image)
    assert (sp, start) == (RAM + 131072, FLASH + 409)
    cpu = Uc(UC_ARCH_ARM, UC_MODE_THUMB | UC_MODE_MCLASS)
    cpu.ctl_set_cpu_model(UC_CPU_ARM_CORTEX_M4)
    cpu.mem_map(FLASH, 65536, UC_PROT_READ | UC_PROT_EXEC)
    cpu.mem_map(RAM, 131072)
    cpu.mem_map(0x40000000, 0x24000)
    cpu.mem_map(0xE000E000, 4096)
    cpu.mem_write(FLASH, image)
    cpu.reg_write(UC_ARM_REG_SP, sp)
    cpu.reg_write(UC_ARM_REG_XPSR, 1 << 24)
    rx, tx, edges = deque(), bytearray(), []
    level = None

    def poke(addr, value):
        cpu.mem_write(addr, struct.pack("<I", value))

    poke(RCC, 3)  # HSI enabled and ready
    poke(GPIO, 0xA8000000)
    poke(GPIO + 12, 0x64000000)
    setup = deque(
        [
            (VTOR, FLASH),
            (RCC, 3),
            (RCC + 8, 0),
            (RCC + 8, 0),
            (RCC + 48, 1),
            (RCC + 68, 16),
            (GPIO + 24, 2 << 16),  # LOW before PA1 is enabled
            (GPIO, 0xA8000004),
            (GPIO + 36, 0x770),
            (GPIO + 12, 0x64100000),
            (GPIO, 0xA8280004),
            (USART + 8, 136),
            (USART + 12, 0x200C),
        ]
    )

    def read(c, access, addr, size, value, data):
        if addr == USART:
            poke(addr, 0x80 | (0x20 | rx[0][1] if rx else 0))
        elif addr == USART + 4:
            poke(addr, rx.popleft()[0])
        else:
            assert addr != GPIO + 16, "Unexpected GPIO input read"

    def write(c, access, addr, size, value, data):
        nonlocal level
        assert size == 4
        if setup:
            expected = setup.popleft()
            assert (addr, value) == expected, (hex(addr), hex(value), expected)
        else:
            assert addr in (GPIO + 24, USART + 4), hex(addr)
        if addr == GPIO + 24:
            assert value in (2, 2 << 16)
            high = value == 2
            if level is not None and level != high:
                edges.append(high)
            level = high
        elif addr == USART + 4:
            tx.append(value)

    cpu.hook_add(UC_HOOK_MEM_READ, read, begin=USART, end=GPIO + 16)
    # Hook only MMIO. A global Unicorn 2.1.4 write hook changes IT state
    # on conditional RAM stores in the empty image's long-line parser.
    cpu.hook_add(UC_HOOK_MEM_WRITE, write, begin=0x40000000, end=0xFFFFFFFF)
    cpu.emu_start(start, 0, count=5000)
    assert not setup and not edges and not tx and level is False
    for request, reply, expected_level, noise in commands:
        tx.clear()
        edges.clear()
        expected_edges = [] if level == expected_level else [expected_level]
        rx.extend(
            (byte, 4 if noise and i == 0 else 0)
            for i, byte in enumerate((request + "\r\n").encode())
        )
        cpu.emu_start(cpu.reg_read(UC_ARM_REG_PC) | 1, 0, count=10000)
        assert not rx and tx == ((reply + "\r\n").encode() if reply else b""), (request, tx)
        assert edges == expected_edges and level == expected_level, (request, level, edges)


def lab(variant, requests):
    high = False
    for command, noise in requests:
        if command in ("ON", "OFF") and not noise:
            high = command == "ON"
            reply = "OK"
        elif command == "STATUS" and not noise:
            reply = "ON" if high else "OFF"
        else:
            reply = None if variant == "partial" else "ERROR"
        yield (
            command,
            None if variant == "empty" else reply,
            high and variant in ("reference", "partial"),
            noise,
        )


def main():
    if not __debug__:
        raise SystemExit("Run without Python optimization")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("images", type=Path)
    directory = parser.parse_args().images
    manifest = dict(line.split()[::-1] for line in (HERE / "SHA256SUMS").read_text().splitlines())
    groups = yaml.safe_load(SCENARIO.read_text(encoding="utf8"))["tests"]
    assert len(groups) == 5 and sum(len(group["steps"]) for group in groups) == 14
    for kind in ("reference", "partial", "fake", "empty", "selftest"):
        name = f"pa1-brr136-{kind}.bin"
        image = (directory / name).read_bytes()
        assert sha256(image).hexdigest() == manifest[name], name
        if kind == "selftest":
            exercise(
                image,
                [
                    ("PING", "SELFTEST", False, False),
                    ("HIGH", "ERROR", False, True),
                    ("MIRROR", "ERROR", False, False),
                    ("HIGH", "OK", True, False),
                    ("MIRROR", "ERROR", True, False),
                    ("PING", "SELFTEST", True, False),
                    ("LOW", "OK", False, False),
                    ("HIGH", "OK", True, False),
                    ("STOP", "OK", False, False),
                    ("ON", "ERROR", False, False),
                ],
            )
        else:
            for group in groups:
                requests = [(s["call"]["args"]["command"], False) for s in group["steps"]]
                exercise(image, lab(kind, requests))
            exercise(
                image,
                lab(
                    kind,
                    [
                        ("ON", True),
                        ("STATUS", False),
                        ("ON", False),
                        ("OFF", True),
                        ("STATUS", False),
                        ("OFF", False),
                    ],
                ),
            )
        print("PASS", name)


if __name__ == "__main__":
    main()
