"""Measurement metadata. Raw traces and byte streams travel as binary objects."""

from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import (
    ConfigDict,
    Field,
    RootModel,
    StrictBool,
    StrictFloat,
    StrictInt,
    model_validator,
)

from .common import Artifact, Contract, Count, Document, PositiveCount, Text
from .runs import RunHardware


class MeasurementSource(Contract):
    instrument: Text
    channel: Text | None = None


class Quality(Contract):
    complete: StrictBool
    lost_events: Count | None = None
    buffer_overflow: StrictBool | None = None
    timing_uncertainty_ns: Count | None = None
    warnings: tuple[Text, ...] = ()

    @model_validator(mode="after")
    def coherent_quality(self) -> Self:
        if self.complete and (self.lost_events or self.buffer_overflow):
            raise ValueError("A recording with losses cannot be complete")
        return self


class Observation(Document):
    run_id: UUID
    test: Text
    iteration: PositiveCount
    measurement: Text
    loop_indices: tuple[Count, ...] = ()
    source: MeasurementSource
    clock_id: Text
    start_ns: Count
    end_ns: Count
    quality: Quality

    @model_validator(mode="after")
    def ordered_window(self) -> Self:
        if self.end_ns < self.start_ns:
            raise ValueError("Recording ends before it starts")
        return self


class Scalar(Observation):
    kind: Literal["scalar"]
    value: StrictBool | StrictInt | StrictFloat
    unit: Text | None = None


class Event(Observation):
    kind: Literal["event"]
    name: Text


class Binary(Observation):
    kind: Literal["binary"]
    object_id: UUID
    media_type: Text


class DigitalTrace(Observation):
    object_id: UUID
    channels: Annotated[tuple[Text, ...], Field(min_length=1)]

    @model_validator(mode="after")
    def unique_channels(self) -> Self:
        if len(set(self.channels)) != len(self.channels):
            raise ValueError("Duplicate digital channel")
        return self


class DigitalEdges(DigitalTrace):
    kind: Literal["digital_edges"]
    initial_levels: tuple[StrictBool, ...]

    @model_validator(mode="after")
    def channel_levels(self) -> Self:
        if len(self.channels) != len(self.initial_levels):
            raise ValueError("Each channel requires one initial level")
        return self


class DigitalSamples(DigitalTrace):
    kind: Literal["digital_samples"]
    sample_rate_hz: PositiveCount
    sample_count: Count


class UartStream(Observation):
    kind: Literal["uart_stream"]
    object_id: UUID
    interface: Text
    direction: Literal["to_dut", "from_dut"]
    baudrate: PositiveCount
    data_bits: PositiveCount
    parity: Literal["none", "even", "odd", "mark", "space"]
    stop_bits: Literal["1", "1.5", "2"]
    timestamp_granularity: Literal["byte", "block", "operation"]
    errors: tuple[Text, ...] = ()


type Reading = Annotated[
    Scalar | DigitalEdges | DigitalSamples | UartStream | Event | Binary,
    Field(discriminator="kind"),
]


class Measurement(RootModel[Reading]):
    """One tagged observation, serialized without an extra wrapper."""

    model_config = ConfigDict(frozen=True)


class ResultManifest(Document):
    run_id: UUID
    hardware: RunHardware
    objects: tuple[Artifact, ...]
    measurements: tuple[Measurement, ...]

    @model_validator(mode="after")
    def consistent_references(self) -> Self:
        ids = {item.object_id for item in self.objects}
        if len(ids) != len(self.objects):
            raise ValueError("Duplicate object ID")
        instruments = {item.instrument for item in self.hardware.instruments}
        if len(instruments) != len(self.hardware.instruments):
            raise ValueError("Duplicate instrument")
        addresses: set[tuple[str, int, str, tuple[int, ...]]] = set()
        for record in self.measurements:
            item = record.root
            if item.run_id != self.run_id:
                raise ValueError("Measurement belongs to another run")
            if item.source.instrument not in instruments:
                raise ValueError("Unknown instrument")
            if isinstance(item, (DigitalTrace, UartStream, Binary)) and item.object_id not in ids:
                raise ValueError("Missing binary object")
            address = (item.test, item.iteration, item.measurement, item.loop_indices)
            if address in addresses:
                raise ValueError("Duplicate measurement address")
            addresses.add(address)
        return self
