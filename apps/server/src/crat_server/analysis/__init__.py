"""Versioned first-lab analysis over a saved run, independent of grading."""

import hashlib
from dataclasses import dataclass, replace
from typing import Any, Literal

from pydantic import ValidationError

from crat_contracts import scenario as dsl
from crat_contracts.attempts import AnalysisVersion
from crat_contracts.bundle import report_digest
from crat_contracts.common import Contract
from crat_scenario import ParsedScenario
from crat_scenario.values import quantity

from .digital import DigitalPlan, observe, plan_digital
from .functions import GpioWindow as GpioWindow
from .functions import Outcome, gpio_window, uart_line
from .journal import Journal, Records
from .observations import Reception, Sample, Trace, Transmission
from .series import REDUCTIONS, reduce_series, validate_reduction
from .signals import FUNCTIONS, Acquisition, calculate_signal, plan_signal

VERSIONS = {
    name: AnalysisVersion(function=name, version="1.0.0") for name in ("gpio_window", "uart_line")
}
# The online grading path accepts only algorithms supported by its rubric engine.
SINGLE_VERSIONS = VERSIONS | FUNCTIONS
REPLAY_VERSIONS = (
    SINGLE_VERSIONS
    | REDUCTIONS
    | {"identity": AnalysisVersion(function="identity", version="1.0.0")}
)


class MetricResult(Outcome):
    id: str
    test: str
    iteration: int
    measurement: str
    algorithm: AnalysisVersion


class Analysis(Contract):
    scenario_sha256: str
    image_sha256: str
    run_sha256: str | None = None
    status: Literal["ok", "technical_error", "uncertain", "aborted", "limit_exceeded"]
    error: str | None
    metrics: tuple[MetricResult, ...]

    def get(self, name: str, iteration: int = 1) -> MetricResult:
        for metric in self.metrics:
            if metric.id == name and metric.iteration == iteration:
                return metric
        raise KeyError((name, iteration))


@dataclass(frozen=True)
class Plan:
    metric: dsl.Metric
    source: dsl.ObservationSource
    call: str
    position: int
    tx: str
    interface: str
    iterations: int
    timeout: int = 0
    policy: dsl.Action = "continue"
    pin: str = ""
    sample: str = ""
    at: int = 0
    duration: int = 0
    acquisition: Acquisition | None = None
    digital: DigitalPlan | None = None


def _plan(parsed: ParsedScenario, metric: dsl.Metric) -> Plan:
    """Resolve timings and signal names from the scenario, never from test identifiers."""
    source = metric.source
    if metric.function not in REPLAY_VERSIONS or not isinstance(source, dsl.ObservationSource):
        raise ValueError(f"Не поддерживается метрика {metric.id} ({metric.function})")
    doc = parsed.model
    test = next(t for t in doc.tests if t.id == source.test)
    if metric.function == "identity":
        digital = plan_digital(parsed, test, metric, source.measurement)
        return Plan(
            metric,
            source,
            "",
            digital.position,
            "",
            "",
            test.iterations or doc.defaults.iterations,
            digital=digital,
        )
    if metric.function in REDUCTIONS:
        raise ValueError(f"{metric.id}: агрегат ожидает ссылку на метрику")
    prefix, _, name = source.measurement.rpartition(".")
    if metric.function in FUNCTIONS:
        collection = test.steps
        call_index = None
        if prefix:
            for index, step in enumerate(test.steps):
                if isinstance(step, dsl.CallStep) and step.id == prefix:
                    collection = doc.sequences[step.args.sequence].steps
                    call_index = index
                    break
            else:
                raise ValueError(f"Неизвестный вызов {prefix}")
        signal = plan_signal(parsed, metric, collection, name)
        if prefix and signal.tx:
            signal = replace(signal, tx=f"{prefix}.{signal.tx}")
        return Plan(
            metric,
            source,
            prefix,
            signal.position if call_index is None else call_index,
            signal.tx,
            signal.interface,
            test.iterations or doc.defaults.iterations,
            policy=signal.policy,
            acquisition=signal,
        )
    for index, step in enumerate(test.steps):
        if isinstance(step, dsl.CallStep) and step.id == prefix:
            position = index
            steps = doc.sequences[step.args.sequence].steps
            break
    else:
        raise ValueError(f"{metric.id} требует измерения внутри именованного вызова")
    sends = [s for s in steps if isinstance(s, dsl.SendStep)]
    if len(sends) != 1 or not sends[0].id:
        raise ValueError(f"{metric.id} требует одной именованной передачи UART")
    tx = sends[0]
    base = Plan(
        metric,
        source,
        prefix,
        position,
        f"{prefix}.{tx.id}",
        tx.args.interface,
        test.iterations or doc.defaults.iterations,
    )
    if metric.function == "uart_line":
        for wait in steps:
            if not isinstance(wait, dsl.ReceiveWaitStep) or wait.args.save_as != name:
                continue
            point = wait.args.deadline
            if (
                point.after != f"{tx.id}.end"
                or metric.args
                or not any(
                    isinstance(s, dsl.ReceiveStartStep)
                    and s.args.handle == wait.args.handle
                    and s.args.interface == base.interface
                    and s.args.until == "\r\n"
                    for s in steps
                )
            ):
                break
            timeout = quantity(parsed.source, (), point.offset, {}, zero=True)
            return replace(base, timeout=timeout, policy=wait.on_timeout or "continue")
        raise ValueError(f"{metric.id} требует приёма CR LF со сроком от конца передачи")
    args = metric.args
    if args.get("anchor") != base.tx + ".end" or set(args) != {
        "at",
        "stable_for",
        "pin",
        "sample",
        "anchor",
    }:
        raise ValueError(f"Неверные аргументы gpio_window для {metric.id}")
    at = quantity(parsed.source, (), args["at"], {}, zero=True)
    duration = quantity(parsed.source, (), args["stable_for"], {})
    return replace(base, pin=str(args["pin"]), sample=str(args["sample"]), at=at, duration=duration)


