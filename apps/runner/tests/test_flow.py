"""L1 control-flow preflight and runtime boundaries, with real K2/K3 value objects."""

import json
from hashlib import sha256
from pathlib import Path

import pytest

from crat_contracts.api import Assignment
from crat_contracts.hardware import HardwareProfile
from crat_contracts.measurements import ResultManifest
from crat_contracts.runs import TestOrigin as StaffOrigin
from crat_runner.bench import VirtualBench
from crat_runner.bundle import pack_journal
from crat_runner.demo import samples
from crat_runner.execution import execute
from crat_runner.instruments import Reception, Transmission
from crat_runner.report import RunReport
from crat_runner.resources import RunFiles
from crat_runner.simulation import Firmware, Simulation
from crat_runner.steps import Scope
from crat_scenario import ScenarioError, parse_scenario
from crat_scenario.check_hardware import read_document
from crat_scenario.hardware import get_platform

ROOT = Path(__file__).resolve().parents[3] / "examples"
PROFILE = ROOT / "profiles/bluepill_basic.yaml"
BOARD = read_document(PROFILE, HardwareProfile)
IMAGE = samples(get_platform("stm32f103c8t6"))[Firmware.REFERENCE]
DIGEST = sha256(IMAGE).hexdigest()
JOB = Assignment.model_validate(
    json.loads((ROOT / "contracts/runner.json").read_bytes())["assignment"]
)
HEADER = """
schema_version: "1.0"
kind: scenario
metadata: {id: flow, name: Control}
target: {platform: stm32f103c8t6}
limits: {timeout: 1s, max_operations: 200}
interfaces:
  USART1: {baudrate: 115200, data_bits: 8, parity: none, stop_bits: 1}
"""


def run(body: str, timeout: str = "1s", *, capacity: int = 4096) -> RunReport:
    lab = parse_scenario(HEADER.replace("timeout: 1s", "timeout: " + timeout) + body)
    bench = VirtualBench(BOARD, lab.requirements, Simulation(startup_ns=0, uart_capacity=capacity))
    report = execute(lab, bench, IMAGE, sha256=DIGEST)
    assert report.operations <= lab.operations and bench.dut.in_reset
    return report


@pytest.mark.parametrize(
    ("phase", "exit_step"),
    [
        ("scenario.setup", "skip_test: {reason: invalid}"),
        ("scenario.teardown", "skip_iteration: {reason: invalid}"),
        ("test.setup", "skip_iteration: {reason: invalid}"),
        (
            "test.teardown",
            "uart.send: {interface: USART1, data: X, timeout: 1ns}, on_timeout: skip_iteration",
        ),
    ],
)
def test_wrong_exit_scope_is_rejected_before_test_assignment_preparation(
    phase: str, exit_step: str
) -> None:
    scope, hook = phase.split(".")
    call = hook + ": [{call: {sequence: outer}}]"
    text = (
        HEADER
        + """
sequences:
  inner:
    steps: [{EXIT}]
  outer:
    steps:
      - repeat:
          count: 2
          steps:
            - if:
                condition: {left: 0, operator: eq, right: 1}
                then: [{call: {sequence: inner}}]
tests:
  - id: run
    name: run
    steps: [{call: {sequence: outer}}]
""".replace("EXIT", exit_step)
    )
    text += ("    " if scope == "test" else "") + call + "\n"
    lab = parse_scenario(text)
    bench = VirtualBench(BOARD, lab.requirements)
    with pytest.raises(ScenarioError, match="exit_scope") as error:
        execute(lab, bench, IMAGE, sha256=DIGEST)
    assert not bench.dut.programmed
    assert "inner.steps" in error.value.path
    job = JOB.model_copy(
        update={
            "firmware": JOB.firmware.model_copy(
                update={"sha256": DIGEST, "size_bytes": len(IMAGE)}
            ),
            "scenario": JOB.scenario.model_copy(
                update={"sha256": sha256(text.encode()).hexdigest()}
            ),
            "run": JOB.run.model_copy(
                update={"origin": StaffOrigin(type="TEST", request_id=JOB.run.id)}
            ),
        }
    )
    with pytest.raises(ScenarioError, match="exit_scope"):
        RunFiles(text.encode(), PROFILE.read_bytes(), IMAGE).prepare(
            job, 1_000_000, protocol_version="1.1"
        )


