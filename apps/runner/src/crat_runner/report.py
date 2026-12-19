"""Local execution journal. Keep raw driver records separate from later analysis."""

from dataclasses import asdict, dataclass, field
from importlib.metadata import version
from typing import Any, Literal

from crat_contracts.hardware import HardwareRequirements
from crat_scenario.hardware import Binding

from .instruments import DeviceInfo, Level, Reception, Samples, Trace, Transmission

type Reading = Level | Trace | Transmission | Reception | Samples


@dataclass
class StepResult:
    test: str | None
    iteration: int
    phase: str
    operation: str
    path: str
    start_ns: int
    end_ns: int
    status: Literal["completed", "skipped", "timeout", "interrupted", "failed"] = "completed"
    measurement: str | None = None
    endpoint: str | None = None
    reading: Reading | None = None
    late: Reception | None = None
    detail: str | None = None

    @property
    def received(self) -> bool | None:
        """The v1 journal already carries this observation in the wait status."""
        if self.operation == "wait_event" and self.status in ("completed", "timeout"):
            return self.status == "completed"
        return None


@dataclass
class TestResult:
    id: str
    iterations: int = 0
    status: Literal[
        "failed", "skipped", "completed", "skip_iteration", "skip_test", "abort_scenario"
    ] = "failed"


@dataclass(kw_only=True)
class RunReport:
    scenario: str
    scenario_sha256: str
    image_sha256: str
    requirements: HardwareRequirements
    clock_id: str
    bindings: tuple[Binding, ...]
    devices: tuple[DeviceInfo, ...]
    start_ns: int
    end_ns: int
    runner_version: str = field(default_factory=lambda: version("crat-runner"))
    status: Literal["completed", "aborted", "technical_error", "limit_exceeded"] = "technical_error"
    error: str | None = None
    operations: int = 0
    resets: int = 0
    transmissions: int = 0
    tests: list[TestResult] = field(default_factory=list[TestResult])
    steps: list[StepResult] = field(default_factory=list[StepResult])

    def observation(self, test: str, iteration: int, measurement: str) -> Reading:
        for step in self.steps:
            if (step.test, step.iteration, step.measurement) == (test, iteration, measurement):
                if step.reading is not None:
                    return step.reading
        raise KeyError((test, iteration, measurement))

    def to_dict(self) -> dict[str, Any]:
        result = asdict(self)
        result["requirements"] = self.requirements.model_dump(mode="json")
        for device in result["devices"]:
            device["capabilities"] = sorted(device["capabilities"])
        for step in result["steps"]:
            for key in ("reading", "late"):
                item = step[key]
                if item:
                    item["source"] = item["source"].model_dump()
                    item["quality"] = item["quality"].model_dump()
                    if "data" in item:
                        item["data_hex"] = item.pop("data").hex()
        return result
