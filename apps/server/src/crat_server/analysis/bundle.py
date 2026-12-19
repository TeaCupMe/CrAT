"""Restore a verified K3 upload from server-side bytes and immutable assignment inputs."""

from collections import Counter
from dataclasses import asdict
from hashlib import sha256
from typing import Any, Literal
from uuid import UUID

from crat_contracts import codec
from crat_contracts.api import Assignment, Receipt
from crat_contracts.bundle import (
    Bundle,
    IndexedStep,
    Journal,
    RecordRef,
    journal_id,
    read_journal,
    record_address,
    report_digest,
    requires_phase_journal,
    uart_mode,
)
from crat_contracts.hardware import CaptureNeed, HardwareProfile, UartMode
from crat_contracts.measurements import (
    DigitalEdges,
    DigitalSamples,
    Event,
    Reading,
    ResultManifest,
    Scalar,
    UartStream,
)
from crat_scenario import ParsedScenario
from crat_scenario.check_hardware import parse_document
from crat_scenario.virtual_timing import DEFAULT_RATE, MAX_RECORDS, timed_bindings

from . import Analysis, analyze
from .journal import Journal as LocalJournal
from .journal import Records
from .observations import Observation, Reception, Sample, Trace, Transmission
from .signals import Samples


def _verify(
    bundle: Bundle, assignment: Assignment, run_id: UUID, digest: str, *, phase_journal: bool
) -> tuple[ResultManifest, Journal]:
    if run_id != assignment.run.id or sha256(bundle.manifest).hexdigest() != digest:
        raise ValueError("Unconfirmed manifest")
    manifest = ResultManifest.model_validate_json(bundle.manifest)
    if manifest.run_id != run_id:
        raise ValueError("Wrong run or missing journal")
    if set(bundle.objects) != {obj.object_id for obj in manifest.objects}:
        raise ValueError("Unexpected object set")
    for obj in manifest.objects:
        data = bundle.objects[obj.object_id]
        if len(data) != obj.size_bytes or sha256(data).hexdigest() != obj.sha256:
            raise ValueError("Corrupt object")
    index = read_journal(bundle.objects, run_id, phase_journal=phase_journal)
    if (
        index.run_id != run_id
        or index.image_sha256 != assignment.firmware.sha256
        or index.scenario_sha256 != assignment.scenario.sha256
        or index.hardware(assignment.profile) != manifest.hardware
    ):
        raise ValueError("Journal does not match the assigned run")
    return manifest, index


def _check_context(
    index: Journal,
    assignment: Assignment,
    lab: ParsedScenario,
    profile: bytes,
    *,
    virtual_timing: bool,
) -> None:
    if (
        index.scenario != lab.model.metadata.id
        or index.requirements != lab.requirements
        or sha256(lab.source.text.encode()).hexdigest() != index.scenario_sha256
        or sha256(profile).hexdigest() != assignment.profile.sha256
    ):
        raise ValueError("Wrong scenario, requirements or hardware profile")
    hardware = parse_document(profile.decode(), HardwareProfile)
    if virtual_timing:
        if index.clock_id != "virtual.monotonic" or any(
            not d.virtual or not d.driver.startswith("virtual.") for d in index.devices
        ):
            raise ValueError("Virtual timing requires a virtual bench")
        expected = timed_bindings(hardware, lab.requirements)
    else:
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