def test_nested_parameter_types_and_last_loop_binding() -> None:
    result = run("""
variables: {packet: {hex: "41 00 42"}, duration: 0.1ms}
sequences:
  inner:
    parameters: {data: bytes, period: duration, count: number, active: boolean}
    steps:
      - if:
          condition:
            all:
              - "${params.active}"
              - {left: "${params.count}", operator: eq, right: 2.0}
              - {left: "${params.period}", operator: eq, right: 100us}
          then:
            - uart.send: {interface: USART1, data: "${params.data}"}
              id: tx
          else:
            - abort_scenario: {reason: wrong}
      - gpio.read: {pin: PA5, save_as: level}
  outer:
    parameters: {payload: bytes, count: integer}
    steps:
      - call:
          sequence: inner
          args:
            data: "${params.payload}"
            period: "${scenario.duration}"
            count: "${params.count}"
            active: true
        id: child
tests:
  - id: run
    name: run
    variables: {n: 2}
    steps:
      - repeat:
          count: 2
          steps:
            - call: {sequence: outer, args: {payload: "${scenario.packet}", count: "${test.n}"}}
              id: send
        id: loop
      - if:
          condition: "${iteration.send.child.level}"
          then: [{abort_scenario: {reason: unexpected}}]
  - id: follow
    name: follow
    when: {left: "${results.run.send.child.level}", operator: eq, right: false}
    steps: [{log: {message: done}}]
""")
    assert result.status == "completed" and result.transmissions == 2
    for index in (1, 2):
        tx = result.observation("run", 1, f"loop[{index}].send.child.tx")
        assert isinstance(tx, Transmission) and tx.data == b"A\0B"
    assert result.steps[-1].detail == "done"


def test_call_does_not_guarantee_a_conditional_observation() -> None:
    text = (
        HEADER
        + """
sequences:
  maybe:
    steps:
      - if:
          condition: {left: 1, operator: eq, right: 0}
          then: [{gpio.read: {pin: PA5, save_as: level}}]
tests:
  - id: run
    name: run
    steps:
      - call: {sequence: maybe}
        id: check
      - log: {message: "${iteration.check.level}"}
"""
    )
    parsed = parse_scenario(text)
    with pytest.raises(ScenarioError, match="unknown_reference"):
        parsed.check_execution()
    both = text.replace(
        "tests:", "          else: [{gpio.read: {pin: PA5, save_as: level}}]\ntests:"
    )
    assert run(both.removeprefix(HEADER)).status == "completed"


def test_anonymous_nested_calls_and_sends_have_unique_journal_addresses() -> None:
    report = run("""
sequences:
  read:
    steps: [{gpio.read: {pin: PA5, save_as: pin}}]
tests:
  - id: run
    name: run
    before_each: [{uart.send: {interface: USART1, data: A}}, {call: {sequence: read}}]
    steps:
      - uart.send: {interface: USART1, data: B}
      - if:
          condition: {left: 1, operator: eq, right: 1}
          then: [{uart.send: {interface: USART1, data: C}}, {call: {sequence: read}}]
    after_each: [{uart.send: {interface: USART1, data: D}}, {call: {sequence: read}}]
""")
    assert report.status == "completed" and report.transmissions == 4
    bundle = pack_journal(report, JOB.run.id, JOB.profile)
    manifest = ResultManifest.model_validate_json(bundle.manifest)
    addresses = [m.root.measurement for m in manifest.measurements]
    assert addresses[0] == "@0" and len(set(addresses)) == 7


@pytest.mark.parametrize("exit_step", ["skip_iteration", "skip_test", "abort_scenario"])
def test_nested_early_exit_cleanup_precedence_and_limits(exit_step: str) -> None:
    report = run(
        """
sequences:
  stop:
    steps:
      - repeat:
          count: 7
          steps:
            - if:
                condition: {left: true, operator: eq, right: true}
                then: [{EXIT: {reason: done}}]
            - log: {message: unreachable}
tests:
  - id: run
    name: run
    iterations: 2
    before_each: [{call: {sequence: stop}}]
    steps: [{log: {message: unreachable}}]
    after_each: [{log: {message: after}}]
    teardown: [{log: {message: test}}]
teardown: [{log: {message: scenario}}]
""".replace("EXIT", exit_step)
    )
    n = 2 if exit_step == "skip_iteration" else 1
    assert report.tests[0].iterations == n
    assert report.operations == n * 5 + 2
    assert report.status == ("aborted" if exit_step == "abort_scenario" else "completed")
    assert [s.detail for s in report.steps if s.operation == "log" and s.status == "completed"] == [
        *(["after"] * n),
        "test",
        "scenario",
    ]
    assert len([s for s in report.steps if s.status == "skipped"]) == n


