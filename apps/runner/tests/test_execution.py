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
from crat_scenario.hardware import HardwareError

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


def test_skipped_send_with_timeout(lab: ParsedScenario, profile: HardwareProfile) -> None:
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
    report = execute(parsed, bench, IMAGE, sha256=SHA)
    assert report.status == "completed" and report.transmissions == 14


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


def test_gpio_write_mirror_and_cleanup(profile: HardwareProfile) -> None:
    parsed = parse_scenario("""
schema_version: "1.0"
kind: scenario
metadata: {id: mirror, name: Проверка входов}
target: {platform: stm32f103c8t6}
limits: {timeout: 5s, max_operations: 20}
defaults: {reset: before_test, startup_delay: 1s}
variables: {level: true}
tests:
  - id: mirror
    name: Зеркало
    steps:
      - gpio.write: {pin: PA0, value: "${scenario.level}"}
      - gpio.read: {pin: PA4, save_as: high}
      - gpio.write: {pin: PA0, value: false}
      - gpio.read: {pin: PA4, save_as: low}
""")
    bench = VirtualBench(profile, parsed.requirements, Simulation(firmware=Firmware.SELFTEST))
    report = execute(parsed, bench, IMAGE, sha256=SHA)
    assert report.status == "completed"
    assert [s.detail for s in report.steps if s.operation == "gpio.write"] == ["HIGH", "LOW"]
    high = report.observation("mirror", 1, "high")
    low = report.observation("mirror", 1, "low")
    assert isinstance(high, Level) and high.value and isinstance(low, Level) and not low.value
    assert not bench.dut.inputs


def test_gpio_event_absent_is_observed(profile: HardwareProfile) -> None:
    parsed = load_scenario(EXAMPLES / "scenarios/gpio_events.yaml")
    report = execute(parsed, VirtualBench(profile, parsed.requirements), IMAGE, sha256=SHA)
    assert report.status == "completed"
    waits = [s for s in report.steps if s.operation == "wait_event"]
    assert len(waits) == 3
    for step in waits:
        assert step.status == "timeout" and step.received is False
        assert step.end_ns - step.start_ns == 250 * MS
    assert [s.detail for s in report.steps if s.operation == "if"] == ["else"] * 3


@pytest.mark.parametrize("edge", ["both", "rising", "falling"])
def test_gpio_deadline_direction_and_loss(profile: HardwareProfile, edge: str) -> None:
    parsed = parse_scenario(f"""
schema_version: "1.0"
kind: scenario
metadata: {{id: edge, name: Граница окна}}
target: {{platform: stm32f103c8t6}}
limits: {{timeout: 5s, max_operations: 20}}
defaults: {{reset: before_test, startup_delay: 1s}}
interfaces:
  USART1: {{baudrate: 115200, data_bits: 8, parity: none, stop_bits: 1}}
tests:
  - id: edge
    name: Граница
    steps:
      - uart.send: {{interface: USART1, data: "ON\\r\\n"}}
      - wait_event: {{pin: PA5, edge: {edge}, timeout: 2ms, save_as: event}}
        on_timeout: skip_test
      - log: {{message: OK}}
""")
    bench = VirtualBench(profile, parsed.requirements)
    report = execute(parsed, bench, IMAGE, sha256=SHA)
    assert report.status == "completed"
    step = report.steps[1]
    assert isinstance(step.reading, Trace) and len(step.reading.edges) == 1
    assert step.received is (edge != "falling")
    assert report.tests[0].status == ("skip_test" if edge == "falling" else "completed")
    lost = VirtualBench(profile, parsed.requirements, Simulation(lost_edges=frozenset({1})))
    failure = execute(parsed, lost, IMAGE, sha256=SHA)
    assert failure.status == "technical_error" and failure.steps[1].received is None


def test_gpio_deadline_exhausted(profile: HardwareProfile) -> None:
    source = (EXAMPLES / "scenarios/gpio_events.yaml").read_text(encoding="utf-8")
    parsed = parse_scenario(source.replace("10s", "1100ms"))
    report = execute(parsed, VirtualBench(profile, parsed.requirements), IMAGE, sha256=SHA)
    assert report.status == "limit_exceeded" and report.steps[0].received is None


UART_MODE = "interface: USART1, baudrate: 115200, data_bits: 8, parity: none, stop_bits: 1"


