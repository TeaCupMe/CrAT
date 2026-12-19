"""Project E2 journals onto scenario addresses and verify the selected instrument routes."""

from typing import Any, Literal

from pydantic import BaseModel

from crat_contracts.common import Count, Sha256, Text
from crat_contracts.hardware import HardwareRequirements
from crat_scenario.hardware import Binding

from .observations import Observation

type Address = tuple[str, int, str]


class Step(BaseModel):
    test: str | None
    iteration: Count
    phase: Literal[
        "scenario.setup",
        "test.setup",
        "before_each",
        "steps",
        "after_each",
        "test.teardown",
        "scenario.teardown",
    ] = "steps"
    operation: Text
    path: Text
    status: Text
    endpoint: str | None = None
    measurement: str | None = None
    reading: dict[str, Any] | None = None
    late: dict[str, Any] | None = None
    detail: str | None = None


class Journal(BaseModel):
    scenario: Text
    scenario_sha256: Sha256
    image_sha256: Sha256
    clock_id: Text
    requirements: HardwareRequirements
    bindings: tuple[Binding, ...]
    status: Literal["completed", "aborted", "technical_error", "limit_exceeded"]
    error: str | None = None
    steps: tuple[Step, ...]


class Records:
    def __init__(self, journal: Journal):
        self.clock_id = journal.clock_id
        self.routes = {(b.capability, b.endpoint): b for b in journal.bindings}
        if len(self.routes) != len(journal.bindings):
            raise ValueError("Неоднозначные привязки приборов")
        self.measurements: dict[Address, Step] = {}
        self.calls: dict[Address, Step] = {}
        # K3 1.1 addresses setup/teardown by journal position. Keep those records
        # separate, even when the last iteration has the same local call path.
        self.phases: dict[int, Step] = {}
        for position, step in enumerate(journal.steps):
            if step.phase in ("scenario.setup", "test.setup", "test.teardown", "scenario.teardown"):
                self.phases[position] = step
                continue
            if step.test is None:
                continue
            if step.operation == "call":
                self._insert(self.calls, (step.test, step.iteration, step.path), step)
            if step.measurement:
                self._insert(self.measurements, (step.test, step.iteration, step.measurement), step)

    @staticmethod
    def _insert(index: dict[Address, Step], key: Address, step: Step) -> None:
        if key in index:
            raise ValueError(f"Повторный адрес {key}")
        index[key] = step

    def read[T: Observation](
        self, kind: type[T], key: Address, operation: str, capability: str, endpoint: str
    ) -> T:
        step = self.measurements.get(key)
        if step is None or step.reading is None:
            raise ValueError("missing_measurement")
        expected_path = key[2].rpartition(".")[0]
        if (
            step.operation != operation
            or step.endpoint != endpoint
            or step.path.rpartition(".")[0] != expected_path
            or step.status == "skipped"
        ):
            raise ValueError("wrong_measurement")
        data = kind.model_validate(step.reading)
        if data.clock_id != self.clock_id:
            raise ValueError("different_clocks")
        route = self.routes.get((capability, endpoint))
        if (
            not route
            or data.source.instrument != route.instrument
            or data.source.channel != route.channel
        ):
            raise ValueError("wrong_source")
        return data
