"""CrAT 1.0 document shape shared by the YAML editor, server and runner."""

from __future__ import annotations

from typing import Annotated, Any, Literal, cast

from pydantic import ConfigDict, Discriminator, Field, JsonValue, StrictBool, Tag, model_validator

from .common import Contract, Document, PositiveCount, Text
from .hardware import Target

Id = Annotated[str, Field(pattern=r"^[A-Za-z_][A-Za-z0-9_]*$")]
PathName = Annotated[str, Field(pattern=r"^[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)*$")]
Reference = Annotated[
    str, Field(pattern=r"^\$\{[a-z]+\.[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)*\}$")
]
Duration = Annotated[str, Field(pattern=r"^[0-9]+(\.[0-9]+)?(ns|us|ms|s)$")]
Frequency = Annotated[str, Field(pattern=r"^[0-9]+(\.[0-9]+)?(Hz|kHz|MHz)$")]
Percent = Annotated[str, Field(pattern=r"^[0-9]+(\.[0-9]+)?%$")]
Iterations = Annotated[PositiveCount, Field(le=10000)]
ResetMode = Literal["before_test", "before_iteration", "manual"]
Action = Literal["continue", "skip_iteration", "skip_test", "abort_scenario"]
ParameterType = Literal[
    "string", "boolean", "integer", "number", "duration", "frequency", "percent", "bytes"
]


class Metadata(Contract):
    id: Id
    name: Text
    description: str | None = None


class Limits(Contract):
    timeout: Duration
    max_operations: Annotated[PositiveCount, Field(le=100000)]


class Defaults(Contract):
    reset: ResetMode = "before_test"
    startup_delay: Duration = "0ms"
    iterations: Iterations = 1


class Interface(Contract):
    baudrate: PositiveCount
    data_bits: PositiveCount
    parity: Literal["none", "even", "odd", "mark", "space"]
    stop_bits: (
        Annotated[int, Field(strict=True, ge=1, le=2)]
        | Annotated[float, Field(strict=True, ge=1.5, le=1.5)]
    )


class ExtraRequirement(Contract):
    capability: Literal[
        "uart",
        "digital_input",
        "digital_output",
        "edge_detection",
        "logic_capture",
        "pulse_generation",
        "pwm_generation",
    ]
    pins: tuple[Id, ...] = ()
    interface: Id | None = None
    min_sample_rate: Frequency | None = None
    min_channels: PositiveCount | None = None
    instrument: Id | None = None


class Compare(Contract):
    left: JsonValue
    operator: Literal["eq", "ne", "lt", "le", "gt", "ge"]
    right: JsonValue


class AllOf(Contract):
    all: Annotated[tuple[Condition, ...], Field(min_length=1)]


class AnyOf(Contract):
    any: Annotated[tuple[Condition, ...], Field(min_length=1)]


type Condition = Reference | Compare | AllOf | AnyOf


class Port(Contract):
    interface: Id


class UartConfig(Port, Interface):
    pass


class HexData(Contract):
    hex: Annotated[str, Field(pattern=r"^[0-9A-Fa-f]{2}( ?[0-9A-Fa-f]{2})*$")]


class SendArgs(Port):
    data: str | HexData
    timeout: Duration | Reference | None = None


class Handle(Contract):
    handle: Id


class ReceiveArgs(Port, Handle):
    until: Annotated[str, Field(min_length=1)] | None = None
    length: PositiveCount | None = None

    @model_validator(mode="after")
    def exactly_one_boundary(self) -> ReceiveArgs:
        if (self.until is None) == (self.length is None):
            raise ValueError("Задайте ровно одно поле until или length")
        return self


class SaveHandle(Handle):
    save_as: Id


class TimePoint(Contract):
    after: PathName
    offset: Duration | Reference


class WaitArgs(SaveHandle):
    deadline: TimePoint


class ReadArgs(Contract):
    pin: Id
    save_as: Id


class WriteArgs(Contract):
    pin: Id
    value: StrictBool | Reference


class CaptureArgs(Handle):
    pins: Annotated[tuple[Id, ...], Field(min_length=1)]
    sample_rate: Frequency | Reference | None = None
    max_channel_skew: Duration | Reference | None = None


class PulseArgs(Contract):
    pin: Id
    duration: Duration | Reference
    tolerance: Duration | Reference


class PwmArgs(Handle):
    pin: Id
    frequency: Frequency | Reference
    duty_cycle: Percent | Reference
    tolerance: Duration | Reference


class DelayArgs(Contract):
    duration: Duration | Reference


class EventArgs(ReadArgs):
    edge: Literal["rising", "falling", "both"]
    timeout: Duration | Reference


class EmptyArgs(Contract):
    pass


class BranchArgs(Contract):
    model_config = ConfigDict(serialize_by_alias=True)
    condition: Condition
    then: Annotated[tuple[Step, ...], Field(min_length=1)]
    otherwise: tuple[Step, ...] = Field(default=(), alias="else")


class RepeatArgs(Contract):
    count: PositiveCount
    steps: Annotated[tuple[Step, ...], Field(min_length=1)]


class CallArgs(Contract):
    sequence: Id
    args: dict[Id, JsonValue] = Field(default_factory=dict)


class LogArgs(Contract):
    message: str


class ExitArgs(Contract):
    reason: Text


class StepBase(Contract):
    model_config = ConfigDict(serialize_by_alias=True)
    id: Id | None = None
    name: Text | None = None
    on_timeout: Action | None = None

    @property
    def operation(self) -> str:
        return str(type(self).model_fields["args"].alias)


class ConfigureStep(StepBase):
    args: UartConfig = Field(alias="uart.configure")


