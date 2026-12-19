"""Boolean GPIO observations for direct reads and complete event windows."""

from dataclasses import dataclass

from crat_contracts import scenario as dsl
from crat_scenario import ParsedScenario
from crat_scenario.values import literal, quantity

from .functions import Outcome
from .journal import Records
from .observations import Sample, Trace


@dataclass(frozen=True)
class DigitalPlan:
    pin: str
    name: str
    position: int
    edge: str | None = None
    timeout_ns: int = 0


def plan_digital(
    parsed: ParsedScenario, test: dsl.ScenarioTest, metric: dsl.Metric, name: str
) -> DigitalPlan:
    if metric.args or metric.unit is not None or metric.missing is not None:
        raise ValueError(f"{metric.id}: identity ожидает одиночное логическое наблюдение")
    variables = {f"scenario.{key}": literal(value) for key, value in parsed.model.variables.items()}
    for i, step in enumerate(test.steps):
        if isinstance(step, dsl.ReadStep) and step.args.save_as == name:
            return DigitalPlan(step.args.pin, name, i)
        if isinstance(step, dsl.WaitEventStep) and step.args.save_as + ".received" == name:
            event = step.args
            timeout = quantity(parsed.source, (), event.timeout, variables)
            return DigitalPlan(event.pin, event.save_as, i, event.edge, timeout)
    raise ValueError(f"{metric.id}: требуется gpio.read или wait_event.received в теле теста")


def observe(records: Records, test: str, iteration: int, plan: DigitalPlan) -> Outcome:
    key = (test, iteration, plan.name)
    if plan.edge is None:
        sample = records.read(Sample, key, "gpio.read", "digital_input", plan.pin)
        if records.measurements[key].status != "completed" or not sample.quality.complete:
            raise ValueError("incomplete_sample")
        return Outcome(status="ok", value=sample.value)
    trace = records.read(Trace, key, "wait_event", "edge_detection", plan.pin)
    bound = trace.quality.timing_uncertainty_ns
    if bound is None:
        raise ValueError("unknown_precision")
    trace.require_complete_through(trace.end_ns)
    level = trace.initial
    matched = None
    for edge in trace.edges:
        if edge.level == level:
            raise ValueError("invalid_edge_sequence")
        level = edge.level
        if matched is None and (plan.edge == "both" or level == (plan.edge == "rising")):
            matched = edge.at_ns
    elapsed = trace.end_ns - trace.start_ns
    status = records.measurements[key].status
    if matched is None:
        if status != "timeout" or elapsed < plan.timeout_ns:
            raise ValueError("short_event_window")
        if elapsed - bound < plan.timeout_ns:
            return Outcome(status="uncertain", reason="event_boundary")
        return Outcome(status="ok", value=False)
    if status != "completed" or matched - trace.start_ns > plan.timeout_ns:
        raise ValueError("wrong_event_status")
    if matched - trace.start_ns + bound > plan.timeout_ns:
        return Outcome(status="uncertain", reason="event_boundary")
    return Outcome(status="ok", value=True)
