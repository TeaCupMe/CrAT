"""Run the first laboratory's validated DSL against pinned instrument interfaces."""

import hashlib
from dataclasses import replace
from typing import Protocol

from crat_contracts import scenario as dsl
from crat_scenario import ParsedScenario
from crat_scenario.hardware import get_platform

from .bench import Bench
from .instruments import DriverError, Transmission
from .report import RunReport, StepResult, TestResult
from .steps import MissingObservation, Operations, Scope, ns

_PRIORITY = {"continue": 0, "skip_iteration": 1, "skip_test": 2, "abort_scenario": 3}


class ExecutionObserver(Protocol):
    def prepared(self) -> None: ...
    def executing(self) -> None: ...
    def iteration(self, test: str, number: int) -> None: ...
    def check(self) -> None: ...


def _merge(current: dsl.Action, cleanup: dsl.Action) -> dsl.Action:
    return cleanup if _PRIORITY[cleanup] > _PRIORITY[current] else current


class _Execution:
    def __init__(
        self, doc: dsl.Scenario, bench: Bench, report: RunReport, observer: ExecutionObserver | None
    ):
        self.observer = observer
        self.doc = doc
        self.bench = bench
        self.report = report
        self.clock = bench.clock
        self.ops = Operations(bench, report.start_ns + ns(doc.limits.timeout))
        self._anonymous: set[tuple[str | None, int, str]] = set()
        self.test: str | None = None
        self.iteration = 0

    def reset(self) -> None:
        if self.observer:
            self.observer.check()
        if self.clock.now_ns >= self.ops.deadline:
            raise TimeoutError("Исчерпан лимит времени сценария")
        self.bench.reset()
        self.report.resets += 1
        self.ops.wait(self.clock.now_ns + ns(self.doc.defaults.startup_delay))

    def call(self, args: dsl.CallArgs, parent: Scope, record: StepResult) -> dsl.Action:
        child = parent.child(args, record.path)
        try:
            action = self.block(self.doc.sequences[args.sequence].steps, child, record.phase)
            local = record.path.removeprefix(parent.prefix)
            if local.startswith("@"):
                return action
            for key, value in child.names.items():
                if key.startswith("iteration."):
                    parent.names[f"iteration.{local}.{key.removeprefix('iteration.')}"] = value
            return action
        finally:
            child.cancel()

    def repeat(self, args: dsl.RepeatArgs, parent: Scope, record: StepResult) -> dsl.Action:
        # Reuse active handles, but never read a conditional observation from an earlier pass.
        for number in range(1, args.count + 1):
            local = replace(parent, names=parent.names.copy(), prefix=f"{record.path}[{number}].")
            action = self.block(args.steps, local, record.phase)
            if action != "continue" or number == args.count:
                parent.names.update(local.names)
                return action
        raise ValueError("Число повторений должно быть положительным")

    def block(self, steps: tuple[dsl.Step, ...], scope: Scope, phase: str) -> dsl.Action:
        action: dsl.Action = "continue"
        for index, step in enumerate(steps):
            if self.observer:
                self.observer.check()
            path = scope.prefix + (step.id or f"@{index}")
            if not step.id:
                address = (self.test, self.iteration, path)
                if address in self._anonymous:
                    # Nested branches and hooks both restart local indexing at zero.
                    path += f"#{len(self.report.steps)}"
                self._anonymous.add(address)
            now = self.clock.now_ns
            result = StepResult(self.test, self.iteration, phase, step.operation, path, now, now)
            self.report.steps.append(result)
            if action != "continue":
                result.status = "skipped"
                result.detail = action
                continue
            try:
                if self.report.operations >= self.doc.limits.max_operations:
                    raise TimeoutError("Исчерпан лимит операций")
                if now >= self.ops.deadline:
                    raise TimeoutError("Исчерпан лимит времени сценария")
                self.report.operations += 1
                if isinstance(step, dsl.CallStep):
                    action = self.call(step.args, scope, result)
                elif isinstance(step, dsl.BranchStep):
                    selected = scope.matches(step.args.condition)
                    result.detail = "then" if selected else "else"
                    branch = step.args.then if selected else step.args.otherwise
                    action = self.block(branch, scope, phase)
                elif isinstance(step, dsl.RepeatStep):
                    action = self.repeat(step.args, scope, result)
                elif isinstance(step, dsl.ResetStep):
                    self.reset()
                else:
                    action = self.ops.perform(step, scope, result)
                if action != "continue" and isinstance(
                    step, (dsl.BranchStep, dsl.RepeatStep, dsl.CallStep)
                ):
                    result.status = "interrupted"
                    result.detail = action
                if step.id:
                    # Sending may return after the last byte. Anchor at the instrument timestamp.
                    tx = result.reading if isinstance(result.reading, Transmission) else None
                    scope.names[f"iteration.{step.id}.start"] = tx.start_ns if tx else now
                    scope.names[f"iteration.{step.id}.end"] = tx.end_ns if tx else self.clock.now_ns
            except (DriverError, TimeoutError, ValueError) as exc:
                result.status = "failed"
                result.detail = str(exc)
                raise
            finally:
                if isinstance(result.reading, Transmission):
                    self.report.transmissions += 1
                result.end_ns = self.clock.now_ns
        return action

    def run_test(self, test: dsl.ScenarioTest, root: Scope) -> dsl.Action:
        result = TestResult(test.id)
        self.report.tests.append(result)
        self.test, self.iteration = test.id, 0
        defaults = self.doc.defaults
        reset = test.reset or defaults.reset
        local = Scope(root.names.copy())
        local.names.update({f"test.{k}": v for k, v in test.variables.items()})
        try:
            if reset == "before_test":
                self.reset()
            action = self.block(test.setup, local, "test.setup")
            initial = local.names.copy()
            setup_handles = (
                frozenset(local.receivers) | frozenset(local.captures) | frozenset(local.waves)
            )
            for iteration in range(1, (test.iterations or defaults.iterations) + 1):
                if action != "continue":
                    break
                self.iteration = result.iterations = iteration
                if self.observer:
                    self.observer.iteration(test.id, iteration)
                local.names = initial.copy()
                if reset == "before_iteration":
                    self.reset()
                action = self.block(test.before_each, local, "before_each")
                if action == "continue":
                    action = self.block(test.steps, local, "steps")
                action = _merge(action, self.block(test.after_each, local, "after_each"))
                if action == "skip_iteration":
                    local.cancel(keep=setup_handles)
                    action = "continue"
            action = _merge(action, self.block(test.teardown, local, "test.teardown"))
            result.status = "completed" if action == "continue" else action
            for key, value in local.names.items():
                if key.startswith("iteration."):
                    root.names[f"results.{test.id}.{key.removeprefix('iteration.')}"] = value
            return action
        finally:
            local.cancel()
            self.test, self.iteration = None, 0

    @staticmethod
    def enabled(test: dsl.ScenarioTest, root: Scope) -> bool:
        try:
            return test.when is None or root.matches(test.when)
        except MissingObservation:
            # A skipped dependency cannot authorize a dependent test.
            return False

    def run(self) -> None:
        root = Scope({f"scenario.{k}": v for k, v in self.doc.variables.items()})
        root.names["target.platform"] = self.doc.target.platform
        try:
            action = self.block(self.doc.setup, root, "scenario.setup")
            for test in self.doc.tests:
                if action == "abort_scenario" or not self.enabled(test, root):
                    self.report.tests.append(TestResult(test.id, status="skipped"))
                else:
                    action = self.run_test(test, root)
            action = _merge(action, self.block(self.doc.teardown, root, "scenario.teardown"))
            self.report.status = "aborted" if action == "abort_scenario" else "completed"
        finally:
            root.cancel()


