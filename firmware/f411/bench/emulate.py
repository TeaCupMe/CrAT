"""Execute the actual Cortex-M binary with mock MMIO. Requires unicorn 2 and PyYAML."""

import collections
import pathlib
import struct

import yaml
from unicorn import (
    UC_ARCH_ARM,
    UC_HOOK_MEM_READ,
    UC_HOOK_MEM_WRITE,
    UC_MODE_MCLASS,
    UC_MODE_THUMB,
    Uc,
)
from unicorn.arm_const import UC_ARM_REG_PC, UC_ARM_REG_SP, UC_ARM_REG_XPSR

raw = pathlib.Path(__file__).with_name("bench.bin").read_bytes()
sp, start = struct.unpack_from("<II", raw)
assert sp == 0x20020000 and start & 1 and 0x08000000 < start < 0x08000000 + len(raw)
tests = yaml.safe_load(
    (
        pathlib.Path(__file__).resolve().parents[3]
        / "examples/scenarios/uart_gpio_control_f411.yaml"
    ).read_text(encoding="utf8")
)["tests"]
BASE, PORT, UART, RCC = 0x08000000, 0x40020000, 0x40011000, 0x40023800


def word(cpu, addr):
    return int.from_bytes(cpu.mem_read(addr, 4), "little")


def poke(cpu, addr, value):
    cpu.mem_write(addr, struct.pack("<I", value))


def run(group, inputs):
    cpu = Uc(UC_ARCH_ARM, UC_MODE_THUMB | UC_MODE_MCLASS)
    cpu.mem_map(BASE, 65536)
    cpu.mem_map(0x20000000, 131072)
    cpu.mem_map(0x40000000, 0x24000)
    cpu.mem_write(BASE, raw)
    cpu.reg_write(UC_ARM_REG_SP, sp)
    cpu.reg_write(UC_ARM_REG_XPSR, 1 << 24)
    poke(cpu, PORT, 0xA8000000)
    poke(cpu, PORT + 12, 0x64000000)
    rx, tx, edges = collections.deque(), bytearray(), []

    def read(c, access, addr, size, value, data):
        if addr == UART:
            poke(c, addr, 0x80 | (0x20 if rx else 0))
        if addr == UART + 4:
            poke(c, addr, rx.popleft())

    def write(c, access, addr, size, value, data):
        assert addr in (
            PORT,
            PORT + 12,
            PORT + 24,
            PORT + 36,
            UART + 4,
            UART + 8,
            UART + 12,
            RCC + 48,
            RCC + 68,
        )
        if addr == PORT + 24:
            assert value in (2, 2 << 16)
            v = 2 if value == 2 else 0
            if word(c, PORT + 20) != v:
                edges.append(int(bool(v)))
            poke(c, PORT + 20, v)
        if addr == UART + 4:
            tx.append(value)

    cpu.hook_add(UC_HOOK_MEM_READ, read, begin=UART, end=UART + 4)
    cpu.hook_add(UC_HOOK_MEM_WRITE, write, begin=0x40000000, end=0x40023FFF)
    cpu.emu_start(start, 0, count=5000)
    assert word(cpu, RCC + 48) & 1 and word(cpu, RCC + 68) & 16
    assert word(cpu, PORT) == 0xA8280004 and word(cpu, PORT + 36) == 0x770
    assert word(cpu, UART + 8) == 136 and word(cpu, UART + 12) == 0x200C
    assert not edges and not tx
    high = False
    for msg in inputs:
        tx.clear()
        edges.clear()
        prev = high
        if msg in ("ON", "OFF"):
            high = msg == "ON"
            want = "OK"
        elif msg == "STATUS":
            want = "ON" if high else "OFF"
        else:
            want = "ERROR"
        rx.extend((msg + "\r\n").encode())
        cpu.emu_start(cpu.reg_read(UC_ARM_REG_PC) | 1, 0, count=100000)
        assert not rx and tx == (want + "\r\n").encode(), (msg, tx)
        assert edges == ([] if prev == high else [int(high)]), (msg, edges)
        assert bool(word(cpu, PORT + 20) & 2) == high
    print("PASS", group, len(inputs))


for case in tests:
    run(case["id"], [step["call"]["args"]["command"] for step in case["steps"]])
run("framing", ["", "ON", "STATUS " * 20, "ON\x00", "OFF\n", "STATUS", "OFF"])