def _calculate(records: Records, plan: Plan, iteration: int) -> Outcome:
    test = plan.source.test
    if plan.digital is not None:
        return observe(records, test, iteration, plan.digital)
    key = (test, iteration, plan.source.measurement)
    if plan.acquisition is not None:
        return calculate_signal(records, key, plan.acquisition)
    tx = records.read(Transmission, (test, iteration, plan.tx), "uart.send", "uart", plan.interface)
    if plan.metric.function == "gpio_window":
        trace = records.read(Trace, key, "gpio.capture.stop", "edge_detection", plan.pin)
        sample = records.read(
            Sample, (test, iteration, plan.sample), "gpio.read", "digital_input", plan.pin
        )
        return gpio_window(tx, trace, sample, plan.at, plan.duration)
    rx = records.read(Reception, key, "uart.receive.wait", "uart", plan.interface)
    raw_late = records.measurements[key].late
    late = Reception.model_validate(raw_late) if raw_late is not None else None
    return uart_line(tx, rx, plan.timeout, late)


def metric_plans(parsed: ParsedScenario) -> list[Plan]:
    """Resolve the same measurement and timing requirements before and after a run."""
    definitions = {m.id: m for m in parsed.model.metrics}
    plans: list[Plan] = []
    for name in parsed.metric_order:
        metric = definitions[name]
        if isinstance(metric.source, dsl.MetricSource):
            validate_reduction(metric, definitions[metric.source.metric].function)
        else:
            plans.append(_plan(parsed, metric))
    if not plans:
        raise ValueError("Сценарий не содержит метрик")
    return plans


def scalar_algorithms(parsed: ParsedScenario) -> dict[str, AnalysisVersion]:
    """Only explicit reductions of repeated observations can appear in a rubric."""
    plans = metric_plans(parsed)
    aggregated = {
        metric.source.metric
        for metric in parsed.model.metrics
        if isinstance(metric.source, dsl.MetricSource)
    }
    repeated = {p.metric.id for p in plans if p.iterations > 1}
    if repeated - aggregated:
        raise ValueError("Для повторных наблюдений требуется агрегат")
    return {m.id: REPLAY_VERSIONS[m.function] for m in parsed.model.metrics if m.id not in repeated}


