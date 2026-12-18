"""Restore a verified K3 upload from server-side bytes and immutable assignment inputs."""

from dataclasses import asdict
from hashlib import sha256
from typing import Any
from uuid import UUID

from crat_contracts import codec
from crat_contracts.api import Assignment, Receipt
from crat_contracts.bundle import (
    Bundle,
    JournalIndex,
    JournalStep,
    RecordRef,
    journal_id,
    record_name,
    report_digest,
    uart_mode,
)
from crat_contracts.hardware import HardwareProfile, UartMode
from crat_contracts.measurements import DigitalEdges, Reading, ResultManifest, Scalar, UartStream
from crat_scenario import ParsedScenario
from crat_scenario.check_hardware import parse_document

from . import Analysis, analyze
from .journal import Journal, Records
from .observations import Observation, Reception, Sample, Trace, Transmission


def _verify(
    bundle: Bundle, assignment: Assignment, receipt: Receipt
) -> tuple[ResultManifest, JournalIndex]:
    if (
        receipt.run_id != assignment.run.id
        or sha256(bundle.manifest).hexdigest() != receipt.manifest_sha256
    ):
        raise ValueError("Unconfirmed manifest")
    manifest = ResultManifest.model_validate_json(bundle.manifest)
    key = journal_id(receipt.run_id)
    if manifest.run_id != receipt.run_id or key not in bundle.objects:
        raise ValueError("Wrong run or missing journal")
    if set(bundle.objects) != {obj.object_id for obj in manifest.objects}:
        raise ValueError("Unexpected object set")
    for obj in manifest.objects:
        data = bundle.objects[obj.object_id]
        if len(data) != obj.size_bytes or sha256(data).hexdigest() != obj.sha256:
            raise ValueError("Corrupt object")
    index = JournalIndex.model_validate_json(bundle.objects[key])
    if (
        index.run_id != receipt.run_id
        or index.image_sha256 != assignment.firmware.sha256
        or index.scenario_sha256 != assignment.scenario.sha256
        or index.hardware(assignment.profile) != manifest.hardware
    ):
        raise ValueError("Journal does not match the assigned run")
    return manifest, index


def _check_context(
    index: JournalIndex, assignment: Assignment, lab: ParsedScenario, profile: bytes
) -> None:
    if (
        index.scenario != lab.model.metadata.id
        or index.requirements != lab.requirements
        or sha256(lab.source.text.encode()).hexdigest() != index.scenario_sha256
        or sha256(profile).hexdigest() != assignment.profile.sha256
    ):
        raise ValueError("Wrong scenario, requirements or hardware profile")
    hardware = parse_document(profile.decode(), HardwareProfile)
    expected = lab.check_profile(hardware)
    if hardware.version != assignment.profile.version or (
        [asdict(binding) for binding in expected]
        != [binding.model_dump() for binding in index.bindings]
    ):
        raise ValueError("Wrong profile version or instrument bindings")


_CAPABILITIES = {
    "gpio.read": "digital_input",
    "wait_event": "edge_detection",
    "gpio.capture.stop": "edge_detection",
    "uart.flush": "uart",
    "uart.receive.wait": "uart",
    "uart.send": "uart",
}


