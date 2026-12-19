"""Semantic checks over the typed DSL, without running a single DUT operation."""

from dataclasses import dataclass, field
from graphlib import CycleError, TopologicalSorter

from crat_contracts import hardware as hw
from crat_contracts import scenario as dsl

from .requirements import Requirements
from .source import Address, Source
from .values import Names, Value, condition, literal, quantity, resolve


@dataclass(frozen=True)
class Background:
    operation: str
    endpoints: tuple[str, ...]
    path: Address = field(compare=False)


@dataclass
class Scope:
    names: Names
    observations: Names = field(default_factory=dict[str, Value])
    ids: set[str] = field(default_factory=set[str])
    active: dict[str, Background] = field(default_factory=dict[str, Background])

    def branch(self) -> "Scope":
        return Scope(
            self.names.copy(), self.observations.copy(), self.ids.copy(), self.active.copy()
        )


class Analyzer:
    def __init__(self, doc: dsl.Scenario, source: Source, *, for_execution: bool = False):
        self.for_execution = for_execution
        self.in_test = False
        self.in_iteration = False
        self.doc = doc
        self.source = source
        self.hardware = Requirements(doc, source)
        self.results: dict[str, Names] = {}
        self.visited = 0

    def _save(self, scope: Scope, name: str, value: Value, path: Address) -> None:
        if name in scope.observations:
            self.source.fail(path, "duplicate_measurement", name)
        scope.observations[name] = value
        scope.names[f"iteration.{name}"] = value

    def _background(self, step: dsl.Step, scope: Scope, path: Address) -> None:
        args = step.args
        if not isinstance(args, dsl.Handle):
            return
        handle = args.handle
        operation = step.operation.rsplit(".", 1)[0]
        if isinstance(args, (dsl.ReceiveArgs, dsl.CaptureArgs, dsl.PwmArgs)):
            if handle in scope.active:
                self.source.fail((*path, "handle"), "duplicate_handle", handle)
            endpoints = (
                (args.interface,)
                if isinstance(args, dsl.ReceiveArgs)
                else (args.pins if isinstance(args, dsl.CaptureArgs) else (args.pin,))
            )
            for other in scope.active.values():
                if other.operation == operation and set(endpoints).intersection(other.endpoints):
                    self.source.fail(path, "resource_conflict", f"{operation}: {endpoints}")
            scope.active[handle] = Background(operation, endpoints, (*path, "handle"))
        else:
            entry = scope.active.pop(handle, None)
            if not entry or entry.operation != operation:
                self.source.fail(
                    (*path, "handle"),
                    "invalid_handle",
                    f"Нет активной операции {operation} с именем {handle}",
                )
            if isinstance(step, dsl.CaptureStopStep):
                self._save(
                    scope,
                    step.args.save_as,
                    Value("trace", pins=entry.endpoints),
                    (*path, "save_as"),
                )

    def _call(self, step: dsl.CallStep, scope: Scope, path: Address) -> None:
        name = step.args.sequence
        seq = self.doc.sequences[name]
        local = Scope(
            {k: v for k, v in scope.names.items() if not k.startswith(("params.", "iteration."))}
        )
        for key, kind in seq.parameters.items():
            local.names[f"params.{key}"] = resolve(
                self.source, (*path, "args", key), step.args.args[key], scope.names, kind
            )
        # Outer handles occupy resources but are not addressable by a callee.
        local.active = {f"@{k}": v for k, v in scope.active.items()}
        self.block(seq.steps, ("sequences", name, "steps"), local)
        self.closed(local)
        if not step.id:
            # Anonymous call paths are journal addresses, not valid identifiers in expressions.
            return
        for key, value in local.observations.items():
            self._save(scope, f"{step.id}.{key}", value, path)
            if self.for_execution and f"iteration.{key}" not in local.names:
                # A measurement in just one branch remains visible to result/metric lookup,
                # but a caller cannot require an absent value unconditionally.
                scope.names.pop(f"iteration.{step.id}.{key}")

    def block(self, steps: tuple[dsl.Step, ...], path: Address, scope: Scope) -> None:
        for i, step in enumerate(steps):
            p = (*path, i, step.operation)
            self.visited += 1
            if self.visited > 200000:
                self.source.fail(
                    p, "analysis_limit", "Слишком много раскрытых шагов во всех ветвях"
                )
            if step.id:
                if step.id in scope.ids:
                    self.source.fail((*path, i, "id"), "duplicate_step", step.id)
                scope.ids.add(step.id)
            if step.on_timeout and not isinstance(
                step, (dsl.WaitEventStep, dsl.ReceiveWaitStep, dsl.SendStep)
            ):
                self.source.fail(
                    (*path, i, "on_timeout"), "timeout_policy", "У операции нет ожидания ответа"
                )
            if self.for_execution:
                action = step.operation if isinstance(step.args, dsl.ExitArgs) else step.on_timeout
                if (action == "skip_iteration" and not self.in_iteration) or (
                    action == "skip_test" and not self.in_test
                ):
                    at = p if isinstance(step.args, dsl.ExitArgs) else (*path, i, "on_timeout")
                    self.source.fail(at, "exit_scope", f"{action} недоступен на этом этапе")
            if isinstance(step, dsl.CallStep):
                self._call(step, scope, p)
            elif isinstance(step, dsl.BranchStep):
                condition(self.source, (*p, "condition"), step.args.condition, scope.names)
                left, right = scope.branch(), scope.branch()
                self.block(step.args.then, (*p, "then"), left)
                self.block(step.args.otherwise, (*p, "else"), right)
                if left.active != right.active:
                    self.source.fail(
                        p, "branch_handles", "После ветвей различаются активные операции"
                    )
                scope.active = left.active
                scope.ids.update(left.ids, right.ids)
                scope.names.update({k: v for k, v in left.names.items() if right.names.get(k) == v})
                for key, value in (left.observations | right.observations).items():
                    if left.observations.get(key, value) != right.observations.get(key, value):
                        self.source.fail(p, "branch_type", key)
                    scope.observations[key] = value
            elif isinstance(step, dsl.RepeatStep):
                active = scope.active.copy()
                self.block(step.args.steps, (*p, "steps"), scope)
                if active != scope.active:
                    self.source.fail(p, "loop_handles", "Цикл меняет набор активных операций")
            else:
                self._background(step, scope, p)
                self._operation(step, scope, p)
            if step.id:
                for suffix in ("start", "end"):
                    self._save(scope, f"{step.id}.{suffix}", Value("time"), p)

    def _operation(self, step: dsl.Step, scope: Scope, p: Address) -> None:
        args = step.args
        names = scope.names
        for active in scope.active.values():
            if isinstance(args, (dsl.PulseArgs, dsl.WriteArgs)) and active.operation == "pwm":
                if args.pin in active.endpoints:
                    self.source.fail((*p, "pin"), "resource_conflict", f"{args.pin} занят ШИМ")
            if isinstance(args, dsl.EventArgs) and active.operation == "gpio.capture":
                if args.pin in active.endpoints:
                    self.source.fail((*p, "pin"), "resource_conflict", f"{args.pin} занят захватом")
            if (
                isinstance(step, (dsl.ConfigureStep, dsl.FlushStep))
                and active.operation == "uart.receive"
            ):
                if step.args.interface in active.endpoints:
                    self.source.fail(
                        (*p, "interface"), "resource_conflict", "Приём UART ещё активен"
                    )
        if isinstance(args, dsl.Port):
            self.hardware.uart(
                args.interface,
                (*p, "interface"),
                args if isinstance(args, dsl.UartConfig) else None,
            )
        if isinstance(args, dsl.SendArgs):
            if isinstance(args.data, str):
                value = resolve(self.source, (*p, "data"), args.data, names)
                if value.literal == "":
                    self.source.fail((*p, "data"), "empty_uart", "Пустая передача UART")
                if value.kind not in ("string", "bytes") and "${" in args.data:
                    self.source.fail((*p, "data"), "type", "Нужна строка или байты")
            if args.timeout is not None:
                quantity(self.source, (*p, "timeout"), args.timeout, names)
        if isinstance(args, dsl.ReceiveArgs) and args.until is not None:
            delimiter = resolve(self.source, (*p, "until"), args.until, names, "string")
            if delimiter.literal == "":
                self.source.fail((*p, "until"), "empty_uart", "Пустой разделитель UART")
        if isinstance(args, (dsl.TimePoint, dsl.WaitArgs)):
            point, base = (
                (args, p) if isinstance(args, dsl.TimePoint) else (args.deadline, (*p, "deadline"))
            )
            if names.get("iteration." + point.after) != Value("time"):
                self.source.fail((*base, "after"), "unknown_event", point.after)
            quantity(self.source, (*base, "offset"), point.offset, names, zero=True)
        if isinstance(args, dsl.DelayArgs):
            quantity(self.source, (*p, "duration"), args.duration, names)
        if isinstance(args, (dsl.ReadArgs, dsl.WriteArgs)):
            cap = "digital_input"
            if isinstance(args, dsl.WriteArgs):
                cap = "digital_output"
                resolve(self.source, (*p, "value"), args.value, names, "boolean")
            elif isinstance(args, dsl.EventArgs):
                cap = "edge_detection"
                quantity(self.source, (*p, "timeout"), args.timeout, names)
                self._save(scope, args.save_as + ".received", Value("boolean"), (*p, "save_as"))
            self.hardware.add(hw.PinNeed(capability=cap, pins=(args.pin,)), (*p, "pin"))
        if isinstance(args, dsl.CaptureArgs):
            if len(args.pins) == 1 and args.sample_rate is None and args.max_channel_skew is None:
                self.hardware.add(
                    hw.PinNeed(capability="edge_detection", pins=args.pins), (*p, "pins")
                )
            else:
                rate = (
                    quantity(self.source, (*p, "sample_rate"), args.sample_rate, names, "frequency")
                    if args.sample_rate
                    else None
                )
                skew = (
                    quantity(
                        self.source,
                        (*p, "max_channel_skew"),
                        args.max_channel_skew,
                        names,
                        zero=True,
                    )
                    if args.max_channel_skew
                    else None
                )
                self.hardware.add(
                    hw.CaptureNeed(
                        capability="logic_capture",
                        pins=args.pins,
                        min_sample_rate_hz=rate,
                        max_channel_skew_ns=skew,
                    ),
                    (*p, "pins"),
                )
        if isinstance(args, (dsl.PulseArgs, dsl.PwmArgs)):
            quantity(self.source, (*p, "tolerance"), args.tolerance, names, zero=True)
            if isinstance(args, dsl.PulseArgs):
                duration = quantity(self.source, (*p, "duration"), args.duration, names)
                self.hardware.add(
                    hw.PulseNeed(
                        capability="pulse_generation", pins=(args.pin,), duration_ns=duration
                    ),
                    (*p, "pin"),
                )
            else:
                rate = quantity(self.source, (*p, "frequency"), args.frequency, names, "frequency")
                quantity(
                    self.source, (*p, "duty_cycle"), args.duty_cycle, names, "percent", zero=True
                )
                self.hardware.add(
                    hw.GenerationNeed(
                        capability="pwm_generation", pins=(args.pin,), frequency_hz=rate
                    ),
                    (*p, "pin"),
                )
        if isinstance(args, dsl.ReadArgs):
            kind = "event" if isinstance(args, dsl.EventArgs) else "boolean"
            self._save(scope, args.save_as, Value(kind, pins=(args.pin,)), (*p, "save_as"))
        if isinstance(args, dsl.WaitArgs):
            self._save(scope, args.save_as, Value("bytes"), (*p, "save_as"))
        if isinstance(args, dsl.LogArgs):
            resolve(self.source, (*p, "message"), args.message, names)
        if isinstance(args, dsl.ExitArgs):
            resolve(self.source, (*p, "reason"), args.reason, names)

    def closed(self, scope: Scope) -> None:
        for handle, background in scope.active.items():
            if not handle.startswith("@"):
                self.source.fail(background.path, "open_handle", f"Не завершена операция {handle}")

    def validate(self) -> tuple[str, ...]:
        names = {f"scenario.{k}": literal(v) for k, v in self.doc.variables.items()}
        names["target.platform"] = Value("string", self.doc.target.platform)
        root = Scope(names)
        self.block(self.doc.setup, ("setup",), root)
        for i, test in enumerate(self.doc.tests):
            p = ("tests", i)
            if test.id in self.results:
                self.source.fail((*p, "id"), "duplicate_test", test.id)
            if test.when is not None:
                condition(self.source, (*p, "when"), test.when, names)
            local = Scope(names.copy())
            local.active = {f"@{key}": value for key, value in root.active.items()}
            local.names.update({f"test.{k}": literal(v) for k, v in test.variables.items()})
            self.in_test = True
            self.block(test.setup, (*p, "setup"), local)
            self.in_iteration = True
            setup_handles = local.active.copy()
            self.block(test.before_each, (*p, "before_each"), local)
            self.block(test.steps, (*p, "steps"), local)
            self.block(test.after_each, (*p, "after_each"), local)
            if (
                test.iterations or self.doc.defaults.iterations
            ) > 1 and local.active != setup_handles:
                self.source.fail(
                    (*p, "steps"), "iteration_handles", "Повтор меняет набор активных операций"
                )
            self.in_iteration = False
            self.block(test.teardown, (*p, "teardown"), local)
            self.in_test = False
            self.closed(local)
            self.results[test.id] = local.observations
            names.update(
                {f"results.{test.id}.{key}": value for key, value in local.observations.items()}
            )
        self.block(self.doc.teardown, ("teardown",), root)
        self.closed(root)
        return metrics(self.doc, self.source, self.results)