class FlushStep(StepBase):
    args: Port = Field(alias="uart.flush")


class SendStep(StepBase):
    args: SendArgs = Field(alias="uart.send")


class ReceiveStartStep(StepBase):
    args: ReceiveArgs = Field(alias="uart.receive.start")


class ReceiveWaitStep(StepBase):
    args: WaitArgs = Field(alias="uart.receive.wait")


class ReadStep(StepBase):
    args: ReadArgs = Field(alias="gpio.read")


class WriteStep(StepBase):
    args: WriteArgs = Field(alias="gpio.write")


class CaptureStartStep(StepBase):
    args: CaptureArgs = Field(alias="gpio.capture.start")


class CaptureStopStep(StepBase):
    args: SaveHandle = Field(alias="gpio.capture.stop")


class PulseStep(StepBase):
    args: PulseArgs = Field(alias="pulse")


class PwmStartStep(StepBase):
    args: PwmArgs = Field(alias="pwm.start")


class PwmStopStep(StepBase):
    args: Handle = Field(alias="pwm.stop")


class DelayStep(StepBase):
    args: DelayArgs = Field(alias="delay")


class WaitUntilStep(StepBase):
    args: TimePoint = Field(alias="wait_until")


class WaitEventStep(StepBase):
    args: EventArgs = Field(alias="wait_event")


class ResetStep(StepBase):
    args: EmptyArgs = Field(alias="reset")


class BranchStep(StepBase):
    args: BranchArgs = Field(alias="if")


class RepeatStep(StepBase):
    args: RepeatArgs = Field(alias="repeat")


class CallStep(StepBase):
    args: CallArgs = Field(alias="call")


class LogStep(StepBase):
    args: LogArgs = Field(alias="log")


class SkipIterationStep(StepBase):
    args: ExitArgs = Field(alias="skip_iteration")


class SkipTestStep(StepBase):
    args: ExitArgs = Field(alias="skip_test")


class AbortScenarioStep(StepBase):
    args: ExitArgs = Field(alias="abort_scenario")


def _operation(value: Any) -> str | None:
    if isinstance(value, StepBase):
        return value.operation
    if isinstance(value, dict):
        keys = set(cast(dict[str, Any], value)) - {"id", "name", "on_timeout"}
        if len(keys) == 1:
            return keys.pop()
    return None


type Step = Annotated[
    Annotated[ConfigureStep, Tag("uart.configure")]
    | Annotated[FlushStep, Tag("uart.flush")]
    | Annotated[SendStep, Tag("uart.send")]
    | Annotated[ReceiveStartStep, Tag("uart.receive.start")]
    | Annotated[ReceiveWaitStep, Tag("uart.receive.wait")]
    | Annotated[ReadStep, Tag("gpio.read")]
    | Annotated[WriteStep, Tag("gpio.write")]
    | Annotated[CaptureStartStep, Tag("gpio.capture.start")]
    | Annotated[CaptureStopStep, Tag("gpio.capture.stop")]
    | Annotated[PulseStep, Tag("pulse")]
    | Annotated[PwmStartStep, Tag("pwm.start")]
    | Annotated[PwmStopStep, Tag("pwm.stop")]
    | Annotated[DelayStep, Tag("delay")]
    | Annotated[WaitUntilStep, Tag("wait_until")]
    | Annotated[WaitEventStep, Tag("wait_event")]
    | Annotated[ResetStep, Tag("reset")]
    | Annotated[BranchStep, Tag("if")]
    | Annotated[RepeatStep, Tag("repeat")]
    | Annotated[CallStep, Tag("call")]
    | Annotated[LogStep, Tag("log")]
    | Annotated[SkipIterationStep, Tag("skip_iteration")]
    | Annotated[SkipTestStep, Tag("skip_test")]
    | Annotated[AbortScenarioStep, Tag("abort_scenario")],
    Discriminator(_operation),
]


class Sequence(Contract):
    parameters: dict[Id, ParameterType] = Field(default_factory=dict)
    steps: Annotated[tuple[Step, ...], Field(min_length=1)]


class ScenarioTest(Metadata):
    iterations: Iterations | None = None
    reset: ResetMode | None = None
    when: Condition | None = None
    variables: dict[Id, JsonValue] = Field(default_factory=dict)
    setup: tuple[Step, ...] = ()
    before_each: tuple[Step, ...] = ()
    steps: Annotated[tuple[Step, ...], Field(min_length=1)]
    after_each: tuple[Step, ...] = ()
    teardown: tuple[Step, ...] = ()


class ObservationSource(Contract):
    test: Id
    measurement: PathName


class MetricSource(Contract):
    metric: Id


class Metric(Contract):
    id: Id
    name: Text | None = None
    source: ObservationSource | MetricSource
    function: Id
    args: dict[Id, JsonValue] = Field(default_factory=dict)
    unit: Text | None = None
    missing: Id | None = None


class Scenario(Document):
    kind: Literal["scenario"]
    metadata: Metadata
    target: Target
    limits: Limits
    defaults: Defaults = Field(default_factory=Defaults)
    interfaces: dict[Id, Interface] = Field(default_factory=dict)
    requirements: tuple[ExtraRequirement, ...] = ()
    variables: dict[Id, JsonValue] = Field(default_factory=dict)
    sequences: dict[Id, Sequence] = Field(default_factory=dict)
    setup: tuple[Step, ...] = ()
    tests: Annotated[tuple[ScenarioTest, ...], Field(min_length=1, max_length=100)]
    metrics: tuple[Metric, ...] = ()
    teardown: tuple[Step, ...] = ()