def test_uart_configure_in_sequence_and_failure_cleanup(profile: HardwareProfile) -> None:
    source = LOOPS.read_text(encoding="utf-8").replace("max_operations: 20", "max_operations: 22")
    parsed = parse_scenario(
        source.replace(
            "      - uart.flush:",
            "      - uart.configure: {" + UART_MODE + "}\n      - uart.flush:",
        )
    )
    report = execute(parsed, VirtualBench(profile, parsed.requirements), IMAGE, sha256=SHA)
    assert report.status == "completed" and report.transmissions == 2
    configured = [s for s in report.steps if s.operation == "uart.configure"]
    assert len(configured) == 2
    assert all(s.endpoint == "USART1" and s.detail == "115200 8N1" for s in configured)

    # The first configure happens at bench entry. Fail at the second call to the sequence.
    failure = Simulation(failure=Failure("serial", "configure", 3))
    bench = VirtualBench(profile, parsed.requirements, failure)
    failed = execute(parsed, bench, IMAGE, sha256=SHA)
    assert failed.status == "technical_error" and failed.transmissions == 1
    assert "serial.configure" in str(failed.error) and bench.dut.in_reset


def test_uart_configure_rejects_active_reader_and_conflicting_mode(
    profile: HardwareProfile,
) -> None:
    source = LOOPS.read_text(encoding="utf-8").replace("max_operations: 20", "max_operations: 22")
    with pytest.raises(ScenarioError, match="resource_conflict"):
        parse_scenario(
            source.replace(
                "      - uart.send:",
                "      - uart.configure: {" + UART_MODE + "}\n      - uart.send:",
            )
        )
    wrong = UART_MODE.replace("115200", "9600")
    parsed = parse_scenario(
        source.replace(
            "      - uart.flush:", "      - uart.configure: {" + wrong + "}\n      - uart.flush:"
        )
    )
    with pytest.raises(HardwareError, match="resource_conflict"):
        VirtualBench(profile, parsed.requirements)


@pytest.mark.parametrize("detected", ["stm32f103c8t6", "unknown"])
def test_f411_unexpected_target_prevents_flash(
    detected: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    lab = load_scenario(EXAMPLES / "scenarios/uart_gpio_control_f411.yaml")
    profile = read_document(EXAMPLES / "profiles/blackpill_basic.yaml", HardwareProfile)
    bench = VirtualBench(profile, lab.requirements)
    monkeypatch.setattr(bench.programmer, "identify_target", lambda: detected)
    report = execute(lab, bench, IMAGE, sha256=SHA)
    assert report.status == "technical_error" and "platform_mismatch" in str(report.error)
    assert not bench.dut.programmed and not report.steps


def test_f411_cli_identifies_target_and_rejects_f103_profile(
    capsys: pytest.CaptureFixture[str],
) -> None:
    scenario = str(EXAMPLES / "scenarios/uart_gpio_control_f411.yaml")
    profile = str(EXAMPLES / "profiles/blackpill_basic.yaml")
    assert main(["run-virtual", scenario, "--profile", profile]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["platform"] == "stm32f411ceu6"
    assert report["profile"] == "blackpill_basic" and report["profile_version"] == 1
    assert report["operations"] == 140 and report["transmissions"] == 14
    for path, incompatible in [(scenario, str(PROFILE)), (str(LAB), profile)]:
        assert main(["run-virtual", path, "--profile", incompatible]) == 2
        captured = capsys.readouterr()
        assert not captured.out and "platform_mismatch" in captured.err


@pytest.mark.parametrize("policy", ["continue", "skip_iteration", "skip_test", "abort_scenario"])
def test_tx_deadlines_and_partial_output(profile: HardwareProfile, policy: str) -> None:
    text = """
schema_version: "1.0"
kind: scenario
metadata: {id: example, name: Deadline}
target: {platform: stm32f103c8t6}
limits: {timeout: 3s, max_operations: 10}
defaults: {startup_delay: 1s}
interfaces:
  USART1: {baudrate: 115200, data_bits: 8, parity: none, stop_bits: 1}
variables: {limit: 173612ns}
tests:
  - id: run
    name: TX
    steps:
      - uart.send: {interface: USART1, data: "ON", timeout: "${scenario.limit}"}
        on_timeout: POLICY
        id: tx
      - log: {message: reached}
    after_each:
      - log: {message: cleanup}
""".replace("POLICY", policy)
    for delay, expected in ((173612, b"ON"), (173611, b"O"), (1, b"")):
        scenario = parse_scenario(text.replace("173612ns", f"{delay}ns"))
        bench = VirtualBench(profile, scenario.requirements)
        result = execute(scenario, bench, IMAGE, sha256=SHA)
        send, following, cleanup = result.steps
        assert send.status == ("completed" if expected == b"ON" else "timeout")
        assert isinstance(send.reading, Transmission) and send.reading.data == expected
        assert send.end_ns - send.start_ns == delay
        assert (following.status == "completed") == (expected == b"ON" or policy == "continue")
        assert cleanup.detail == "cleanup"
    scenario = parse_scenario(text.replace("173612ns", "1ns"))
    failed = VirtualBench(
        profile, scenario.requirements, Simulation(failure=Failure("serial", "send_timeout"))
    )
    result = execute(scenario, failed, IMAGE, sha256=SHA)
    assert result.status == "technical_error" and result.steps[0].status == "failed"
