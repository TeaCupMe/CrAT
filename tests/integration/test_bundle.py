"""E2 -> K3 -> K2 blocks -> K3 -> E3 -> E4, without sharing a runner journal."""

import json
from datetime import timedelta
from hashlib import sha256
from pathlib import Path
from struct import pack
from uuid import UUID, uuid4

import pytest

from crat_contracts import api
from crat_contracts.attempts import GradeScale
from crat_contracts.bundle import (
    Bundle,
    JournalIndex,
    JournalIndexV11,
    journal_id,
    requires_phase_journal,
)
from crat_contracts.hardware import HardwareProfile
from crat_contracts.measurements import ResultManifest
from crat_contracts.transfer import missing_blocks
from crat_runner.bench import VirtualBench
from crat_runner.bundle import pack_report
from crat_runner.execution import execute
from crat_runner.report import RunReport
from crat_runner.simulation import Firmware, Simulation
from crat_scenario import ParsedScenario, load_scenario, parse_scenario
from crat_scenario.check_hardware import parse_document
from crat_server.analysis import analyze
from crat_server.analysis.bundle import analyze_bundle, restore_report
from crat_server.grading import evaluate
from crat_server.rest import ApiProblem
from crat_server.runner_protocol import RunProtocol

ROOT = Path(__file__).resolve().parents[2] / "examples"
EXAMPLES = ROOT / "contracts"
EXAMPLE = json.loads((EXAMPLES / "runner.json").read_bytes())
JOB = api.Assignment.model_validate(EXAMPLE["assignment"])
LEASE = JOB.lease.lease_id
KEY = journal_id(JOB.run.id)
LAB = load_scenario(ROOT / "scenarios/uart_gpio_control.yaml")
PROFILE = (ROOT / "profiles/bluepill_basic.yaml").read_bytes()
RUBRIC = (ROOT / "rubrics/uart_gpio_points.yaml").read_bytes().decode()
SCALE = GradeScale(maximum="100")


def execute_lab(model: Simulation) -> RunReport:
    bench = VirtualBench(parse_document(PROFILE.decode(), HardwareProfile), LAB.requirements, model)
    return execute(LAB, bench, bytes.fromhex(EXAMPLE["firmware_hex"]), sha256=JOB.firmware.sha256)


def transfer(bundle: Bundle, job: api.Assignment = JOB) -> tuple[Bundle, api.Receipt]:
    server = RunProtocol(
        UUID(EXAMPLE["runner_id"]), api.Claim.model_validate(EXAMPLE["claim"]), job, block_size=256
    )
    now = job.run.assigned_at
    for seq, status in enumerate(("PREPARING", "EXECUTING", "UPLOADING"), 1):
        now += timedelta(seconds=1)
        server.report(
            now,
            api.Progress.model_validate(
                dict(schema_version="1.0", lease_id=LEASE, sequence=seq, status=status)
            ),
        )
        if seq == 1:
            server.start_flashing(now, api.LeaseRequest(schema_version="1.0", lease_id=LEASE))
    now += timedelta(seconds=20)
    digest = sha256(bundle.manifest).hexdigest()
    plan = server.put_manifest(now, LEASE, bundle.manifest, digest)
    blocks = missing_blocks(
        api.UploadPlan.model_validate_json(plan.model_dump_json()), bundle.manifest
    )
    (key, i), (start, end) = next(iter(blocks.items()))
    data = bundle.objects[key][start:end]
    server.put_block(now, LEASE, key, i, data, sha256(data).hexdigest())
    with pytest.raises(ApiProblem):
        server.accepted_bundle()
    resume = server.put_manifest(now, LEASE, bundle.manifest, digest)
    remaining = missing_blocks(resume, bundle.manifest)
    assert (key, i) not in remaining and len(remaining) == len(blocks) - 1
    for (key, i), (start, end) in reversed(remaining.items()):
        data = bundle.objects[key][start:end]
        server.put_block(now, LEASE, key, i, data, sha256(data).hexdigest())
    receipt = server.complete(
        now, api.Completion(schema_version="1.0", lease_id=LEASE, manifest_sha256=digest)
    )
    return server.accepted_bundle(), api.Receipt.model_validate_json(receipt.model_dump_json())


