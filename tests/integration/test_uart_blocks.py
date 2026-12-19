"""Synthetic local CP2102 journals. Never upload a physical record or contact a DUT."""

import json
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest

from crat_contracts import api, codec
from crat_contracts.attempts import GradeScale
from crat_contracts.bundle import Bundle
from crat_contracts.hardware import HardwareProfile
from crat_contracts.measurements import Quality
from crat_runner.bench import VirtualBench
from crat_runner.bundle import pack_physical_journal, pack_report
from crat_runner.execution import execute
from crat_runner.instruments import BlockReception, Reception, Transmission
from crat_runner.report import RunReport
from crat_runner.simulation import Simulation
from crat_scenario import ParsedScenario, parse_scenario
from crat_scenario.check_hardware import parse_document
from crat_server.analysis import analyze
from crat_server.analysis.bundle import analyze_bundle, restore_physical_report
from crat_server.grading import evaluate

ROOT = Path(__file__).resolve().parents[2] / "examples"
EXAMPLE = json.loads((ROOT / "contracts/runner.json").read_bytes())
JOB = api.Assignment.model_validate(EXAMPLE["assignment"])
SOURCE = (ROOT / "scenarios/uart_gpio_control_f411.yaml").read_text(encoding="utf8")
PROFILE = (ROOT / "profiles/blackpill_basic.yaml").read_bytes()
RUBRIC = (ROOT / "rubrics/uart_gpio_points.yaml").read_text(encoding="utf8")
CLOCK = "linux.monotonic"


def _blocks(rx: Reception) -> BlockReception:
    size = len(rx.data)
    sizes = () if not size else (size,) if size == 1 else (1, size - 1)
    return BlockReception(
        source=rx.source,
        clock_id=CLOCK,
        start_ns=rx.start_ns,
        end_ns=rx.end_ns,
        data=rx.data,
        byte_times_ns=(rx.end_ns,) * size,
        status=rx.status,
        deadline_ns=rx.deadline_ns,
        block_sizes=sizes,
        quality=Quality(complete=True, warnings=("uncalibrated_uart", "host_block_timestamps")),
    )


def _fixture(
    phases: bool = False, late: bool = False
) -> tuple[RunReport, api.Assignment, ParsedScenario]:
    # Reuse a simulated schedule only to build a coherent synthetic index.
    source = SOURCE
    if phases:
        source += "\nsetup: [{uart.flush: {interface: USART1}}]\n"
    lab = parse_scenario(source)
    job = JOB.model_copy(
        update={
            "scenario": JOB.scenario.model_copy(
                update={"sha256": sha256(source.encode()).hexdigest()}
            ),
            "profile": JOB.profile.model_copy(update={"sha256": sha256(PROFILE).hexdigest()}),
        }
    )
    model = Simulation(reply_end_ns=500_050_000) if late else Simulation()
    bench = VirtualBench(parse_document(PROFILE.decode(), HardwareProfile), lab.requirements, model)
    report = execute(lab, bench, bytes.fromhex(EXAMPLE["firmware_hex"]), sha256=job.firmware.sha256)
    report.clock_id = CLOCK
    report.devices = tuple(
        replace(
            device,
            virtual=False,
            driver="linux.cp210x" if "uart" in device.capabilities else "fixture",
        )
        for device in report.devices
    )
    for step in report.steps:
        item = step.reading
        if isinstance(item, Reception):
            step.reading = _blocks(item)
        elif isinstance(item, Transmission):
            step.reading = replace(
                item,
                clock_id=CLOCK,
                quality=Quality(
                    complete=True, warnings=("uncalibrated_uart", "host_tx_queue_empty")
                ),
            )
        elif item is not None:
            step.reading = replace(item, clock_id=CLOCK, quality=Quality(complete=True))
        if step.late:
            step.late = _blocks(step.late)
    return report, job, lab


synthetic_capture = _fixture


def _restore(bundle: Bundle, job: api.Assignment, lab: ParsedScenario) -> dict[str, Any]:
    return restore_physical_report(
        bundle, job, lab, PROFILE, manifest_sha256=sha256(bundle.manifest).hexdigest()
    )


