"""Bound the call graph before walking expanded operations."""

from crat_contracts import scenario as dsl

from .source import Address, Source
from .values import quantity


def operation_bound(doc: dsl.Scenario, source: Source) -> int:
    timeout = quantity(source, ("limits", "timeout"), doc.limits.timeout, {})
    if timeout > 300_000_000_000:
        source.fail(("limits", "timeout"), "timeout_limit", "Максимальное время сценария 300s")
    quantity(source, ("defaults", "startup_delay"), doc.defaults.startup_delay, {}, zero=True)
    costs: dict[tuple[str, int, int], int] = {}

    def block(
        steps: tuple[dsl.Step, ...], path: Address, stack: tuple[str, ...] = (), depth: int = 0
    ) -> int:
        total = 0
        for i, step in enumerate(steps):
            p = (*path, i, step.operation)
            total += 1
            if isinstance(step, dsl.CallStep):
                name = step.args.sequence
                sequence = doc.sequences.get(name)
                if sequence is None:
                    source.fail((*p, "sequence"), "unknown_sequence", name)
                if name in stack:
                    cycle = (*stack[stack.index(name) :], name)
                    source.fail((*p, "sequence"), "recursion", " → ".join(cycle))
                if len(stack) >= 8:
                    source.fail(p, "call_depth", "Глубина вызовов превышает 8")
                if set(sequence.parameters) != set(step.args.args):
                    source.fail(
                        (*p, "args"),
                        "arguments",
                        f"Ожидаются параметры {list(sequence.parameters)}",
                    )
                key = (name, len(stack), depth)
                if key not in costs:
                    costs[key] = block(
                        sequence.steps, ("sequences", name, "steps"), (*stack, name), depth
                    )
                total += costs[key]
            if isinstance(step, (dsl.BranchStep, dsl.RepeatStep)):
                if depth >= 8:
                    source.fail(p, "nesting", "Вложенность блоков превышает 8")
                if isinstance(step, dsl.BranchStep):
                    total += max(
                        block(step.args.then, (*p, "then"), stack, depth + 1),
                        block(step.args.otherwise, (*p, "else"), stack, depth + 1),
                    )
                else:
                    total += step.args.count * block(
                        step.args.steps, (*p, "steps"), stack, depth + 1
                    )
        return total

    # Include definitions not yet used by a test, so a draft cannot hide a cycle.
    for name, seq in doc.sequences.items():
        block(seq.steps, ("sequences", name, "steps"), (name,))
    total = block(doc.setup, ("setup",)) + block(doc.teardown, ("teardown",))
    for i, test in enumerate(doc.tests):
        p = ("tests", i)
        total += block(test.setup, (*p, "setup")) + block(test.teardown, (*p, "teardown"))
        iterations = test.iterations or doc.defaults.iterations
        total += iterations * (
            block(test.before_each, (*p, "before_each"))
            + block(test.steps, (*p, "steps"))
            + block(test.after_each, (*p, "after_each"))
        )
    if total > doc.limits.max_operations:
        source.fail(
            ("limits", "max_operations"),
            "operation_limit",
            f"Верхняя оценка {total} превышает лимит {doc.limits.max_operations}",
        )
    return total