@pytest.mark.parametrize(
    ("model", "points"),
    [
        (Simulation(), 100),
        (Simulation(firmware=Firmware.PARTIAL), 85),
        (Simulation(firmware=Firmware.FAKE), 0),
        (Simulation(firmware=Firmware.EMPTY), 0),
        (Simulation(silent_commands=frozenset({3})), 80),
        (Simulation(silent_commands=frozenset({2})), 65),
    ],
)
@pytest.mark.parametrize("platform", ["stm32f103c8t6", "stm32f411ceu6"])
def test_all_metrics_and_grade_survive_upload(
    model: Simulation, points: int, platform: str
) -> None:
    if platform == "stm32f411ceu6":
        lab = load_scenario(ROOT / "scenarios/uart_gpio_control_f411.yaml")
        profile = (ROOT / "profiles/blackpill_basic.yaml").read_bytes()
        image = pack("<II", 0x20020000, 0x08000009) + bytes(2)
        job = JOB.model_copy(
            update={
                "profile": JOB.profile.model_copy(
                    update={"id": uuid4(), "sha256": sha256(profile).hexdigest()}
                ),
                "scenario": JOB.scenario.model_copy(
                    update={"id": uuid4(), "sha256": sha256(lab.source.text.encode()).hexdigest()}
                ),
                "firmware": JOB.firmware.model_copy(
                    update={
                        "object_id": uuid4(),
                        "sha256": sha256(image).hexdigest(),
                        "size_bytes": len(image),
                    }
                ),
            }
        )
        bench = VirtualBench(
            parse_document(profile.decode(), HardwareProfile), lab.requirements, model
        )
        report = execute(lab, bench, image, sha256=job.firmware.sha256)
    else:
        lab, profile, job = LAB, PROFILE, JOB
        report = execute_lab(model)
    assert report.requirements.target.platform == platform and len(report.tests) == 5
    before = analyze(lab, report.to_dict())
    source = pack_report(report, job)
    assert pack_report(report, job) == source
    bundle, receipt = transfer(source, job)
    assert bundle == source
    assert restore_report(bundle, job, receipt, lab, profile) == json.loads(
        json.dumps(report.to_dict())
    )
    after = analyze_bundle(bundle, job, receipt, lab, profile)
    assert len(after.metrics) == 28 and after.metrics == before.metrics
    assert after == before
    result = evaluate(after, RUBRIC, scale=SCALE)
    assert result == evaluate(before, RUBRIC, scale=SCALE)
    assert result.grade and result.grade.value == f"{points}.00"
    if points in (65, 80):
        assert any(metric.status == "skipped" for metric in after.metrics)
    if points == 100:
        manifest = ResultManifest.model_validate_json(bundle.manifest)
        assert len(manifest.measurements) == 70 and len(manifest.objects) == 57


@pytest.mark.parametrize("delay", [500_000_000, 500_000_001, 500_050_000, 502_000_000])
def test_uart_deadline_and_late_lf(delay: int) -> None:
    report = execute_lab(Simulation(reply_end_ns=delay))
    bundle, receipt = transfer(pack_report(report, JOB))
    restored = restore_report(bundle, JOB, receipt, LAB, PROFILE)
    assert restored == json.loads(json.dumps(report.to_dict()))
    reply = analyze(LAB, restored).get("boot_reply")
    assert reply.elapsed_ns == delay
    assert reply.status == ("ok" if delay == 500_000_000 else "timeout")
    if delay == 500_050_000:
        step = next(s for s in restored["steps"] if s["late"])
        assert step["reading"]["data_hex"].endswith("0d") and step["late"]["data_hex"] == "0a"