@pytest.mark.parametrize("phases", [False, True])
@pytest.mark.parametrize("late", [False, True])
def test_local_restore_preserves_fragments_but_never_grades(phases: bool, late: bool) -> None:
    report, job, lab = _fixture(phases, late)
    bundle = pack_physical_journal(report, job.run.id, job.profile, phase_journal=phases)
    restored = _restore(bundle, job, lab)
    assert restored == json.loads(json.dumps(report.to_dict()))
    assert any(step["late"] for step in restored["steps"]) is late
    assert any(
        step["operation"] == "uart.receive.wait"
        and step["reading"]
        and len(step["reading"]["block_sizes"]) == 2
        for step in restored["steps"]
    )
    for evidence in (report.to_dict(), restored):
        outcome = analyze(lab, evidence)
        assert outcome.status == "technical_error" and outcome.error == "uncalibrated_uart"
        assert not outcome.metrics
        assert evaluate(outcome, RUBRIC, scale=GradeScale(maximum="100")).grade is None
    # The production K2 APIs neither pack nor restore physical journals.
    with pytest.raises(ValueError, match="physical journal"):
        pack_report(report, job, phase_journal=phases)
    receipt = api.Receipt(
        schema_version="1.0",
        run_id=job.run.id,
        manifest_sha256=sha256(bundle.manifest).hexdigest(),
        accepted_at=job.run.assigned_at,
    )
    with pytest.raises(ValueError, match="Invalid RX metadata"):
        analyze_bundle(
            bundle, job, receipt, lab, PROFILE, protocol_version="1.1" if phases else "1.0"
        )
    with pytest.raises(ValueError, match="Unconfirmed"):
        restore_physical_report(bundle, job, lab, PROFILE, manifest_sha256="0" * 64)


@pytest.mark.parametrize(
    "damage",
    [
        "precision",
        "clock",
        "direction",
        "granularity",
        "location",
        "times",
        "warning",
        "kind",
        "grouping",
    ],
)
def test_reject_rehashed_blocks(damage: str) -> None:
    report, job, lab = _fixture()
    bundle = pack_physical_journal(report, job.run.id, job.profile)
    manifest = json.loads(bundle.manifest)
    item = next(
        m
        for m in manifest["measurements"]
        if m.get("timestamp_granularity") == "block"
        and len(bundle.objects[UUID(m["object_id"])]) > 10
    )
    key = UUID(item["object_id"])
    if damage == "precision":
        item["quality"]["timing_uncertainty_ns"] = 0
    elif damage == "warning":
        item["quality"]["warnings"] = []
    elif damage == "direction":
        item["direction"] = "to_dut"
    elif damage == "clock":
        item["clock_id"] = "virtual.monotonic"
    elif damage == "granularity":
        item["timestamp_granularity"] = "byte"
    elif damage == "location":
        item["source"]["channel"] = "USART2"
    else:
        data, times, sizes = codec.decode_rx_blocks(bundle.objects[key])
        if damage == "grouping":
            updated = codec.encode_rx_blocks(data, times, (len(data),))
        elif damage == "times":
            updated = codec.encode_rx_blocks(data, (0,) * len(data), sizes)
        else:
            updated = codec.encode_rx(data, times)
        bundle.objects[key] = updated
        artifact = next(obj for obj in manifest["objects"] if obj["object_id"] == str(key))
        artifact.update(size_bytes=len(updated), sha256=sha256(updated).hexdigest())
    damaged = Bundle(json.dumps(manifest).encode(), bundle.objects)
    with pytest.raises(ValueError, match="hash mismatch" if damage == "grouping" else None):
        _restore(damaged, job, lab)


def test_budget_before_report_expansion(monkeypatch: pytest.MonkeyPatch) -> None:
    report, job, _ = _fixture()
    step = next(s for s in report.steps if isinstance(s.reading, BlockReception))
    assert isinstance(step.reading, BlockReception)
    step.reading = replace(step.reading, block_sizes=(1,) * 65_537)

    def forbidden() -> None:
        raise AssertionError("Expanded report too early")

    monkeypatch.setattr(report, "to_dict", forbidden)
    with pytest.raises(ValueError, match="block budget"):
        pack_physical_journal(report, job.run.id, job.profile)


@pytest.mark.parametrize("marker", ["block_sizes", "timestamp_granularity"])
def test_removing_warnings_cannot_enable_grading(marker: str) -> None:
    report, _, lab = _fixture()
    data = report.to_dict()
    for step in data["steps"]:
        item = step["reading"]
        if not item or "block_sizes" not in item:
            continue
        item["quality"]["warnings"] = []
        item["quality"]["timing_uncertainty_ns"] = 0
        if marker == "timestamp_granularity":
            del item["block_sizes"]
            item["timestamp_granularity"] = "block"
    replay = analyze(lab, data)
    assert replay.error == "uncalibrated_uart" and replay.status == "technical_error"
    assert not replay.metrics


