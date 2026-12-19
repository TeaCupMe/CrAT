import json
from pathlib import Path
from typing import Any

import pytest

from crat_contracts.hardware import CaptureNeed, HardwareProfile
from crat_contracts.scenario import CallStep, Scenario
from crat_scenario.check_hardware import read_document
from crat_scenario.cli import main
from crat_scenario.parser import load_scenario, parse_scenario
from crat_scenario.source import MAX_BYTES, ScenarioError

EXAMPLES = Path(__file__).resolve().parents[3] / "examples"
LAB = EXAMPLES / "scenarios/uart_gpio_control.yaml"
PROFILE = EXAMPLES / "profiles/bluepill_basic.yaml"
BASE = (EXAMPLES / "scenarios/gpio_baseline.yaml").read_text("utf8")
EVENTS = (EXAMPLES / "scenarios/gpio_events.yaml").read_text("utf8")


def document(*steps: dict[str, Any], **fields: Any) -> str:
    data = json.loads(
        load_scenario(EXAMPLES / "scenarios/gpio_baseline.yaml").model.model_dump_json(
            exclude_unset=True
        )
    )
    data.pop("metrics")
    data["tests"][0]["steps"] = steps
    return json.dumps(data | fields, ensure_ascii=False, indent=2)


def test_source_coordinates_and_round_trip(tmp_path: Path) -> None:
    path = tmp_path / "тест.yaml"
    original = "# Тест редактора\r\n" + EVENTS.replace("\n", "\r\n")
    path.write_bytes(original.encode())
    result = load_scenario(path)
    assert result.source.text == original
    pos = result.source.values[("tests", 0, "steps", 0, "wait_event", "timeout")]
    assert original.splitlines()[pos.line - 1][pos.column - 1 :].startswith('"$')
    assert result.metric_order == ("received", "fraction")
    assert result.operations == 9
    wire = result.model.model_dump_json(exclude_none=True)
    assert '"else":' in wire and '"wait_event":' in wire
    assert Scenario.model_validate_json(wire) == result.model


def test_first_lab() -> None:
    lab = load_scenario(LAB)
    assert len(lab.model.tests) == 5
    assert sum(isinstance(s, CallStep) for t in lab.model.tests for s in t.steps) == 14
    assert lab.operations == 140 and len(lab.metric_order) == 28
    assert lab.model.sequences["exchange"].steps[3].operation == "uart.send"
    assert len(lab.check_profile(read_document(PROFILE, HardwareProfile))) == 5


@pytest.mark.parametrize(
    ("filename", "code", "path", "line", "column"),
    [
        ("missing-unit", "duration", "limits.timeout", 6, 19),
        ("recursive-call", "recursion", "sequences.loop.steps[0].call.sequence", 10, 26),
    ],
)
def test_examples_diagnostics(filename: str, code: str, path: str, line: int, column: int) -> None:
    with pytest.raises(ScenarioError) as error:
        load_scenario(EXAMPLES / f"invalid/{filename}.yaml")
    e = error.value
    assert (e.code, e.path, e.line, e.column) == (code, path, line, column)
    assert f"{filename}.yaml:{line}:{column}" in str(e)


@pytest.mark.parametrize(
    ("text", "code"),
    [
        (BASE + "kind: scenario\n", "duplicate_key"),
        (BASE + "---\nkind: scenario\n", "yaml"),
        (BASE + "broken: [\n", "yaml"),
        (BASE + "variables: &a [*a]\n", "yaml"),
        (BASE + "variables: !!python/object:danger {}", "yaml_tag"),
        (BASE.replace("timeout: 5s", "timeout: 5s, timeout: 1s"), "duplicate_key"),
        (BASE.replace("timeout: 5s", "timeout: 301s"), "timeout_limit"),
        (BASE.replace("timeout: 5s", "timeout: 0s"), "range"),
        (BASE.replace("gpio.read", "gpio.fake"), "operation"),
        (BASE.replace("gpio.read:", "reset: {}\n        gpio.read:"), "operation"),
        (BASE.replace("pin: PA5", "pin: PA5, extra: 1"), "extra_forbidden"),
        (BASE.replace("pin: PA5", "pin: PA14"), "reserved_pin"),
        (BASE.replace("pin: PA5", "pin: BCM27"), "unknown_pin"),
        (BASE.replace("measurement: initial", "measurement: missing"), "unknown_measurement"),
        (BASE.replace("iterations: 1", "iterations: true"), "int_type"),
        (BASE.replace("iterations: 1", "iterations: 10001"), "less_than_equal"),
        (BASE.replace("max_operations: 20", "max_operations: 100001"), "less_than_equal"),
        (BASE.replace('schema_version: "1.0"', "schema_version: 1.0"), "literal_error"),
        (EVENTS.replace("scenario.window", "metrics.received"), "unknown_reference"),
        (EVENTS.replace("window: 250ms", "window: 250Hz"), "type"),
        (EVENTS.replace("right: true", "right: 3ms"), "dimension"),
        (EVENTS.replace("metric: received", "metric: fraction"), "metric_cycle"),
        (EVENTS.replace("metric: received", "metric: unknown"), "unknown_metric"),
        (EVENTS.replace("missing: error", ""), "missing_policy"),
    ],
)
def test_invalid_scenario(text: str, code: str) -> None:
    with pytest.raises(ScenarioError) as error:
        parse_scenario(text, "draft.yaml")
    assert error.value.code == code, str(error.value)
    assert error.value.filename == "draft.yaml"
    assert error.value.line > 1 or code == "literal_error"