@pytest.mark.parametrize(
    "model", [Simulation(lost_edges=frozenset({1})), Simulation(uart_capacity=2)]
)
def test_recorded_loss_is_not_a_zero_grade(model: Simulation) -> None:
    report = execute_lab(model)
    source = pack_report(report, JOB)
    index = JournalIndex.model_validate_json(source.objects[KEY])
    assert any(s.reading and s.reading.first_loss_ns is not None for s in index.steps)
    bundle, receipt = transfer(source)
    after = analyze_bundle(bundle, JOB, receipt, LAB, PROFILE)
    assert after == analyze(LAB, report.to_dict()) and after.status == "technical_error"
    assert evaluate(after, RUBRIC, scale=SCALE).grade is None


@pytest.fixture
def saved() -> tuple[Bundle, api.Receipt]:
    meta = json.loads((EXAMPLES / "bundle-objects.json").read_bytes())
    objects = {UUID(k): bytes.fromhex(v) for k, v in meta["objects_hex"].items()}
    objects[KEY] = (EXAMPLES / "journal-index.json").read_bytes()
    return Bundle(
        (EXAMPLES / "bundle-manifest.json").read_bytes(), objects
    ), api.Receipt.model_validate(meta["receipt"])


def test_offline_example(saved: tuple[Bundle, api.Receipt]) -> None:
    bundle, receipt = saved
    result = analyze_bundle(bundle, JOB, receipt, LAB, PROFILE)
    assert result.status == "technical_error"
    assert len(result.metrics) == 28 and evaluate(result, RUBRIC, scale=SCALE).grade is None


@pytest.mark.parametrize(
    "problem", ["manifest", "missing", "corrupt", "extra", "profile", "run", "firmware"]
)
def test_invalid_upload_never_reaches_analysis(
    saved: tuple[Bundle, api.Receipt], problem: str
) -> None:
    bundle, receipt = saved
    profile = PROFILE
    job = JOB
    key = next(k for k in bundle.objects if k != KEY)
    if problem == "manifest":
        bundle = Bundle(bundle.manifest + b" ", bundle.objects)
    elif problem == "missing":
        del bundle.objects[key]
    elif problem == "extra":
        bundle.objects[uuid4()] = b""
    elif problem == "corrupt":
        bundle.objects[key] = bytes(len(bundle.objects[key]))
    elif problem == "profile":
        profile += b"\n"
    elif problem == "run":
        receipt = receipt.model_copy(update={"run_id": uuid4()})
    elif problem == "firmware":
        job = JOB.model_copy(
            update={"firmware": JOB.firmware.model_copy(update={"sha256": "0" * 64})}
        )
    with pytest.raises(ValueError):
        analyze_bundle(bundle, job, receipt, LAB, profile)


@pytest.mark.parametrize(
    ("problem", "reason"),
    [
        ("address", "address"),
        ("mode", "configuration"),
        ("version", "format"),
        ("step", "hash mismatch"),
        ("ref", "duplicate"),
        ("unused", "Unreferenced"),
        ("binding", "bindings"),
        ("direction", "metadata"),
        ("timestamp", "outside_recording"),
    ],
)
def test_consistently_rehashed_but_malformed_bundle(
    saved: tuple[Bundle, api.Receipt], problem: str, reason: str
) -> None:
    bundle, receipt = saved
    manifest = json.loads(bundle.manifest)
    index = json.loads(bundle.objects[KEY])
    rx = manifest["measurements"][-1]
    key = UUID(rx["object_id"])
    if problem == "address":
        rx["measurement"] = "wrong"
    elif problem == "mode":
        rx["baudrate"] += 1
    elif problem == "version":
        bundle.objects[key] = bundle.objects[key][:4] + b"\x02" + bundle.objects[key][5:]
    elif problem == "step":
        index["steps"][0]["detail"] = "changed"
    elif problem == "ref":
        next(s for s in index["steps"] if s["reading"])["reading"]["index"] = 1
    elif problem == "unused":
        new = uuid4()
        bundle.objects[new] = b""
        manifest["objects"].append({"object_id": str(new)})
    elif problem == "binding":
        index["bindings"][0]["endpoint"] = "changed"
    elif problem == "direction":
        rx["direction"] = "to_dut"
    elif problem == "timestamp":
        bundle.objects[key] = bundle.objects[key][:10] + bytes(8) + bundle.objects[key][18:]
    bundle.objects[KEY] = json.dumps(index).encode()
    for obj in manifest["objects"]:
        raw = bundle.objects[UUID(obj["object_id"])]
        obj.update(size_bytes=len(raw), sha256=sha256(raw).hexdigest())
    altered = Bundle(json.dumps(manifest).encode(), bundle.objects)
    receipt = receipt.model_copy(update={"manifest_sha256": sha256(altered.manifest).hexdigest()})
    with pytest.raises(ValueError, match=reason):
        analyze_bundle(altered, JOB, receipt, LAB, PROFILE)