def test_global_deadline_keeps_complete_sent_bytes_and_prevents_next_reset() -> None:
    report = run(
        """
tests:
  - id: run
    name: run
    steps: [{uart.send: {interface: USART1, data: AB, timeout: 100us}, on_timeout: skip_test}]
    after_each: [{log: {message: unreachable}}]
""",
        "100us",
    )
    assert report.status == "limit_exceeded" and report.transmissions == 1
    assert len(report.steps) == 1 and report.steps[0].status == "failed"
    tx = report.steps[0].reading
    assert isinstance(tx, Transmission) and tx.data == b"A" and tx.end_ns == 86_806
    next_test = run(
        """
tests:
  - {id: a, name: a, steps: [{delay: {duration: 1ms}}]}
  - {id: b, name: b, steps: [{log: {message: unreachable}}]}
""",
        "1ms",
    )
    assert next_test.status == "limit_exceeded" and next_test.resets == 1


RX = r"""
tests:
  - id: run
    name: run
    steps:
      - uart.receive.start: {interface: USART1, until: "\r\n", handle: input}
      - uart.send: {interface: USART1, data: "ON\r\n"}
        id: tx
      - uart.receive.wait: {handle: input, deadline: {after: tx.end, offset: 10ms}, save_as: reply}
        on_timeout: skip_iteration
"""


def test_global_deadline_keeps_received_prefix_without_reporting_a_dut_timeout() -> None:
    report = run(RX, "5200us")
    assert report.status == "limit_exceeded" and report.steps[-1].status == "failed"
    prefix = report.observation("run", 1, "reply")
    assert isinstance(prefix, Reception) and prefix.data == b"OK"
    assert prefix.end_ns == 5_200_000


def test_overflow_in_late_drain_is_a_technical_failure() -> None:
    report = run(RX.replace("offset: 10ms", "offset: 1ns"), capacity=1)
    assert report.status == "technical_error"
    late = report.steps[-1].late
    assert late and not late.quality.complete and late.quality.lost_events == 3


def test_nested_string_expansion_is_bounded_before_join() -> None:
    result = run(
        """
variables: {blob: 'PAYLOAD'}
sequences:
  echo:
    parameters: {text: string}
    steps: [{log: {message: 'EXPAND'}}]
tests:
  - id: run
    name: run
    steps: [{call: {sequence: echo, args: {text: "${scenario.blob}"}}}]
""".replace("PAYLOAD", "x" * 32_769).replace("EXPAND", "${params.text}" * 32)
    )
    assert result.status == "limit_exceeded" and result.operations == 2
    assert "подстановки" in str(result.error)


def test_event_value_and_flag_survive_continued_timeout() -> None:
    report = run("""
tests:
  - id: run
    name: run
    steps:
      - wait_event: {pin: PA5, edge: rising, timeout: 1ms, save_as: evt}
        on_timeout: continue
      - if:
          condition: "${iteration.evt.received}"
          then: [{abort_scenario: {reason: unexpected}}]
          else: [{log: {message: "${iteration.evt}"}}]
""")
    assert report.status == "completed" and report.steps[0].status == "timeout"
    assert report.steps[-1].detail == "{'received': False}"


def test_message_budget_counts_utf8_across_steps(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("crat_runner.steps.MAX_RESULT", 3)
    report = run("""
tests:
  - id: run
    name: run
    steps: [{log: {message: я}}, {skip_test: {reason: я}}]
""")
    assert report.status == "limit_exceeded" and report.steps[-1].status == "failed"
    assert "лимит сообщений" in str(report.error)


def test_teardown_can_escalate_an_early_exit() -> None:
    report = run("""
tests:
  - id: run
    name: run
    iterations: 3
    steps: [{skip_iteration: {reason: next}}]
    after_each: [{skip_test: {reason: stop}}]
    teardown: [{abort_scenario: {reason: abort}}]
  - id: other
    name: other
    steps: [{log: {message: unreachable}}]
teardown: [{log: {message: done}}]
""")
    assert report.status == "aborted" and report.tests[0].iterations == 1
    assert report.tests[0].status == "abort_scenario"
    assert [step.detail for step in report.steps] == ["next", "stop", "abort", "done"]


def test_cancel_tries_every_handle_after_a_driver_failure() -> None:
    class Wave:
        def __init__(self) -> None:
            self.attempted = False

        def cancel(self) -> None:
            self.attempted = True
            raise ValueError("lost")

        def stop(self) -> None:
            raise AssertionError

    one, two, keep = Wave(), Wave(), Wave()
    scope = Scope({}, waves={"one": one, "two": two, "keep": keep})
    with pytest.raises(ValueError, match="lost"):
        scope.cancel(frozenset({"keep"}))
    assert one.attempted and two.attempted and not keep.attempted
    assert scope.waves == {"keep": keep}