def test_physical_receiver_budget_before_any_decode(monkeypatch: pytest.MonkeyPatch) -> None:
    report, job, lab = _fixture()
    bundle = pack_physical_journal(report, job.run.id, job.profile)
    manifest = json.loads(bundle.manifest)
    huge = codec.encode_rx_blocks(bytes(65_536), (1,) * 65_536, (1,) * 65_536)
    for item in manifest["measurements"]:
        if item.get("timestamp_granularity") != "block":
            continue
        key = UUID(item["object_id"])
        bundle.objects[key] = huge
        artifact = next(obj for obj in manifest["objects"] if obj["object_id"] == str(key))
        artifact.update(size_bytes=len(huge), sha256=sha256(huge).hexdigest())
        break

    def forbidden(_: bytes) -> None:
        raise AssertionError("Decoded before checking total count")

    monkeypatch.setattr(codec, "decode_rx_blocks", forbidden)
    with pytest.raises(ValueError, match="block budget"):
        _restore(Bundle(json.dumps(manifest).encode(), bundle.objects), job, lab)


def test_incomplete_flush_does_not_infer_a_loss_location() -> None:
    report, job, lab = _fixture()
    flush = next(step for step in report.steps if step.operation == "uart.flush")
    assert isinstance(flush.reading, BlockReception)
    quality = Quality(
        complete=False,
        warnings=("host_block_timestamps", "uncalibrated_uart", "loss_detection_unavailable"),
    )
    flush.reading = replace(flush.reading, quality=quality, status="incomplete")
    restored = _restore(pack_physical_journal(report, job.run.id, job.profile), job, lab)
    assert restored == json.loads(json.dumps(report.to_dict()))


def test_reject_virtual_source() -> None:
    report, job, _ = _fixture()
    report.devices = tuple(replace(d, virtual=True) for d in report.devices)
    with pytest.raises(ValueError, match="nonvirtual"):
        pack_physical_journal(report, job.run.id, job.profile)


def test_interrupted_receive_at_the_global_limit_retains_the_prefix() -> None:
    report, job, lab = _fixture()
    position = next(
        i for i, step in enumerate(report.steps) if step.operation == "uart.receive.wait"
    )
    waiting = report.steps[position]
    assert isinstance(waiting.reading, BlockReception)
    waiting.status = "failed"
    waiting.reading = replace(
        waiting.reading, status="timeout", deadline_ns=waiting.end_ns, end_ns=waiting.end_ns
    )
    with pytest.raises(ValueError, match="receive window"):
        pack_physical_journal(report, job.run.id, job.profile)
    report.status = "limit_exceeded"
    report.steps = report.steps[: position + 1]
    report.end_ns = waiting.end_ns
    for step in report.steps:
        step.end_ns = min(step.end_ns, report.end_ns)
    restored = _restore(pack_physical_journal(report, job.run.id, job.profile), job, lab)
    assert restored["steps"][-1]["reading"]["data_hex"] == waiting.reading.data.hex()


def test_block_limits_apply_independently() -> None:
    codec.check_block_budget(65_536, 1_048_576)
    with pytest.raises(ValueError):
        codec.check_block_budget(256, 1_048_577)


def test_block_window_without_grade() -> None:
    from uuid import uuid4

    from crat_contracts import staff
    from crat_server.analysis.journal import Journal
    from crat_server.authorization import Principal
    from crat_server.measurements import Window, fragments
    from crat_server.pagination import Pagination

    report, job, lab = _fixture()
    bundle = pack_physical_journal(report, job.run.id, job.profile)
    journal = Journal.model_validate(_restore(bundle, job, lab))
    rows = list(fragments(job.run.id, None, journal, None, [], None))
    data = staff.MeasurementIndex(
        schema_version="1.0",
        attempt_id=uuid4(),
        test_id=None,
        run_id=job.run.id,
        scenario_sha256=journal.scenario_sha256,
        evaluation_id=None,
        available=True,
        reason=None,
        fragments=tuple(row.info for row in rows),
    )
    assert all(not item.metrics and not item.criteria_ids for item in data.fragments)
    reply = next(row for row in rows if row.info.measurement == "boot.reply")
    assert reply.info.clock == "linux.monotonic"
    page = Pagination(b"test", Principal("staff", uuid4()), "test", {})
    blocks = reply.page(data, Window(), page).uart
    assert [bytes.fromhex(e.hex) for e in blocks] == [b"O", b"FF\r\n"]
    assert blocks[0].at_ns == blocks[1].at_ns
    assert (
        reply.page(data, Window(from_ns=blocks[0].at_ns, to_ns=blocks[0].at_ns), page).uart
        == blocks
    )