def test_wait_event_round_trip_preserves_trace_and_timeout() -> None:
    lab = load_scenario(ROOT / "scenarios/gpio_events.yaml")
    bench = VirtualBench(parse_document(PROFILE.decode(), HardwareProfile), lab.requirements)
    report = execute(lab, bench, bytes.fromhex(EXAMPLE["firmware_hex"]), sha256=JOB.firmware.sha256)
    scenario = JOB.scenario.model_copy(update={"sha256": report.scenario_sha256})
    assignment = JOB.model_copy(update={"scenario": scenario})
    bundle, receipt = transfer(pack_report(report, assignment))
    restored = restore_report(bundle, assignment, receipt, lab, PROFILE)
    assert restored == json.loads(json.dumps(report.to_dict()))
    assert [s["status"] for s in restored["steps"] if s["operation"] == "wait_event"] == [
        "timeout"
    ] * 3


def test_uart_configure_bundle_keeps_original_measurements() -> None:
    source = LAB.source.text.replace(
        "tests:\n",
        "setup:\n"
        "  - uart.configure: {interface: USART1, baudrate: 115200, "
        "data_bits: 8, parity: none, stop_bits: 1}\n"
        "tests:\n",
    )
    lab = parse_scenario(source)
    bench = VirtualBench(parse_document(PROFILE.decode(), HardwareProfile), lab.requirements)
    report = execute(lab, bench, bytes.fromhex(EXAMPLE["firmware_hex"]), sha256=JOB.firmware.sha256)
    assert report.status == "completed" and report.steps[0].operation == "uart.configure"
    assert report.steps[0].reading is None and report.steps[0].detail == "115200 8N1"
    scenario = JOB.scenario.model_copy(update={"sha256": report.scenario_sha256})
    assignment = JOB.model_copy(update={"scenario": scenario})
    bundle, receipt = transfer(pack_report(report, assignment))
    restored = restore_report(bundle, assignment, receipt, lab, PROFILE)
    assert restored == json.loads(json.dumps(report.to_dict()))
    assert len(analyze_bundle(bundle, assignment, receipt, lab, PROFILE).metrics) == 28


def signal_case(
    name: str, platform: str = "stm32f103c8t6", *, lost: bool = False
) -> tuple[api.Assignment, ParsedScenario, bytes, RunReport]:
    source = (ROOT / "proposals" / f"{name}.yaml").read_text("utf8")
    lab = parse_scenario(source.replace("stm32f103c8t6", platform))
    profile = (
        (ROOT.parent / "apps/runner/tests/signals.yaml")
        .read_bytes()
        .replace(b"stm32f103c8t6", platform.encode())
    )
    model = Simulation(
        firmware=Firmware.SIGNALS, lost_edges=frozenset({1}) if lost else frozenset()
    )
    bench = VirtualBench(
        parse_document(profile.decode(), HardwareProfile),
        lab.requirements,
        model,
        virtual_timing=True,
    )
    report = execute(lab, bench, bytes.fromhex(EXAMPLE["firmware_hex"]), sha256=JOB.firmware.sha256)
    job = JOB.model_copy(
        update={
            "profile": JOB.profile.model_copy(
                update={"id": uuid4(), "sha256": sha256(profile).hexdigest()}
            ),
            "scenario": JOB.scenario.model_copy(
                update={"id": uuid4(), "sha256": report.scenario_sha256}
            ),
        }
    )
    return job, lab, profile, report