def analyze(parsed: ParsedScenario, data: dict[str, Any]) -> Analysis:
    journal = Journal.model_validate(data)
    digest = hashlib.sha256(parsed.source.text.encode()).hexdigest()
    if (
        journal.scenario != parsed.model.metadata.id
        or digest != journal.scenario_sha256
        or journal.requirements != parsed.requirements
    ):
        raise ValueError("Отчёт не соответствует сценарию или требованиям")
    records = Records(journal)
    if any(
        item is not None and ("block_sizes" in item or item.get("timestamp_granularity") == "block")
        for step in journal.steps
        for item in (step.reading, step.late)
    ):
        # Local CP2102 captures are diagnostic only, even when replayed with another rubric.
        return Analysis(
            status="technical_error",
            error="uncalibrated_uart",
            metrics=(),
            run_sha256=report_digest(data),
            scenario_sha256=digest,
            image_sha256=journal.image_sha256,
        )
    plans = metric_plans(parsed)
    # Determine skip causes independently of the declaration order of metrics.
    causes: dict[tuple[str, int], tuple[int, Outcome]] = {}
    outcomes: dict[tuple[str, int], Outcome] = {}
    for plan in plans:
        for i in range(1, plan.iterations + 1):
            try:
                outcome = _calculate(records, plan, i)
            except ValidationError:
                outcome = Outcome(status="technical_error", reason="invalid_record")
            except ValueError as exc:
                outcome = Outcome(status="technical_error", reason=str(exc))
            outcomes[plan.metric.id, i] = outcome
            if outcome.status in ("timeout", "uncertain") and plan.policy in (
                "skip_test",
                "skip_iteration",
            ):
                wait = records.measurements[plan.source.test, i, plan.source.measurement]
                if wait.status == "timeout" and wait.detail == plan.policy:
                    # Only a *proven* timeout may justify a later zero in the rubric.
                    missing = Outcome(
                        status="skipped" if outcome.status == "timeout" else "uncertain",
                        reason=plan.metric.id,
                    )
                    causes[plan.source.test, i] = (plan.position, missing)
                    if plan.policy == "skip_test":
                        for rest in range(i + 1, plan.iterations + 1):
                            causes[plan.source.test, rest] = (-1, missing)

    results: list[MetricResult] = []
    for plan in plans:
        for i in range(1, plan.iterations + 1):
            test = plan.source.test
            outcome = outcomes[plan.metric.id, i]
            call = records.calls.get((test, i, plan.call))
            cause = causes.get((test, i))
            if cause and cause[0] < plan.position:
                explicit = call is not None and call.status == "skipped"
                omitted_iteration = cause[0] == -1 and call is None
                if (explicit or omitted_iteration) and (
                    test,
                    i,
                    plan.source.measurement,
                ) not in records.measurements:
                    outcome = cause[1]
                else:
                    outcome = Outcome(status="technical_error", reason="inconsistent_skip")
            elif call and call.status == "skipped":
                outcome = Outcome(status="technical_error", reason="unconfirmed_skip")
            results.append(
                MetricResult(
                    id=plan.metric.id,
                    test=test,
                    iteration=i,
                    measurement=plan.source.measurement,
                    algorithm=REPLAY_VERSIONS[plan.metric.function],
                    **outcome.model_dump(),
                )
            )
    by_id = {m.id: m for m in parsed.model.metrics}
    groups: dict[str, list[Outcome]] = {}
    for row in results:
        groups.setdefault(row.id, []).append(row)
    for name in parsed.metric_order:
        metric = by_id[name]
        if not isinstance(metric.source, dsl.MetricSource):
            continue
        original = by_id[metric.source.metric]
        if not isinstance(original.source, dsl.ObservationSource):
            raise ValueError(f"{name}: исходная серия не является наблюдением")
        outcome = reduce_series(metric, original.function, groups[original.id])
        results.append(
            MetricResult(
                id=name,
                test=original.source.test,
                iteration=1,
                measurement=original.id,
                algorithm=REPLAY_VERSIONS[metric.function],
                **outcome.model_dump(),
            )
        )
    status = journal.status
    if status == "completed":
        if any(r.status == "technical_error" for r in results):
            status = "technical_error"
        elif any(r.status == "uncertain" for r in results):
            status = "uncertain"
        else:
            status = "ok"
    return Analysis(
        status=status,
        run_sha256=report_digest(data),
        scenario_sha256=digest,
        image_sha256=journal.image_sha256,
        metrics=tuple(results),
        error=journal.error,
    )
