import hashlib
import json
from pathlib import Path

import pytest

from crat_contracts.hardware import HardwareProfile
from crat_runner.bench import VirtualBench
from crat_runner.cli import main
from crat_runner.execution import execute
from crat_runner.instruments import Level, Reception, Trace, Transmission
from crat_runner.simulation import Failure, Firmware, Simulation
from crat_scenario import ParsedScenario, ScenarioError, load_scenario, parse_scenario
from crat_scenario.check_hardware import read_document

EXAMPLES = Path(__file__).resolve().parents[3] / "examples"
LAB = EXAMPLES / "scenarios/uart_gpio_control.yaml"
PROFILE = EXAMPLES / "profiles/bluepill_basic.yaml"
IMAGE = b"virtual lab"
SHA = hashlib.sha256(IMAGE).hexdigest()
MS = 1_000_000


@pytest.fixture(scope="module")
def profile() -> HardwareProfile:
    return read_document(PROFILE, HardwareProfile)


@pytest.fixture(scope="module")
def lab() -> ParsedScenario:
    return load_scenario(LAB)


def test_reference_run(lab: ParsedScenario, profile: HardwareProfile) -> None:
    bench = VirtualBench(
        profile, lab.requirements, Simulation(failure=Failure("probe", "flash", 2))
    )
    report = execute(lab, bench, IMAGE, sha256=SHA)
    assert report.status == "completed"
    assert report.operations == lab.operations == 140
    assert report.transmissions == 14
    assert report.resets == 5
    assert bench.dut.in_reset and bench.dut.command_count == 14
    assert [t.id for t in report.tests] == [t.id for t in lab.model.tests]
    assert all(t.status == "completed" and t.iterations == 1 for t in report.tests)
    commands = [s.reading for s in report.steps if isinstance(s.reading, Transmission)]
    assert [t.data for t in commands] == [
        word.encode() + b"\r\n"
        for word in "STATUS ON OFF ON ON ON OFF OFF STATUS ON STATUS INVALID ON INVALID".split()
    ]
    expected = "OFF OK OK OK OK OK OK OK OFF OK ON ERROR OK ERROR".split()
    assert [
        s.reading.data
        for s in report.steps
        if isinstance(s.reading, Reception) and s.operation == "uart.receive.wait"
    ] == [word.encode() + b"\r\n" for word in expected]
    elapsed = 0
    for test in lab.model.tests:
        elapsed += 1000 * MS
        for step in test.steps:

            def read(name: str, *, test_id: str = test.id, prefix: str = str(step.id)):
                return report.observation(test_id, 1, f"{prefix}.{name}")

            tx, sample, trace, reply = map(read, ("tx", "sample", "trace", "reply"))
            assert isinstance(tx, Transmission) and tx.start_ns == elapsed
            assert isinstance(sample, Level) and sample.end_ns == tx.end_ns + 100 * MS
            assert isinstance(trace, Trace) and trace.start_ns == tx.start_ns
            assert trace.end_ns == tx.end_ns + 200 * MS
            assert isinstance(reply, Reception) and reply.start_ns == tx.start_ns
            assert reply.end_ns == tx.end_ns + 5 * MS
            assert reply.deadline_ns == tx.end_ns + 500 * MS
            elapsed = trace.end_ns
    assert report.end_ns == elapsed


@pytest.mark.parametrize(
    ("silent", "last", "skips"),
    [
        (2, "first_on", ["first_off", "second_on"]),
        (3, "first_off", ["second_on"]),
    ],
)
def test_timeout_keeps_gpio_and_skips_only_chain(
    lab: ParsedScenario, profile: HardwareProfile, silent: int, last: str, skips: list[str]
) -> None:
    bench = VirtualBench(profile, lab.requirements, Simulation(silent_commands=frozenset({silent})))
    result = execute(lab, bench, IMAGE, sha256=SHA)
    assert result.status == "completed"
    assert result.transmissions == 14 - len(skips)
    assert result.operations == result.transmissions * 10
    assert [s.path for s in result.steps if s.status == "skipped"] == skips
    assert [t.status for t in result.tests] == ["completed", "skip_test"] + ["completed"] * 3
    reply = result.observation("switching", 1, last + ".reply")
    trace = result.observation("switching", 1, last + ".trace")
    assert isinstance(trace, Trace) and len(trace.edges) == 1 and trace.quality.complete
    assert isinstance(reply, Reception) and reply.status == "timeout" and reply.quality.complete
    assert reply.end_ns == trace.end_ns + 300 * MS
    after = result.observation("idempotency", 1, "set_high.trace")
    assert (
        isinstance(after, Trace)
        and not after.initial
        and after.start_ns >= reply.end_ns + 1000 * MS
    )
    assert result.resets == 5 and bench.dut.in_reset