@pytest.mark.parametrize("platform", ["stm32f103c8t6", "stm32f411ceu6"])
@pytest.mark.parametrize("name", ["input_response", "paired_outputs", "pwm_output", "uart_packet"])
def test_signal_bundle_round_trip(name: str, platform: str) -> None:
    job, lab, profile, report = signal_case(name, platform)
    before = analyze(lab, report.to_dict())
    assert before.status == "ok" and before.metrics[0].status == "ok"
    packed = pack_report(report, job)
    bundle, receipt = transfer(packed, job)
    assert bundle == packed
    timing = name != "uart_packet"
    if timing:
        with pytest.raises(ValueError):
            restore_report(bundle, job, receipt, lab, profile)
    restored = restore_report(bundle, job, receipt, lab, profile, virtual_timing=timing)
    assert restored == json.loads(json.dumps(report.to_dict()))
    assert analyze_bundle(bundle, job, receipt, lab, profile, virtual_timing=timing) == before


def test_sample_loss_survives_bundle_round_trip() -> None:
    job, lab, profile, report = signal_case("input_response", lost=True)
    packed, receipt = transfer(pack_report(report, job), job)
    restored = restore_report(packed, job, receipt, lab, profile, virtual_timing=True)
    assert restored == json.loads(json.dumps(report.to_dict()))
    assert analyze(lab, restored).status == "technical_error"


@pytest.mark.parametrize(
    ("fault", "reason"),
    [
        ("unrouted", "metadata"),
        ("permuted", "metadata"),
        ("foreign_channel", "metadata"),
        ("instrument", "routes"),
        ("rate", "metadata"),
        ("count", "invalid_samples"),
        ("oversize", "limit"),
        ("unused_bits", "unused sample bits"),
        ("kind", "format"),
        ("fake_hardware", "virtual bench"),
        ("wrong_clock", "clock"),
        ("loss_location", "metadata"),
        ("stop", "metadata"),
        ("start", "sample start"),
        ("skipped_capture", "sample start"),
        ("quality", "metadata"),
    ],
)
def test_rehashed_invalid_samples(fault: str, reason: str) -> None:
    job, lab, profile, report = signal_case("paired_outputs")
    bundle = pack_report(report, job)
    manifest = json.loads(bundle.manifest)
    index = json.loads(bundle.objects[KEY])
    record = manifest["measurements"][0]
    key = UUID(record["object_id"])
    if fault == "unrouted":
        record["channels"][1] = "PA7"
    elif fault == "permuted":
        record["channels"].reverse()
    elif fault == "foreign_channel":
        record["source"]["channel"] = "BCM17"
    elif fault == "instrument":
        record["source"]["instrument"] = "probe"
    elif fault == "rate":
        record["sample_rate_hz"] -= 1
    elif fault == "count":
        record["sample_count"] -= 1
    elif fault == "oversize":
        record["sample_count"] = 1_000_001
    elif fault == "unused_bits":
        bundle.objects[key] = bundle.objects[key][:-1] + b"\x04"
    elif fault == "kind":
        bundle.objects[key] = bundle.objects[key][:5] + b"\x01" + bundle.objects[key][6:]
    elif fault == "fake_hardware":
        index["devices"][0]["virtual"] = False
    elif fault == "wrong_clock":
        record["clock_id"] = "fake.clock"
    elif fault == "loss_location":
        index["steps"][-1]["reading"].update(first_loss_ns=0, last_loss_ns=1)
    elif fault == "stop":
        record["end_ns"] -= 1
    elif fault == "start":
        record["start_ns"] += 1
    elif fault == "skipped_capture":
        index["steps"][0]["status"] = "skipped"
    elif fault == "quality":
        record["quality"]["complete"] = False
    bundle.objects[KEY] = json.dumps(index).encode()
    for obj in manifest["objects"]:
        raw = bundle.objects[UUID(obj["object_id"])]
        obj.update(size_bytes=len(raw), sha256=sha256(raw).hexdigest())
    altered = Bundle(json.dumps(manifest).encode(), bundle.objects)
    accepted, receipt = transfer(altered, job)
    with pytest.raises(ValueError, match=reason):
        analyze_bundle(accepted, job, receipt, lab, profile, virtual_timing=True)