def execute(
    parsed: ParsedScenario,
    bench: Bench,
    image: bytes,
    *,
    sha256: str,
    observer: ExecutionObserver | None = None,
) -> RunReport:
    """Flash once, execute in declaration order and close the bench on every exit."""
    parsed.check_execution()
    doc = parsed.model
    if parsed.requirements != bench.requirements:
        raise ValueError("Стенд подготовлен для других требований сценария")
    address = get_platform(doc.target.platform).flash.start
    start = bench.clock.now_ns
    report = RunReport(
        scenario=doc.metadata.id,
        scenario_sha256=hashlib.sha256(parsed.source.text.encode()).hexdigest(),
        image_sha256=sha256,
        requirements=parsed.requirements,
        clock_id=bench.clock.clock_id,
        bindings=bench.bindings,
        devices=tuple(driver.info for driver in bench.drivers.values()),
        start_ns=start,
        end_ns=start,
    )
    try:
        with bench:
            if observer:
                observer.prepared()
            bench.programmer.flash(image, address=address, sha256=sha256)
            if observer:
                observer.executing()
            # Flash erase and verified readback have a separate driver deadline.
            # The physical journal starts when the verified image is ready for the DSL.
            if not any(device.virtual for device in report.devices):
                report.start_ns = bench.clock.now_ns
            _Execution(doc, bench, report, observer).run()
    except TimeoutError as error:
        report.status = "limit_exceeded"
        report.error = str(error)
    except (DriverError, ValueError) as error:
        report.status = "technical_error"
        report.error = str(error)
    report.end_ns = bench.clock.now_ns
    return report
