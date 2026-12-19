"""One virtual exchange to test the driver stack, independent of the DSL executor."""

import hashlib
from typing import Any

from crat_contracts.hardware import (
    HardwareProfile,
    HardwareRequirements,
    PinNeed,
    UartMode,
    UartNeed,
)
from crat_scenario.hardware import check_hardware

from .bench import VirtualBench, lab_output_pin
from .instruments import DriverError
from .simulation import Failure, Firmware, Simulation

CASES = ("normal", "silent", "lost-edge", "gpio-failure", "uart-failure", "programmer-failure")


def lab_requirements(profile: HardwareProfile) -> HardwareRequirements:
    pin = lab_output_pin(profile)
    return HardwareRequirements(
        schema_version="1.0",
        kind="hardware_requirements",
        target=profile.target,
        requirements=(
            UartNeed(
                capability="uart",
                interface="USART1",
                mode=UartMode(baudrate=115200, data_bits=8, parity="none", stop_bits="1"),
            ),
            PinNeed(capability="edge_detection", pins=(pin,)),
            PinNeed(capability="digital_input", pins=(pin,)),
        ),
    )


def diagnose(profile: HardwareProfile, case: str) -> dict[str, Any]:
    pin = lab_output_pin(profile)
    requirements = lab_requirements(profile)
    instruments = {b.capability: b.instrument for b in check_hardware(profile, requirements)}
    simulations = {
        "normal": Simulation(),
        "silent": Simulation(firmware=Firmware.EMPTY),
        "lost-edge": Simulation(lost_edges=frozenset({1})),
        "gpio-failure": Simulation(failure=Failure(instruments["digital_input"], "read")),
        "uart-failure": Simulation(failure=Failure(instruments["uart"], "send")),
        "programmer-failure": Simulation(failure=Failure(instruments["flash"], "flash")),
    }
    bench = VirtualBench(profile, requirements, simulations[case])
    result: dict[str, Any] = {"virtual": True, "case": case, "clock_id": bench.clock.clock_id}
    try:
        with bench:
            image = b"CrAT virtual fixture"
            bench.programmer.flash(
                image, address=bench.platform.flash.start, sha256=hashlib.sha256(image).hexdigest()
            )
            bench.reset()
            bench.clock.wait_until(bench.clock.now_ns + 1_000_000_000)
            port = bench.uart("USART1")
            port.flush()
            receiver = port.receive(until=b"\r\n")
            capture = bench.capture(pin)
            tx = port.send(b"ON\r\n")
            bench.clock.wait_until(tx.end_ns + 100_000_000)
            sample = bench.read(pin)
            bench.clock.wait_until(tx.end_ns + 200_000_000)
            trace = capture.stop()
            rx = receiver.wait(tx.end_ns + 500_000_000)
            result.update(
                tx_end_ns=tx.end_ns,
                uart={
                    "status": rx.status,
                    "data_hex": rx.data.hex(),
                    "times_ns": rx.byte_times_ns,
                    "quality": rx.quality.model_dump(),
                },
                gpio={
                    "pin": pin,
                    "initial": trace.initial,
                    "sample": sample.value,
                    "sample_ns": sample.end_ns,
                    "edges": [(e.at_ns, e.level) for e in trace.edges],
                    "quality": trace.quality.model_dump(),
                },
            )
            if not trace.quality.complete or not rx.quality.complete:
                result["status"] = "incomplete"
            elif rx.status == "timeout":
                result["status"] = "dut_timeout"
            elif (
                rx.data == b"OK\r\n"
                and not trace.initial
                and sample.value
                and len(trace.edges) == 1
                and trace.edges[0].level
            ):
                result["status"] = "ok"
            else:
                result["status"] = "unexpected_response"
    except DriverError as fault:
        result.update(
            status="driver_error",
            instrument=fault.instrument,
            operation=fault.operation,
            reason=fault.reason,
        )
    return result
