"""Functional PA1 evaluation over a verified, single-use K3 hardware capture.

No elapsed time, precision estimate, byte interpolation or timing grade is produced.
The sample validates the edge stream. The final state comes from the entire capture.
"""

from typing import Any

from crat_contracts.bundle import report_digest
from crat_contracts.scenario import CallStep
from crat_scenario import ParsedScenario

from .. import pa1
from . import Analysis, GpioWindow, MetricResult, Plan, metric_plans
from .journal import Journal, Records
from .observations import Reception, Sample, Trace, Transmission


class _Reply(Reception):
    block_sizes: tuple[int, ...]


def _gpio(tx: Transmission, trace: Trace, sample: Sample, plan: Plan) -> GpioWindow:
    if not (
        trace.start_ns <= tx.start_ns <= tx.end_ns <= sample.start_ns
        and sample.end_ns <= trace.end_ns
        and trace.end_ns >= tx.end_ns + plan.at + plan.duration
    ):
        raise ValueError("short_capture")
    level = trace.initial
    sampled = level
    for edge in trace.edges:
        if edge.level == level or edge.at_ns < tx.start_ns:
            raise ValueError("ambiguous_edge")
        level = edge.level
        if sample.start_ns <= edge.at_ns <= sample.end_ns:
            raise ValueError("ambiguous_sample")
        if edge.at_ns < sample.start_ns:
            sampled = level
    if sample.value != sampled:
        raise ValueError("inconsistent_sample")
    # Exactly one edge for switching. A stable-time claim is never made.
    return GpioWindow(
        rose=len(trace.edges) == 1 and level,
        fell=len(trace.edges) == 1 and not level,
        unchanged_low=not trace.edges and not level,
        unchanged_high=not trace.edges and level,
        rose_stable=False,
        fell_stable=False,
    )


def _verify_run(
    lab: ParsedScenario, journal: Journal, data: dict[str, Any]
) -> dict[tuple[str, str], bytes]:
    expected: list[tuple[str, str, str]] = []
    commands: dict[tuple[str, str], bytes] = {}
    for test in lab.model.tests:
        for call in test.steps:
            if not isinstance(call, CallStep) or not call.id:
                raise ValueError("invalid_scenario")
            expected.append((test.id, call.id, call.operation))
            commands[test.id, call.id] = (str(call.args.args["command"]) + "\r\n").encode("ascii")
            for index, step in enumerate(lab.model.sequences[call.args.sequence].steps):
                expected.append((test.id, call.id + "." + (step.id or f"@{index}"), step.operation))

    if (
        journal.status != "completed"
        or journal.error is not None
        or data["tests"]
        != [{"id": test.id, "iterations": 1, "status": "completed"} for test in lab.model.tests]
        or data["resets"] != len(lab.model.tests)
        or data["transmissions"] != len(commands)
        or data["operations"] != len(expected)
        or [(s.test, s.path, s.operation) for s in journal.steps] != expected
    ):
        raise ValueError("incomplete_run")
    for s in journal.steps:
        if s.iteration != 1 or s.phase != "steps" or s.status != "completed" or s.late:
            raise ValueError("incomplete_step")
        if s.operation == "uart.flush" and s.reading is None:
            raise ValueError("missing_flush")
        if s.reading and not s.reading["quality"]["complete"]:
            raise ValueError("measurement_loss")
    return commands


def _value(
    records: Records, plan: Plan, commands: dict[tuple[str, str], bytes]
) -> GpioWindow | str:
    test = plan.source.test
    tx = records.read(Transmission, (test, 1, plan.tx), "uart.send", "uart", plan.interface)
    if bytes.fromhex(tx.data_hex) != commands[test, plan.call]:
        raise ValueError("wrong_command")
    address = (test, 1, plan.source.measurement)
    if plan.metric.function == "gpio_window":
        trace = records.read(Trace, address, "gpio.capture.stop", "edge_detection", plan.pin)
        sample = records.read(
            Sample, (test, 1, plan.sample), "gpio.read", "digital_input", plan.pin
        )
        return _gpio(tx, trace, sample, plan)
    rx = records.read(_Reply, address, "uart.receive.wait", "uart", plan.interface)
    raw = bytes.fromhex(rx.data_hex)
    if (
        rx.status != "received"
        or rx.start_ns > tx.start_ns
        or not rx.block_sizes
        or sum(rx.block_sizes) != len(raw)
        or not raw.endswith(b"\r\n")
        or raw.count(b"\r\n") != 1
        or rx.byte_times_ns[0] < tx.start_ns
        or rx.deadline_ns != tx.end_ns + plan.timeout
    ):
        raise ValueError("incomplete_reply")
    return raw.decode("latin1")


def analyze_pa1(lab: ParsedScenario, data: dict[str, Any]) -> Analysis:
    """Only called after restoration against the actual receipt and pinned lab versions."""
    journal = Journal.model_validate(data)
    if (
        journal.clock_id != "linux.monotonic"
        or journal.scenario_sha256 != pa1.SCENARIO
        or journal.image_sha256 != pa1.IMAGE
        or journal.requirements != lab.requirements
    ):
        raise ValueError("Not the approved PA1 recording")
    records = Records(journal)
    plans = metric_plans(lab)
    error = None
    values: dict[str, str | GpioWindow] = {}
    try:
        commands = _verify_run(lab, journal, data)
        values = {p.metric.id: _value(records, p, commands) for p in plans}
    except (ValueError, KeyError, IndexError):
        error = "incomplete_pa1_capture"

    return Analysis(
        status="technical_error" if error else "ok",
        error=error,
        scenario_sha256=journal.scenario_sha256,
        image_sha256=journal.image_sha256,
        run_sha256=report_digest(data),
        metrics=tuple(
            MetricResult(
                id=p.metric.id,
                test=p.source.test,
                iteration=1,
                measurement=p.source.measurement,
                algorithm=pa1.ALGORITHMS[p.metric.function],
                status="technical_error" if error else "ok",
                reason=error,
                value=values.get(p.metric.id),
            )
            for p in plans
        ),
    )