@pytest.mark.parametrize(
    ("old", "new", "code"),
    [
        ("sequence: exchange", "sequence: unknown", "unknown_sequence"),
        ('command: "STATUS"', "command: true", "type"),
        ('command: "STATUS"', 'other: "STATUS"', "arguments"),
        ("params.command", "params.unknown", "unknown_reference"),
        ("after: tx.end", "after: future.end", "unknown_event"),
        ("offset: 100ms", "offset: 100", "duration"),
        ("handle: capture", "handle: rx", "duplicate_handle"),
        ("handle: rx\n          deadline", "handle: ghost\n          deadline", "invalid_handle"),
        ("id: first_off", "id: first_on", "duplicate_step"),
        ("id: status\n", "id: switching\n", "duplicate_test"),
        ("sample: boot.sample", "sample: fake.sample", "unknown_measurement"),
        ("sample: first_on.sample", "sample: first_off.sample", "metric_call"),
        ("pin: PA5, sample: boot", "pin: PA6, sample: boot", "metric_pin"),
        ("measurement: boot.reply", "measurement: boot.trace", "metric_type"),
        ("max_operations: 1000", "max_operations: 139", "operation_limit"),
    ],
)
def test_invalid_lab(old: str, new: str, code: str) -> None:
    original = LAB.read_text("utf8")
    assert old in original
    with pytest.raises(ScenarioError) as error:
        parse_scenario(original.replace(old, new, 1))
    assert error.value.code == code, str(error.value)