@pytest.mark.parametrize(
    ("model", "sent", "timeouts"),
    [
        (Firmware.REFERENCE, 14, 0),
        (Firmware.PARTIAL, 12, 1),
        (Firmware.FAKE, 14, 0),
        (Firmware.EMPTY, 5, 5),
    ],
)
def test_lab_models(
    lab: ParsedScenario, profile: HardwareProfile, model: Firmware, sent: int, timeouts: int
) -> None:
    bench = VirtualBench(profile, lab.requirements, Simulation(firmware=model))
    report = execute(lab, bench, IMAGE, sha256=SHA)
    assert report.status == "completed" and report.resets == 5
    assert report.transmissions == sent
    assert sum(s.status == "timeout" for s in report.steps) == timeouts
    if model == Firmware.FAKE:
        assert all(not s.reading.edges for s in report.steps if isinstance(s.reading, Trace))
    if model == Firmware.PARTIAL:
        assert [s.path for s in report.steps if s.status == "skipped"] == [
            "raise_again",
            "bad_high",
        ]


@pytest.mark.parametrize("delay", [500, 502])
def test_deadline_and_late_bytes(lab: ParsedScenario, profile: HardwareProfile, delay: int) -> None:
    bench = VirtualBench(profile, lab.requirements, Simulation(reply_end_ns=delay * MS))
    report = execute(lab, bench, IMAGE, sha256=SHA)
    assert report.status == "completed"
    assert report.transmissions == (14 if delay == 500 else 5)
    waits = [s for s in report.steps if s.operation == "uart.receive.wait"]
    for step in waits:
        reply = step.reading
        assert isinstance(reply, Reception)
        assert reply.deadline_ns == reply.end_ns
        if delay == 500:
            assert reply.status == "received" and step.late is None
        else:
            assert reply.status == "timeout" and reply.data == b""
            assert step.late and step.late.data.endswith(b"\r\n")
            assert step.late.byte_times_ns[-1] == reply.end_ns + 2 * MS


@pytest.mark.parametrize(
    ("simulation", "reason"),
    [
        (Simulation(lost_edges=frozenset({1})), "incomplete"),
        (Simulation(uart_capacity=2), "incomplete"),
        (Simulation(failure=Failure("probe", "flash")), "probe.flash"),
        (Simulation(failure=Failure("serial", "wait", 2)), "serial.wait"),
        (Simulation(failure=Failure("host_gpio", "read", 2)), "host_gpio.read"),
        (Simulation(failure=Failure("serial", "safe_state")), "serial.safe_state"),
    ],
)
def test_technical_failure_is_not_silence(
    lab: ParsedScenario, profile: HardwareProfile, simulation: Simulation, reason: str
) -> None:
    bench = VirtualBench(profile, lab.requirements, simulation)
    result = execute(lab, bench, IMAGE, sha256=SHA)
    assert result.status == "technical_error" and reason in str(result.error)
    assert not any(s.status == "timeout" for s in result.steps)
    assert bench.dut.in_reset
    if reason == "incomplete":
        assert any(s.reading and not s.reading.quality.complete for s in result.steps)
    if simulation.failure and simulation.failure.occurrence == 2:
        assert result.transmissions == 2
        assert result.observation("initialization", 1, "boot.reply")


@pytest.mark.parametrize("limit", ["900ms", "1000100us", "1100ms", "1300ms"])
def test_scenario_limit_during_startup_send_capture_and_wait(
    lab: ParsedScenario, profile: HardwareProfile, limit: str
) -> None:
    short = parse_scenario(lab.source.text.replace("timeout: 30s", "timeout: " + limit))
    bench = VirtualBench(profile, short.requirements, Simulation(firmware=Firmware.EMPTY))
    report = execute(short, bench, IMAGE, sha256=SHA)
    assert report.status == "limit_exceeded"
    assert report.end_ns == (1_000_100_000 if limit.endswith("us") else int(limit[:-2]) * MS)
    assert bench.dut.in_reset
    assert not any(s.status == "timeout" for s in report.steps)


def with_hooks(lab: ParsedScenario, policy: str) -> ParsedScenario:
    text = lab.source.text.replace("on_timeout: skip_test", "on_timeout: " + policy)
    text = text.replace(
        "\ntests:",
        """
setup: [{log: {message: "scenario open"}}]
teardown: [{log: {message: "scenario close"}}]
tests:""",
    )
    return parse_scenario(
        text.replace(
            "  - id: initialization",
            """  - id: initialization
    reset: before_iteration
    iterations: 2
    setup: [{log: {message: "test open"}}]
    before_each: [{log: {message: "before"}}]
    after_each: [{log: {message: "after"}}]
    teardown: [{log: {message: "test close"}}]""",
        )
    )