def _observation(
    index: JournalIndex,
    step: JournalStep,
    ref: RecordRef,
    item: Reading,
    objects: dict[UUID, bytes],
    used: set[UUID],
    late: bool,
) -> Observation:
    endpoint = step.endpoint
    if (
        not endpoint
        or item.clock_id != index.clock_id
        or item.loop_indices
        or not index.start_ns <= item.start_ns <= item.end_ns <= index.end_ns
    ):
        raise ValueError("Wrong recording clock, interval or endpoint")
    if not any(
        b.capability == _CAPABILITIES.get(step.operation)
        and b.endpoint == endpoint
        and b.instrument == item.source.instrument
        and b.channel == item.source.channel
        for b in index.bindings
    ):
        raise ValueError("Wrong recording source")
    base: dict[str, Any] = dict(
        source=item.source,
        clock_id=item.clock_id,
        start_ns=item.start_ns,
        end_ns=item.end_ns,
        quality=item.quality,
    )
    if isinstance(item, Scalar):
        if (
            step.operation != "gpio.read"
            or not isinstance(item.value, bool)
            or item.unit is not None
            or ref.status is not None
            or ref.first_loss_ns is not None
        ):
            raise ValueError("Invalid level metadata")
        return Sample(**base, value=item.value)
    if not isinstance(item, DigitalEdges | UartStream) or item.object_id in used:
        raise ValueError("Unsupported or reused binary observation")
    used.add(item.object_id)
    raw = objects[item.object_id]
    if ref.first_loss_ns is not None and (
        item.quality.complete
        or ref.last_loss_ns is None
        or not item.start_ns <= ref.first_loss_ns <= ref.last_loss_ns <= item.end_ns
    ):
        raise ValueError("Invalid loss location")
    loss = dict(first_loss_ns=ref.first_loss_ns, last_loss_ns=ref.last_loss_ns)
    if isinstance(item, DigitalEdges):
        if (
            step.operation not in ("gpio.capture.stop", "wait_event")
            or item.channels != (endpoint,)
            or ref.status is not None
        ):
            raise ValueError("Invalid edge metadata")
        edges = [dict(at_ns=at, level=level) for at, level in codec.decode_edges(raw)]
        return Trace.model_validate(dict(base, **loss, initial=item.initial_levels[0], edges=edges))
    mode = uart_mode(index.requirements, endpoint)
    if (
        item.interface != endpoint
        or item.errors
        or item.model_dump(include=set(UartMode.model_fields)) != mode.model_dump()
    ):
        raise ValueError("Wrong UART configuration")
    if step.operation == "uart.send":
        if (
            item.direction != "to_dut"
            or item.timestamp_granularity != "operation"
            or ref.status is not None
            or ref.first_loss_ns is not None
        ):
            raise ValueError("Invalid TX metadata")
        return Transmission(**base, data_hex=codec.decode_tx(raw).hex())
    flush = late or step.operation == "uart.flush"
    if (
        step.operation not in ("uart.receive.wait", "uart.flush")
        or item.direction != "from_dut"
        or item.timestamp_granularity != "byte"
        or ref.status is None
        or (ref.status == "flushed") != flush
        or flush != (ref.deadline_ns is None)
    ):
        raise ValueError("Invalid RX metadata")
    data, times = codec.decode_rx(raw)
    return Reception.model_validate(
        dict(
            base,
            **loss,
            status=ref.status,
            deadline_ns=ref.deadline_ns,
            data_hex=data.hex(),
            byte_times_ns=times,
        )
    )


def restore_report(
    bundle: Bundle, assignment: Assignment, receipt: Receipt, lab: ParsedScenario, profile: bytes
) -> dict[str, Any]:
    """Return the original JSON value, including diagnostics and skipped calls, or fail closed."""
    manifest, index = _verify(bundle, assignment, receipt)
    _check_context(index, assignment, lab, profile)
    result = index.model_dump(
        mode="json", exclude={"schema_version", "kind", "run_id", "report_sha256"}
    )
    used = {journal_id(index.run_id)}
    count = 0
    for pos, step in enumerate(index.steps):
        for field, ref in (("reading", step.reading), ("late", step.late)):
            if ref is None:
                continue
            if ref.index >= len(manifest.measurements):
                raise ValueError("Missing measurement")
            item = manifest.measurements[ref.index].root
            late = field == "late"
            if (
                item.test != step.test
                or item.iteration != step.iteration
                or item.measurement != record_name(step, pos, late)
            ):
                raise ValueError("Wrong measurement address")
            observation = _observation(index, step, ref, item, bundle.objects, used, late)
            result["steps"][pos][field] = observation.model_dump(mode="json")
            count += 1
    if used != set(bundle.objects) or count != len(manifest.measurements):
        raise ValueError("Unreferenced data in bundle")
    if report_digest(result) != index.report_sha256:
        raise ValueError("Restored journal hash mismatch")
    Records(Journal.model_validate(result))
    return result


def analyze_bundle(
    bundle: Bundle, assignment: Assignment, receipt: Receipt, lab: ParsedScenario, profile: bytes
) -> Analysis:
    return analyze(lab, restore_report(bundle, assignment, receipt, lab, profile))