def timed_send(deadline: int = 86_805) -> tuple[api.Assignment, ParsedScenario, RunReport]:
    source = """
schema_version: "1.0"
kind: scenario
metadata: {id: send, name: TX}
target: {platform: stm32f103c8t6}
limits: {timeout: 3s, max_operations: 10}
interfaces:
  USART1: {baudrate: 115200, data_bits: 8, parity: none, stop_bits: 1}
variables: {deadline: DURATION}
tests:
  - id: tx
    name: TX
    steps:
      - uart.receive.start: {interface: USART1, length: 4, handle: rx}
      - uart.send: {interface: USART1, data: "ON", timeout: "${scenario.deadline}"}
        id: command
        on_timeout: skip_iteration
      - uart.receive.wait: {handle: rx, deadline: {after: command.end, offset: 5ms}, save_as: reply}
metrics:
  - id: reply_ok
    source: {test: tx, measurement: reply}
    function: bytes_equal
    args: {expected: {hex: "4F 4B 0D 0A"}}
""".replace("DURATION", f"{deadline}ns")
    lab = parse_scenario(source)
    bench = VirtualBench(parse_document(PROFILE.decode(), HardwareProfile), lab.requirements)
    report = execute(lab, bench, bytes.fromhex(EXAMPLE["firmware_hex"]), sha256=JOB.firmware.sha256)
    job = JOB.model_copy(
        update={"scenario": JOB.scenario.model_copy(update={"sha256": report.scenario_sha256})}
    )
    return job, lab, report


@pytest.mark.parametrize(
    ("deadline", "prefix"), [(1, ""), (86_805, ""), (86_806, "4f"), (173_612, "4f4e")]
)
def test_uart_send_timeout_is_never_a_student_grade(deadline: int, prefix: str) -> None:
    job, lab, report = timed_send(deadline)
    bundle, receipt = transfer(pack_report(report, job), job)
    item = json.loads(bundle.manifest)["measurements"][0]
    if not prefix:
        assert item["kind"] == "event" and item["name"] == "uart.send.timeout.empty"
        assert set(bundle.objects) == {KEY}
    else:
        assert item["kind"] == "uart_stream" and len(bundle.objects) >= 2
    restored = restore_report(bundle, job, receipt, lab, PROFILE)
    assert restored == json.loads(json.dumps(report.to_dict()))
    assert restored["steps"][1]["reading"]["data_hex"] == prefix
    if prefix != "4f4e":
        outcome = analyze_bundle(bundle, job, receipt, lab, PROFILE)
        assert outcome.status == "technical_error" and outcome.error == "incomplete_uart_send"


@pytest.mark.parametrize(
    "fault",
    ["name", "route", "completed", "time", "duration", "operation", "loss", "extra_payload"],
)
def test_empty_uart_event_rejects_wrong_context(fault: str) -> None:
    job, lab, report = timed_send()
    bundle = pack_report(report, job)
    manifest = json.loads(bundle.manifest)
    record = manifest["measurements"][0]
    index = json.loads(bundle.objects[KEY])
    step = index["steps"][1]
    if fault == "name":
        record["name"] = "other"
    elif fault == "route":
        record["source"]["channel"] = "USART2"
    elif fault == "completed":
        step["status"] = "completed"
    elif fault == "time":
        record["end_ns"] += 1
    elif fault == "duration":
        step["end_ns"] += 1
        index["end_ns"] += 1
    elif fault == "operation":
        step["operation"] = "uart.flush"
    elif fault == "loss":
        record["quality"]["complete"] = False
    elif fault == "extra_payload":
        key = uuid4()
        manifest["objects"].append({"object_id": str(key)})
        bundle.objects[key] = bytes.fromhex("43524154 01 01 01000000 4F")
    bundle.objects[KEY] = json.dumps(index).encode()
    for obj in manifest["objects"]:
        raw = bundle.objects[UUID(obj["object_id"])]
        obj.update(size_bytes=len(raw), sha256=sha256(raw).hexdigest())
    altered, receipt = transfer(Bundle(json.dumps(manifest).encode(), bundle.objects), job)
    with pytest.raises(ValueError, match="empty UART|recording source|Unreferenced data"):
        restore_report(altered, job, receipt, lab, PROFILE)