@pytest.mark.parametrize(
    ("policy", "iterations", "sent"),
    [
        ("continue", 2, 15),
        ("skip_iteration", 2, 15),
        ("skip_test", 1, 14),
        ("abort_scenario", 1, 1),
    ],
)
def test_timeout_policy_and_cleanup_order(
    lab: ParsedScenario, profile: HardwareProfile, policy: str, iterations: int, sent: int
) -> None:
    parsed = with_hooks(lab, policy)
    bench = VirtualBench(profile, parsed.requirements, Simulation(silent_commands=frozenset({1})))
    report = execute(parsed, bench, IMAGE, sha256=SHA)
    assert [s.detail for s in report.steps if s.operation == "log"] == [
        "scenario open",
        "test open",
        *(["before", "after"] * iterations),
        "test close",
        "scenario close",
    ]
    assert report.tests[0].iterations == iterations
    assert report.transmissions == sent
    assert bench.dut.in_reset
    if policy == "abort_scenario":
        assert report.status == "aborted" and report.resets == 1
        assert all(t.status == "skipped" for t in report.tests[1:])
    else:
        assert report.status == "completed" and report.resets == iterations + 4
    if iterations == 2:
        second = report.observation("initialization", 2, "boot.reply")
        assert isinstance(second, Reception) and second.status == "received"


def test_changed_yaml_drives_execution(lab: ParsedScenario, profile: HardwareProfile) -> None:
    parsed = parse_scenario(
        lab.source.text.replace('command: "STATUS"', 'command: "ON"', 1)
        .replace("offset: 100ms", "offset: 77ms")
        .replace("id: boot\n", "id: begin\n")
        .replace("boot.", "begin.")
    )
    bench = VirtualBench(profile, parsed.requirements)
    report = execute(parsed, bench, IMAGE, sha256=SHA)
    tx = report.observation("initialization", 1, "begin.tx")
    sample = report.observation("initialization", 1, "begin.sample")
    assert isinstance(tx, Transmission) and tx.data == b"ON\r\n"
    assert isinstance(sample, Level) and sample.value and sample.end_ns == tx.end_ns + 77 * MS


def test_unsupported_step_rejected_before_flash(
    lab: ParsedScenario, profile: HardwareProfile
) -> None:
    # The unsupported operation must be caught even in a branch never taken.
    parsed = parse_scenario(
        lab.source.text.replace(
            "tests:\n",
            """
teardown:
  - repeat:
      count: 2
      steps:
        - if:
            condition: {left: 1, operator: eq, right: 2}
            then:
              - uart.send: {interface: USART1, data: "OFF", timeout: 10ms}
tests:
""",
        )
    )
    bench = VirtualBench(profile, parsed.requirements)
    with pytest.raises(ValueError, match="Тайм-аут отправки"):
        execute(parsed, bench, IMAGE, sha256=SHA)
    assert not bench.dut.programmed


def test_cli_json(capsys: pytest.CaptureFixture[str]) -> None:
    args = ["run-virtual", str(LAB), "--profile", str(PROFILE), "--silent-command", "3"]
    assert main(args) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["virtual"] and data["transmissions"] == 13 and "grade" not in data
    assert data["tests"][1]["status"] == "skip_test"
    assert (
        next(s["reading"]["data_hex"] for s in data["steps"] if s["measurement"] == "first_off.tx")
        == "4f46460d0a"
    )
    assert main([*args, "--silent-command", "0"]) == 2
    assert capsys.readouterr().err


def test_late_lf_keeps_prefix_and_does_not_complete_the_next_line(
    lab: ParsedScenario, profile: HardwareProfile
) -> None:
    bench = VirtualBench(profile, lab.requirements, Simulation(reply_end_ns=500 * MS + 50_000))
    result = execute(lab, bench, IMAGE, sha256=SHA)
    assert result.status == "completed" and result.transmissions == 5
    for step in result.steps:
        if step.operation == "uart.receive.wait":
            rx = step.reading
            assert isinstance(rx, Reception) and rx.status == "timeout"
            assert rx.data.endswith(b"\r") and not rx.data.startswith(b"\n")
            assert step.late and step.late.data == b"\n"
            assert rx.byte_times_ns[-1] < rx.end_ns < step.late.byte_times_ns[0]


def test_bad_digest_prevents_all_tests(lab: ParsedScenario, profile: HardwareProfile) -> None:
    bench = VirtualBench(profile, lab.requirements)
    result = execute(lab, bench, IMAGE, sha256="0" * 64)
    assert result.status == "technical_error" and "SHA-256" in str(result.error)
    assert not bench.dut.programmed and bench.dut.in_reset
    assert result.operations == result.resets == result.transmissions == 0
    assert not result.tests


