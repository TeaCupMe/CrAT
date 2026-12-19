import { describe, expect, it } from "vitest";
import { examples } from "./materials";
import { initialRule, options, parseRubric, ref, type Compare, type Rule } from "./rubricModel";
import { preview, PreviewProblem } from "./rubricPreview";

const source = parseRubric(examples.rubric["UART и GPIO · Четыре модели"]!).data;
const refs = options([
  { id: "pulse", function: "edge_delay" }, { id: "other", function: "edge_delay" },
  { id: "pwm", function: "pwm_stats" }, { id: "input", function: "bytes_equal" },
]);
const path = ref("pulse.elapsed_ns");
const other = ref("other.elapsed_ns");
const data = { [path]: 125000, [other]: 125000, [ref("pwm.periods")]: 9, [ref("input")]: true };
const uncertainty = { [path]: 1000, [other]: 1000 };
const rubric = (rule: Rule) => ({ ...source, gate: undefined, criteria: [rule] });
const first = (operator: Compare["operator"], right: number | string) =>
  initialRule("criterion", { left: path, operator, right });
const evaluate = (rule: Rule, margins = uncertainty) =>
  preview(rubric(rule), refs, data, { uncertainty: margins, timeouts: [] });

describe("Grading 1.1.0 fixtures from test_numeric_grading.py", () => {
  it.each([
    ["lt", 126000, null], ["le", 126000, "100.00"], ["gt", 124000, null], ["ge", 124000, "100.00"],
    ["ne", 125000, null], ["eq", 125000, null], ["gt", 126000, "0.00"], ["ne", 126001, "100.00"],
  ] as const)("checks the entire 125000 ± 1000 interval for %s %s", (operator, threshold, expected) => {
    const run = () => evaluate(first(operator, threshold));
    if (expected === null) expect(run).toThrow(expect.objectContaining({ status: "INCONCLUSIVE" }));
    else expect(run().grade).toBe(expected);
  });

  it("recognizes a repeated reference but compares distinct measurements independently", () => {
    expect(evaluate(first("eq", path)).grade).toBe("100.00");
    expect(() => evaluate(first("eq", other))).toThrow(PreviewProblem);
    expect(() => evaluate(initialRule("any", { any: [
      ref("input"), { left: path, operator: "lt", right: 125000 },
    ] }))).toThrow(/Погрешность/);
  });

  it("does not accept equal endpoints across an intermediate scoring band", () => {
    const step = (limit: number): Rule => ({
      id: "step", model: "stepped", name: "Step", value: path, points: 10, otherwise: 4,
      bands: [{ up_to: limit, points: 4 }, { up_to: limit + 1, points: 9 }],
    });
    expect(() => evaluate(step(125000))).toThrow(/пересекает ступени/);
    expect(evaluate(step(126000)).grade).toBe("40.00");
    const failed = preview(rubric(step(200000)), refs, {}, { uncertainty: {}, timeouts: ["pulse"] });
    expect(failed.grade).toBe("0.00");
    expect(() => preview(rubric(step(200000)), refs, data, { uncertainty: { [path]: null }, timeouts: [] }))
      .toThrow(expect.objectContaining({ status: "TECHNICAL_ERROR" }));
  });

  it("distinguishes unknown timing, clipped intervals and inconclusive interpolation before rounding", () => {
    const rule: Rule = { id: "line", model: "linear", name: "Line", value: path, points: 10, zero_at: 200000, full_at: 100000 };
    expect(() => evaluate(rule)).toThrow(/внутри интервала/);
    expect(() => evaluate({ ...rule, zero_at: 100000000000 })).toThrow(/внутри интервала/);
    expect(evaluate({ ...rule, full_at: 130000 }).grade).toBe("100.00");
    expect(evaluate(first("ge", 0), { [path]: 200000, [other]: 0 }).grade).toBe("100.00");
  });

  it.each([[0, 12, "75.00"], [12, 0, "25.00"], [2, 6, "100.00"], [11, 14, "0.00"]] as const)(
    "interpolates nine periods in both directions (%d and %d)", (zero_at, full_at, expected) => {
      expect(evaluate({
        model: "linear", id: "line", name: "Line", value: ref("pwm.periods"), points: 10, zero_at, full_at,
      }).grade).toBe(expected);
    },
  );

  it("uses decimal weights and rounds the final LMS scale once, half up", () => {
    const rule: Rule = {
      model: "proportional", id: "score", name: "Score", points: 15,
      checks: [{ condition: ref("input"), weight: 0.1 },
        { condition: { left: ref("input"), operator: "eq", right: false }, weight: 0.2 }],
    };
    expect(preview(rubric(rule), refs, data, undefined, "12.375").grade).toBe("4.13");
    expect(preview(rubric(rule), refs, data, undefined, "3.015").grade).toBe("1.01");
    expect(preview(rubric(rule), refs, data).earned).toBe(5);
  });
});
