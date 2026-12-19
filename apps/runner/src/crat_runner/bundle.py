"""Serialize E2 observations without embedding raw samples in the JSON journal."""

from hashlib import sha256
from typing import Any
from uuid import UUID, uuid5

from crat_contracts import codec
from crat_contracts.api import Assignment
from crat_contracts.attempts import VersionRef
from crat_contracts.bundle import (
    Bundle,
    IndexedStep,
    Journal,
    JournalIndex,
    JournalIndexV11,
    RecordRef,
    journal_id,
    record_address,
    report_digest,
    uart_mode,
)
from crat_contracts.common import Artifact
from crat_contracts.measurements import Event, Measurement, ResultManifest

from .instruments import Level, Reception, Samples, Trace, Transmission
from .report import Reading, RunReport


def _reference(index: int, item: Reading) -> RecordRef:
    if isinstance(item, Reception):
        return RecordRef(
            index=index,
            status=item.status,
            deadline_ns=item.deadline_ns,
            first_loss_ns=item.first_loss_ns,
            last_loss_ns=item.last_loss_ns,
        )
    if isinstance(item, Trace):
        return RecordRef(
            index=index, first_loss_ns=item.first_loss_ns, last_loss_ns=item.last_loss_ns
        )
    return RecordRef(index=index)


def _measurement(
    index: Journal,
    step: IndexedStep,
    position: int,
    late: bool,
    item: Reading,
    objects: dict[UUID, bytes],
) -> Measurement:
    if not step.endpoint:
        raise ValueError("Missing endpoint")
    test, iteration, measurement = record_address(step, position, late)
    data: dict[str, Any] = dict(
        schema_version="1.0",
        run_id=index.run_id,
        test=test,
        iteration=iteration,
        measurement=measurement,
        source=item.source,
        clock_id=item.clock_id,
        start_ns=item.start_ns,
        end_ns=item.end_ns,
        quality=item.quality,
    )
    if isinstance(item, Transmission) and not item.data:
        event = Event.model_validate({**data, "kind": "event", "name": codec.EMPTY_TX})
        codec.check_empty_tx(index, step, event)
        return Measurement(root=event)
    if isinstance(item, Level):
        return Measurement.model_validate({**data, "kind": "scalar", "value": item.value})
    key = uuid5(index.run_id, f"crat/steps/{position}/{'late' if late else 'reading'}")
    data["object_id"] = key
    if isinstance(item, Samples):
        if not item.sample_count or len(item.data) != item.sample_count:
            raise ValueError("Wrong sample count")
        data.update(
            kind="digital_samples",
            channels=item.channels,
            sample_rate_hz=item.sample_rate_hz,
            sample_count=item.sample_count,
        )
        objects[key] = codec.encode_samples(item.data, len(item.channels))
    elif isinstance(item, Trace):
        data.update(kind="digital_edges", channels=[step.endpoint], initial_levels=[item.initial])
        objects[key] = codec.encode_edges(tuple((e.at_ns, e.level) for e in item.edges))
    else:
        tx = isinstance(item, Transmission)
        data.update(
            kind="uart_stream",
            interface=step.endpoint,
            direction="to_dut" if tx else "from_dut",
            timestamp_granularity="operation" if tx else "byte",
            **uart_mode(index.requirements, step.endpoint).model_dump(),
        )
        objects[key] = (
            codec.encode_tx(item.data)
            if isinstance(item, Transmission)
            else codec.encode_rx(item.data, item.byte_times_ns)
        )
    return Measurement.model_validate(data)


def pack_report(
    report: RunReport, assignment: Assignment, *, phase_journal: bool = False
) -> Bundle:
    """Produce the exact manifest bytes to persist and reuse on every retry."""
    if (
        report.scenario_sha256 != assignment.scenario.sha256
        or report.image_sha256 != assignment.firmware.sha256
    ):
        raise ValueError("Report does not match assigned scenario or firmware")
    return pack_journal(report, assignment.run.id, assignment.profile, phase_journal=phase_journal)


def pack_journal(
    report: RunReport, run_id: UUID, profile: VersionRef, *, phase_journal: bool = False
) -> Bundle:
    """Encode validated local inputs without needing the server assignment or lease."""
    data = report.to_dict()
    digest = report_digest(data)
    readings: list[tuple[int, bool, Reading]] = []
    for pos, step in enumerate(report.steps):
        for field, item in (("reading", step.reading), ("late", step.late)):
            if item is not None:
                data["steps"][pos][field] = _reference(len(readings), item)
                readings.append((pos, field == "late", item))
    model = JournalIndexV11 if phase_journal else JournalIndex
    index = model.model_validate(
        dict(
            data,
            schema_version="1.1" if phase_journal else "1.0",
            kind="journal_index",
            run_id=run_id,
            report_sha256=digest,
        )
    )
    objects = {
        journal_id(run_id, phase_journal=phase_journal): index.model_dump_json(
            exclude_unset=True
        ).encode()
    }
    measurements = tuple(
        _measurement(index, index.steps[pos], pos, late, item, objects)
        for pos, late, item in readings
    )
    manifest = ResultManifest(
        schema_version="1.0",
        run_id=run_id,
        hardware=index.hardware(profile),
        measurements=measurements,
        objects=tuple(
            Artifact(object_id=key, size_bytes=len(blob), sha256=sha256(blob).hexdigest())
            for key, blob in objects.items()
        ),
    )
    return Bundle(manifest.model_dump_json().encode(), objects)