def test_input_limits_and_encoding(tmp_path: Path) -> None:
    with pytest.raises(ScenarioError, match="size_limit"):
        parse_scenario("я" * (MAX_BYTES // 2 + 1))
    path = tmp_path / "bad.yaml"
    path.write_bytes(b"abc\n\xff")
    with pytest.raises(ScenarioError, match="bad.yaml:2:1"):
        load_scenario(path)


def test_condition_field_location() -> None:
    with pytest.raises(ScenarioError) as error:
        parse_scenario(EVENTS.replace("operator: eq", "operator: invalid"))
    assert error.value.path == "tests[0].steps[1].if.condition.operator"


def test_pulse_and_pwm_conflict_only_while_running() -> None:
    start = {
        "pwm.start": {
            "handle": "wave",
            "pin": "PA0",
            "frequency": "10kHz",
            "duty_cycle": "50%",
            "tolerance": "1us",
        }
    }
    stop = {"pwm.stop": {"handle": "wave"}}
    pulse = {"pulse": {"pin": "PA0", "duration": "2ms", "tolerance": "10us"}}
    parsed = parse_scenario(document(start, stop, pulse))
    assert {n.capability for n in parsed.requirements.requirements} == {
        "pwm_generation",
        "pulse_generation",
    }
    with pytest.raises(ScenarioError, match="resource_conflict"):
        parse_scenario(document(start, pulse, stop))


def test_explicit_constraint_cannot_weaken_inferred_needs() -> None:
    text = BASE + "requirements: [{capability: digital_input, pins: [PA5], instrument: absent}]"
    parsed = parse_scenario(text)
    with pytest.raises(ScenarioError, match="unknown_instrument") as error:
        parsed.check_profile(read_document(PROFILE, HardwareProfile))
    assert error.value.path == "requirements[0].pins[0]"


def test_recursion_and_depth() -> None:
    def call(name: str) -> dict[str, Any]:
        return {"call": {"sequence": name}}

    seq = {"a": {"steps": [call("b")]}, "b": {"steps": [call("a")]}}
    with pytest.raises(ScenarioError, match="a → b → a"):
        parse_scenario(document({"reset": {}}, sequences=seq))
    chain = {f"s{i}": {"steps": [call(f"s{i + 1}")]} for i in range(8)}
    chain["s8"] = {"steps": [{"reset": {}}]}
    with pytest.raises(ScenarioError, match="call_depth"):
        parse_scenario(document(call("s0"), sequences=chain))


def test_bound_and_needs_include_both_branches() -> None:
    branch = {
        "if": {
            "condition": {"left": True, "operator": "eq", "right": True},
            "then": [{"gpio.read": {"pin": "PA5", "save_as": "x"}}],
            "else": [
                {"gpio.write": {"pin": "PA0", "value": False}},
                {"delay": {"duration": "1ms"}},
            ],
        }
    }
    text = document(
        {"repeat": {"count": 3, "steps": [branch]}},
        setup=[{"reset": {}}],
        teardown=[{"log": {"message": "end"}}],
    )
    parsed = parse_scenario(text)
    assert parsed.operations == 12
    assert [n.capability for n in parsed.requirements.requirements] == [
        "digital_input",
        "digital_output",
    ]
    with pytest.raises(ScenarioError, match="operation_limit"):
        parse_scenario(text.replace('"count": 3', '"count": 9000000'))


def test_handle_points_to_opening_step() -> None:
    bad = document({"gpio.capture.start": {"pins": ["PA4"], "handle": "active"}})
    with pytest.raises(ScenarioError, match="open_handle") as error:
        parse_scenario(bad)
    assert error.value.path == "tests[0].steps[0].gpio.capture.start.handle"


def test_other_examples() -> None:
    profile = read_document(PROFILE, HardwareProfile)
    for name in ("input_response", "paired_outputs", "pwm_output"):
        doc = load_scenario(EXAMPLES / f"proposals/{name}.yaml")
        capture = doc.requirements.requirements[-1]
        assert isinstance(capture, CaptureNeed) and capture.min_sample_rate_hz == 1000000
        with pytest.raises(ScenarioError, match="unsupported_mode") as error:
            doc.check_profile(profile)
        assert error.value.path.endswith("gpio.capture.start.pins")
    packet = load_scenario(EXAMPLES / "proposals/uart_packet.yaml")
    assert packet.check_profile(profile)[-1].endpoint == "USART1"


def test_cli(capsys: pytest.CaptureFixture[str]) -> None:
    assert main([str(LAB), "--profile", str(PROFILE), "--emit", "requirements"]) == 0
    assert json.loads(capsys.readouterr().out)["requirements"][0]["interface"] == "USART1"
    assert main([str(EXAMPLES / "invalid/missing-unit.yaml")]) == 1
    assert "missing-unit.yaml:6:19" in capsys.readouterr().err


def test_repeated_test_preserves_active_handles_between_iterations() -> None:
    setup = [{"gpio.capture.start": {"pins": ["PA5"], "handle": "cap"}}]
    steps = [{"gpio.capture.stop": {"handle": "cap", "save_as": "trace"}}]
    single = {"id": "capture", "name": "Test", "setup": setup, "steps": steps}
    parse_scenario(document(tests=[single]))
    with pytest.raises(ScenarioError, match="iteration_handles"):
        parse_scenario(document(tests=[single | {"iterations": 2}]))


def test_pending_capture_conflicts_with_wait_and_uart_flush_with_receive() -> None:
    with pytest.raises(ScenarioError, match="resource_conflict"):
        parse_scenario(
            document(
                {"gpio.capture.start": {"pins": ["PA5"], "handle": "cap"}},
                {
                    "wait_event": {
                        "pin": "PA5",
                        "edge": "both",
                        "timeout": "1ms",
                        "save_as": "event",
                    }
                },
                {"gpio.capture.stop": {"handle": "cap", "save_as": "trace"}},
            )
        )
    packet = (EXAMPLES / "proposals/uart_packet.yaml").read_text("utf8")
    with pytest.raises(ScenarioError, match="resource_conflict"):
        parse_scenario(
            packet.replace(
                "      - uart.send:", "      - uart.flush: {interface: USART1}\n      - uart.send:"
            )
        )


@pytest.mark.parametrize("value", [{"hex": 41}, {"hex": "f"}, {"hex": "12 34", "extra": True}])
def test_invalid_byte_parameter_fails_before_send(value: dict[str, Any]) -> None:
    with pytest.raises(ScenarioError, match="invalid_hex"):
        parse_scenario(
            document(
                {"uart.send": {"interface": "USART1", "data": "${scenario.packet}"}},
                interfaces={
                    "USART1": {"baudrate": 115200, "data_bits": 8, "parity": "none", "stop_bits": 1}
                },
                variables={"packet": value},
            )
        )


def test_empty_uart_parameter_is_rejected_at_use() -> None:
    text = (EXAMPLES / "proposals/uart_packet.yaml").read_text("utf8")
    text += '\nvariables: {empty: ""}'
    for token, replacement in [
        ("length: 4", 'until: "${scenario.empty}"'),
        ('"READ\\r\\n"', '"${scenario.empty}"'),
    ]:
        with pytest.raises(ScenarioError, match="empty_uart"):
            parse_scenario(text.replace(token, replacement))
