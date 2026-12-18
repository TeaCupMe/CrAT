"""Typed projections of the local runner journal. No driver or hardware access."""

from typing import Annotated, Literal, Self

from pydantic import Field, StrictBool, model_validator

from crat_contracts.common import Contract, Count, Text
from crat_contracts.measurements import MeasurementSource, Quality


class Observation(Contract):
    source: MeasurementSource
    clock_id: Text
    start_ns: Count
    end_ns: Count
    quality: Quality

    @model_validator(mode="after")
    def ordered(self) -> Self:
        if self.end_ns < self.start_ns:
            raise ValueError("invalid_interval")
        return self


type Hex = Annotated[str, Field(pattern=r"^([a-fA-F0-9]{2})*$")]


class Transmission(Observation):
    data_hex: Annotated[Hex, Field(min_length=2)]


class Recording(Observation):
    first_loss_ns: Count | None = None
    last_loss_ns: Count | None = None

    def require_complete_through(self, end: int) -> None:
        if self.quality.complete:
            if self.first_loss_ns is not None or self.last_loss_ns is not None:
                raise ValueError("contradictory_quality")
            return
        # A count alone cannot prove that the prefix used here survived intact.
        if not (
            self.quality.lost_events
            and self.first_loss_ns is not None
            and self.last_loss_ns is not None
            and end < self.first_loss_ns <= self.last_loss_ns <= self.end_ns
        ):
            raise ValueError("incomplete_recording")


class Reception(Recording):
    data_hex: Hex
    byte_times_ns: tuple[Count, ...]
    deadline_ns: Count | None
    status: Literal["received", "timeout", "incomplete", "flushed"]

    @model_validator(mode="after")
    def timed_bytes(self) -> Self:
        times = self.byte_times_ns
        if len(times) * 2 != len(self.data_hex) or times != tuple(sorted(times)):
            raise ValueError("invalid_byte_times")
        if times and (times[0] < self.start_ns or times[-1] > self.end_ns):
            raise ValueError("byte_outside_recording")
        return self


class Sample(Observation):
    value: StrictBool


class Edge(Contract):
    at_ns: Count
    level: StrictBool


class Trace(Recording):
    initial: StrictBool
    edges: tuple[Edge, ...]

    @model_validator(mode="after")
    def ordered_edges(self) -> Self:
        previous = self.start_ns
        for edge in self.edges:
            if not previous <= edge.at_ns <= self.end_ns:
                raise ValueError("invalid_edge_time")
            previous = edge.at_ns
        return self