AGGREGATES = {"min", "max", "mean", "median", "stddev", "percentile", "success_rate"}


def metrics(doc: dsl.Scenario, source: Source, results: dict[str, Names]) -> tuple[str, ...]:
    indices = {metric.id: i for i, metric in enumerate(doc.metrics)}
    graph = TopologicalSorter[str]()
    for i, metric in enumerate(doc.metrics):
        p = ("metrics", i)
        if indices[metric.id] != i:
            source.fail(("metrics", indices[metric.id], "id"), "duplicate_metric", metric.id)
        if metric.function in AGGREGATES and not metric.missing:
            source.fail((*p, "missing"), "missing_policy", "Укажите правило обработки пропусков")
        ref = metric.source
        if isinstance(ref, dsl.MetricSource):
            if ref.metric not in indices:
                source.fail((*p, "source", "metric"), "unknown_metric", ref.metric)
            graph.add(metric.id, ref.metric)
            continue
        graph.add(metric.id)
        if ref.test not in results:
            source.fail((*p, "source", "test"), "unknown_test", ref.test)
        observed = results[ref.test]
        if ref.measurement not in observed:
            source.fail((*p, "source", "measurement"), "unknown_measurement", ref.measurement)
        measurement = observed[ref.measurement]
        if metric.function in {"uart_line", "bytes_equal"} and measurement.kind != "bytes":
            source.fail((*p, "source", "measurement"), "metric_type", "Ожидаются байты UART")
        if metric.function in {"gpio_window", "edge_delay", "edge_skew", "pwm_stats"}:
            if measurement.kind != "trace":
                source.fail((*p, "source", "measurement"), "metric_type", "Ожидается запись GPIO")
        if metric.function == "gpio_window":
            pin = metric.args.get("pin")
            if pin not in measurement.pins:
                source.fail((*p, "args", "pin"), "metric_pin", "Вывод отсутствует в записи")
            prefix = ref.measurement.rpartition(".")[0]
            for key, kind in (("sample", "boolean"), ("anchor", "time")):
                name = str(metric.args.get(key, ""))
                item = observed.get(name)
                if item is None or item.kind != kind:
                    source.fail((*p, "args", key), "unknown_measurement", name)
                step_name = name.rpartition(".")[0] if key == "anchor" else name
                if step_name.rpartition(".")[0] != prefix:
                    source.fail((*p, "args", key), "metric_call", "Данные из другого вызова")
                if key == "sample" and pin not in item.pins:
                    source.fail((*p, "args", key), "metric_pin", "Отсчёт с другого вывода")
            for key in ("at", "stable_for"):
                quantity(source, (*p, "args", key), metric.args.get(key), {}, zero=key == "at")
    try:
        return tuple(graph.static_order())
    except CycleError as error:
        cycle: list[str] = error.args[1]
        source.fail(
            ("metrics", indices[cycle[0]], "source", "metric"), "metric_cycle", " → ".join(cycle)
        )