def _samples(
    index: Journal,
    step: IndexedStep,
    ref: RecordRef,
    item: DigitalSamples,
    raw: bytes,
) -> Samples:
    if (
        step.operation != "gpio.capture.stop"
        or step.status != ("completed" if item.quality.complete else "failed")
        or step.endpoint != item.channels[0]
        or item.source.channel is not None
        or ref.status is not None
        or ref.first_loss_ns is not None
        or item.end_ns != step.start_ns
        or not any(
            isinstance(need, CaptureNeed)
            and need.pins == item.channels
            and (need.min_sample_rate_hz or DEFAULT_RATE) == item.sample_rate_hz
            for need in index.requirements.requirements
        )
    ):
        raise ValueError("Invalid sample metadata")
    routes = {
        b.endpoint: b.channel
        for b in index.bindings
        if b.capability == "logic_capture" and b.instrument == item.source.instrument
    }
    if not set(item.channels) <= routes.keys() or len(
        {routes[pin] for pin in item.channels}
    ) != len(item.channels):
        raise ValueError("Invalid synchronous sample routes")
    values = codec.decode_samples(raw, len(item.channels))
    return Samples(
        source=item.source,
        clock_id=item.clock_id,
        start_ns=item.start_ns,
        end_ns=item.end_ns,
        quality=item.quality,
        channels=item.channels,
        sample_rate_hz=item.sample_rate_hz,
        sample_count=item.sample_count,
        data_hex=values.hex(),
    )


class _BlockReception(Reception):
    block_sizes: tuple[int, ...]


class _EmptyTransmission(Observation):
    """Only the journal replay can restore an empty TX from a validated timeout."""

    data_hex: Literal[""] = ""


def _observation(
    index: Journal,
    step: IndexedStep,
    ref: RecordRef,
    item: Reading,
    objects: dict[UUID, bytes],
    used: set[UUID],
    late: bool,
    physical: bool,
) -> Observation:
    endpoint = step.endpoint
    if (
        not endpoint
        or item.clock_id != index.clock_id
        or item.loop_indices
        or not index.start_ns <= item.start_ns <= item.end_ns <= index.end_ns
    ):
        raise ValueError("Wrong recording clock, interval or endpoint")
    if isinstance(item, DigitalSamples):
        if item.object_id in used:
            raise ValueError("Reused sample object")
        used.add(item.object_id)
        return _samples(index, step, ref, item, objects[item.object_id])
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
    if isinstance(item, Event):
        codec.check_empty_tx(index, step, item)
        return _EmptyTransmission(**base)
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
    if physical:
        if step.operation == "uart.send":
            codec.check_physical_uart(index, step, item, ref, late, ())
        else:
            data, times, sizes = codec.decode_rx_blocks(raw)
            codec.check_physical_uart(index, step, item, ref, late, times)
            return _BlockReception.model_validate(
                dict(
                    base,
                    **loss,
                    status=ref.status,
                    deadline_ns=ref.deadline_ns,
                    data_hex=data.hex(),
                    byte_times_ns=times,
                    block_sizes=sizes,
                )
            )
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
    bundle: Bundle,
    assignment: Assignment,
    receipt: Receipt,
    lab: ParsedScenario,
    profile: bytes,
    *,
    virtual_timing: bool = False,
    protocol_version: str = "1.0",
) -> dict[str, Any]:
    """Return the original JSON value, including diagnostics and skipped calls, or fail closed."""
    if protocol_version not in ("1.0", "1.1"):
        raise ValueError("Unknown protocol")
    # Historical 1.0 uploads may contain nonempty test teardown at the last iteration.
    phase_journal = protocol_version == "1.1" and requires_phase_journal(lab.model)
    return _restore(
        bundle,
        assignment,
        receipt.run_id,
        receipt.manifest_sha256,
        lab,
        profile,
        phase_journal=phase_journal,
        virtual_timing=virtual_timing,
        physical=False,
    )


def restore_physical_report(
    bundle: Bundle,
    assignment: Assignment,
    lab: ParsedScenario,
    profile: bytes,
    *,
    manifest_sha256: str,
) -> dict[str, Any]:
    """Restore locally retained evidence against a pinned digest, without a K2 receipt."""
    return _restore(
        bundle,
        assignment,
        assignment.run.id,
        manifest_sha256,
        lab,
        profile,
        phase_journal=requires_phase_journal(lab.model),
        virtual_timing=False,
        physical=True,
    )