def phase_case(*, skip: bool = False) -> tuple[ParsedScenario, api.Assignment, RunReport]:
    text = LAB.source.text.replace(
        "sequences:\n",
        """
setup:
  - repeat:
      count: 2
      steps:
        - if:
            condition: {left: 1, operator: eq, right: 1}
            then:
              - call: {sequence: drain}
                id: boot_drain
    id: start
teardown: [{uart.flush: {interface: USART1}}]
sequences:
  drain:
    steps: [{uart.flush: {interface: USART1}}]
""",
    )
    extra = ", {skip_test: {reason: no_iteration}}" if skip else ""
    text = text.replace(
        "  - id: initialization",
        "  - id: initialization\n"
        "    setup: [{gpio.read: {pin: PA5, save_as: initial}}" + extra + "]\n"
        "    teardown: [{gpio.read: {pin: PA5, save_as: final}}]",
    )
    lab = parse_scenario(text)
    scenario = JOB.scenario.model_copy(update={"sha256": sha256(text.encode()).hexdigest()})
    job = JOB.model_copy(update={"scenario": scenario})
    bench = VirtualBench(parse_document(PROFILE.decode(), HardwareProfile), lab.requirements)
    report = execute(lab, bench, bytes.fromhex(EXAMPLE["firmware_hex"]), sha256=job.firmware.sha256)
    assert report.status == "completed"
    return lab, job, report


@pytest.mark.parametrize("skip", [False, True])
def test_phase_journal_roundtrip(skip: bool) -> None:
    lab, job, report = phase_case(skip=skip)
    assert requires_phase_journal(lab.model)
    with pytest.raises(ValueError):
        pack_report(report, job)
    bundle, receipt = transfer(pack_report(report, job, phase_journal=True), job)
    key = journal_id(job.run.id, phase_journal=True)
    assert KEY not in bundle.objects
    index = JournalIndexV11.model_validate_json(bundle.objects[key])
    with pytest.raises(ValueError):
        JournalIndex.model_validate_json(bundle.objects[key])
    manifest = ResultManifest.model_validate_json(bundle.manifest)
    phases = [m.root for m in manifest.measurements if m.root.measurement.startswith("@phase/")]
    assert [p.test for p in phases] == [
        "@scenario",
        "@scenario",
        "initialization",
        "initialization",
        "@scenario",
    ]
    assert all(p.iteration == 1 for p in phases)
    assert next(s for s in index.steps if s.phase == "test.teardown").iteration == int(not skip)
    with pytest.raises(ValueError, match="journal version"):
        restore_report(bundle, job, receipt, lab, PROFILE)
    assert restore_report(bundle, job, receipt, lab, PROFILE, protocol_version="1.1") == json.loads(
        json.dumps(report.to_dict())
    )
    if not skip:
        before = analyze(lab, report.to_dict())
        after = analyze_bundle(bundle, job, receipt, lab, PROFILE, protocol_version="1.1")
        assert after == before and len(after.metrics) == 28
        assert (
            evaluate(after, RUBRIC, scale=SCALE).grade
            == evaluate(before, RUBRIC, scale=SCALE).grade
        )