def test_default_timeout_policy_continues_current_test(
    lab: ParsedScenario, profile: HardwareProfile
) -> None:
    parsed = parse_scenario(lab.source.text.replace("on_timeout: skip_test", ""))
    bench = VirtualBench(profile, parsed.requirements, Simulation(silent_commands=frozenset({2})))
    result = execute(parsed, bench, IMAGE, sha256=SHA)
    assert result.status == "completed" and result.transmissions == 14
    reply = result.observation("switching", 1, "first_on.reply")
    after = result.observation("switching", 1, "first_off.trace")
    assert isinstance(reply, Reception) and reply.status == "timeout"
    assert isinstance(after, Trace) and after.initial and after.start_ns == reply.end_ns


LOOPS = EXAMPLES / "scenarios/loop_control.yaml"


def test_repeat_measurements_and_conditions(profile: HardwareProfile) -> None:
    parsed = load_scenario(LOOPS)
    bench = VirtualBench(profile, parsed.requirements)
    report = execute(parsed, bench, IMAGE, sha256=SHA)
    assert report.status == "completed"
    assert report.operations == parsed.operations == 20
    assert report.transmissions == report.resets == 2
    first = report.observation("startup", 1, "poll[1].status.reply")
    second = report.observation("startup", 1, "poll[2].status.reply")
    assert isinstance(first, Reception) and isinstance(second, Reception)
    assert first.data == second.data == b"OFF\r\n"
    assert first.end_ns + 100 * MS == second.start_ns
    assert [s.detail for s in report.steps if s.operation == "if"] == ["then", "then", "else"]
    assert [s.detail for s in report.steps if s.operation == "log"] == ["Сбор завершён", "LOW"]
    assert bench.dut.in_reset


@pytest.mark.parametrize("policy", ["skip_iteration", "skip_test", "abort_scenario"])
def test_loop_exit_and_missing_dependency(profile: HardwareProfile, policy: str) -> None:
    text = LOOPS.read_text(encoding="utf-8").replace(
        "on_timeout: skip_test", "on_timeout: " + policy
    )
    text = text.replace("  - id: startup", "  - id: startup\n    iterations: 2")
    text = text.replace("max_operations: 20", "max_operations: 37")
    parsed = parse_scenario(text)
    bench = VirtualBench(profile, parsed.requirements, Simulation(silent_commands=frozenset({1})))
    report = execute(parsed, bench, IMAGE, sha256=SHA)
    assert report.status == ("aborted" if policy == "abort_scenario" else "completed")
    assert report.steps[0].status == "interrupted" and report.steps[0].detail == policy
    retry = policy == "skip_iteration"
    assert report.transmissions == (3 if retry else 1)
    assert report.tests[0].iterations == (2 if retry else 1)
    assert report.tests[1].status == ("completed" if retry else "skipped")
    assert report.resets == (2 if retry else 1)
    assert [s.detail for s in report.steps if s.phase == "after_each"] == ["Сбор завершён"] * (
        2 if retry else 1
    )
    assert bench.dut.in_reset


def test_skip_when_false_and_abort_inside_branch(profile: HardwareProfile) -> None:
    source = LOOPS.read_text(encoding="utf-8")
    parsed = parse_scenario(source.replace("right: false", "right: true"))
    report = execute(parsed, VirtualBench(profile, parsed.requirements), IMAGE, sha256=SHA)
    assert report.status == "completed" and report.resets == 1
    assert report.tests[1].status == "skipped" and report.operations == 17
    parsed = parse_scenario(source.replace("right: 0.1s", "right: 0.11s"))
    report = execute(parsed, VirtualBench(profile, parsed.requirements), IMAGE, sha256=SHA)
    assert report.status == "aborted" and report.transmissions == 1
    assert report.tests[1].status == "skipped"
    assert report.steps[-1].detail == "Сбор завершён"


def test_loop_static_and_runtime_limits(profile: HardwareProfile) -> None:
    text = LOOPS.read_text(encoding="utf-8")
    with pytest.raises(ScenarioError, match="operation_limit"):
        parse_scenario(text.replace("max_operations: 20", "max_operations: 19"))
    parsed = parse_scenario(text.replace("timeout: 5s", "timeout: 1150ms"))
    bench = VirtualBench(profile, parsed.requirements)
    report = execute(parsed, bench, IMAGE, sha256=SHA)
    assert report.status == "limit_exceeded" and report.end_ns == 1150 * MS
    assert report.steps[0].status == "failed" and report.transmissions == 2
    assert bench.dut.in_reset