def _restore(
    bundle: Bundle,
    assignment: Assignment,
    run_id: UUID,
    digest: str,
    lab: ParsedScenario,
    profile: bytes,
    *,
    phase_journal: bool,
    virtual_timing: bool,
    physical: bool,
) -> dict[str, Any]:
    manifest, index = _verify(bundle, assignment, run_id, digest, phase_journal=phase_journal)
    _check_context(index, assignment, lab, profile, virtual_timing=virtual_timing)
    if physical:
        if any(d.virtual or d.driver.startswith("virtual.") for d in index.devices):
            raise ValueError("Virtual device in physical journal")
        blocks = payload = 0
        found = False
        for measurement in manifest.measurements:
            item = measurement.root
            if isinstance(item, Event):
                raise ValueError("Unsupported physical event")
            if isinstance(item, UartStream) and item.direction == "from_dut":
                if item.timestamp_granularity != "block":
                    raise ValueError("Mixed physical UART granularity")
                count, size = codec.rx_block_dimensions(bundle.objects[item.object_id])
                blocks += count
                payload += size
                codec.check_block_budget(blocks, payload)
                found = True
        if not found:
            raise ValueError("Physical journal requires block RX")
    sample_counts: Counter[str] = Counter()
    for measurement in manifest.measurements:
        item = measurement.root
        if isinstance(item, DigitalSamples):
            sample_counts[item.source.instrument] += item.sample_count
            if not virtual_timing or sample_counts[item.source.instrument] > MAX_RECORDS:
                raise ValueError("Unexpected samples or sample limit exceeded")
    result = index.model_dump(
        mode="json", exclude={"schema_version", "kind", "run_id", "report_sha256"}
    )
    used = {journal_id(index.run_id, phase_journal=phase_journal)}
    count = 0
    starts: dict[str, int] = {}
    for pos, step in enumerate(index.steps):
        if step.operation == "gpio.capture.start" and step.endpoint and step.status == "completed":
            starts[step.endpoint] = step.start_ns
        for field, ref in (("reading", step.reading), ("late", step.late)):
            if ref is None:
                continue
            if ref.index >= len(manifest.measurements):
                raise ValueError("Missing measurement")
            item = manifest.measurements[ref.index].root
            late = field == "late"
            if (item.test, item.iteration, item.measurement) != record_address(step, pos, late):
                raise ValueError("Wrong measurement address")
            if (
                isinstance(item, DigitalSamples)
                and starts.pop(step.endpoint or "", None) != item.start_ns
            ):
                raise ValueError("Invalid sample start")
            observation = _observation(index, step, ref, item, bundle.objects, used, late, physical)
            # Samples record loss counters in Quality without per-edge loss timestamps.
            exclude = (
                {"first_loss_ns", "last_loss_ns"} if isinstance(observation, Samples) else None
            )
            result["steps"][pos][field] = observation.model_dump(mode="json", exclude=exclude)
            count += 1
    if used != set(bundle.objects) or count != len(manifest.measurements):
        raise ValueError("Unreferenced data in bundle")
    if report_digest(result) != index.report_sha256:
        raise ValueError("Restored journal hash mismatch")
    Records(LocalJournal.model_validate(result))
    return result


def analyze_bundle(
    bundle: Bundle,
    assignment: Assignment,
    receipt: Receipt,
    lab: ParsedScenario,
    profile: bytes,
    *,
    virtual_timing: bool = False,
    protocol_version: str = "1.0",
) -> Analysis:
    restored = restore_report(
        bundle,
        assignment,
        receipt,
        lab,
        profile,
        virtual_timing=virtual_timing,
        protocol_version=protocol_version,
    )
    result = analyze(lab, restored)
    if any(s["operation"] == "uart.send" and s["status"] == "timeout" for s in restored["steps"]):
        # A truncated outbound command cannot prove a DUT failure, even for unrelated metrics.
        return result.model_copy(
            update={"status": "technical_error", "error": "incomplete_uart_send"}
        )
    return result