def test_phase_negotiation_is_static_and_includes_nested_inactive_branches() -> None:
    assert not requires_phase_journal(LAB.model)
    ordinary = execute_lab(Simulation())
    bundle, receipt = transfer(pack_report(ordinary, JOB))
    assert restore_report(bundle, JOB, receipt, LAB, PROFILE, protocol_version="1.1") == json.loads(
        json.dumps(ordinary.to_dict())
    )
    hidden = LAB.source.text.replace(
        "sequences:\n",
        """
teardown:
  - repeat:
      count: 2
      steps:
        - if:
            condition: {left: 1, operator: eq, right: 1}
            then: [{log: {message: done}}]
            else: [{call: {sequence: drain}, id: cleanup}]
sequences:
  drain:
    steps: [{uart.flush: {interface: USART1}}]
""",
    )
    lab = parse_scenario(hidden)
    assert requires_phase_journal(lab.model)
    scenario = JOB.scenario.model_copy(update={"sha256": sha256(hidden.encode()).hexdigest()})
    job = JOB.model_copy(update={"scenario": scenario})
    bench = VirtualBench(parse_document(PROFILE.decode(), HardwareProfile), lab.requirements)
    report = execute(lab, bench, bytes.fromhex(EXAMPLE["firmware_hex"]), sha256=job.firmware.sha256)
    legacy, receipt = transfer(pack_report(report, job), job)
    assert restore_report(legacy, job, receipt, lab, PROFILE)
    with pytest.raises(ValueError, match="journal version"):
        restore_report(legacy, job, receipt, lab, PROFILE, protocol_version="1.1")


@pytest.mark.parametrize("fault", ["two_keys", "misaddress", "iteration", "phase", "schema"])
def test_phase_journal_rejects_forged_locations_and_version(fault: str) -> None:
    lab, job, report = phase_case()
    bundle = pack_report(report, job, phase_journal=True)
    key = journal_id(job.run.id, phase_journal=True)
    index = json.loads(bundle.objects[key])
    manifest = json.loads(bundle.manifest)
    if fault == "two_keys":
        bundle.objects[KEY] = bundle.objects[key]
        manifest["objects"].append({"object_id": str(KEY)})
    elif fault == "misaddress":
        manifest["measurements"][0]["test"] = "initialization"
    elif fault == "iteration":
        index["steps"][0]["iteration"] = 1
    elif fault == "phase":
        index["steps"][0]["phase"] = "steps"
    else:
        index["schema_version"] = "1.0"
    bundle.objects[key] = json.dumps(index).encode()
    for obj in manifest["objects"]:
        raw = bundle.objects[UUID(obj["object_id"])]
        obj.update(size_bytes=len(raw), sha256=sha256(raw).hexdigest())
    altered, receipt = transfer(Bundle(json.dumps(manifest).encode(), bundle.objects), job)
    with pytest.raises(ValueError):
        restore_report(altered, job, receipt, lab, PROFILE, protocol_version="1.1")


@pytest.mark.parametrize("phase", ["test.setup", "test.teardown"])
def test_phase_records_cannot_replace_or_shadow_a_metric(phase: str) -> None:
    lab, job, report = phase_case()
    data = report.to_dict()
    before = analyze(lab, data)
    for name in ("boot.reply", "boot.tx"):
        step = next(s for s in data["steps"] if s["measurement"] == name)
        # Keep both observations in the report, but use only the test data.
        data["steps"].append(dict(step, phase=phase, reading=None))
    call = next(s for s in data["steps"] if s["operation"] == "call" and s["path"] == "boot")
    data["steps"].append(dict(call, phase=phase, status="skipped"))
    assert analyze(lab, data).metrics == before.metrics
    reply = next(s for s in report.steps if s.measurement == "boot.reply")
    reply.phase = phase
    reply.iteration = 0 if phase == "test.setup" else 1
    bundle, receipt = transfer(pack_report(report, job, phase_journal=True), job)
    after = analyze_bundle(bundle, job, receipt, lab, PROFILE, protocol_version="1.1")
    assert after.status == "technical_error"
    assert after.get("boot_reply").reason == "missing_measurement"
    assert evaluate(after, RUBRIC, scale=SCALE).grade is None
