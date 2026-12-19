import { describe, expect, it } from "vitest";
import { examples } from "./materials";
import {
  initialRule, mutate, options, parseRubric, ref, scenarioOptions, type Rubric, type Rule,
} from "./rubricModel";
import { curve, inspect, preview, sample } from "./rubricPreview";

const source = examples.rubric["UART и GPIO · Четыре модели"]!;
const base = parseRubric(source).data;
const scenario = scenarioOptions(examples.scenario["BlackPill · UART и GPIO"]!);
const simple = ref("boot_gpio.unchanged_low");
const on = ref("first_on_gpio.rose");
const fields = inspect(base, scenario).fields;

describe("U3 rubric model", () => {
  it("loads both real rubric templates and validates their fields against BluePill and BlackPill", () => {
    for (const text of Object.values(examples.rubric)) {
      const { data } = parseRubric(text);
      expect(inspect(data, scenario).errors).toEqual([]);
      expect(inspect(data, scenarioOptions(examples.scenario["BluePill · UART и GPIO"]!)).errors).toEqual([]);
    }
  });

  it("preserves comments, unknown fields, quoted strings and the original formatting of unrelated lines", () => {
    const annotated = source.replace("points: 20", "points: 20 # important").replace("gate:", "extension: '007'\ngate:");
    const updated = mutate(annotated, { set: ["criteria", 0, "points"], value: 19 });
    expect(updated).toBe(annotated.replace("points: 20", "points: 19"));
    const grouped = mutate(updated, { set: ["criteria", 0, "group"], value: "gpio" });
    const moved = mutate(grouped, { list: ["criteria"], move: 0, by: 1 });
    expect(moved).toContain("# important");
    expect(moved).toContain("# Учебный пример");
    const { data } = parseRubric(moved);
    expect(data).toMatchObject({ extension: "007" });
    expect(data.criteria[1]).toMatchObject({ group: "gpio", points: 19 });
    expect(data.criteria[2]).toEqual(base.criteria[2]);
  });

  it("adds and removes criteria, changes models, builds groups and preserves typed weights", () => {
    const added = mutate(source, { list: ["criteria"], append: initialRule("five", simple) });
    const grouped = mutate(added, { set: ["criteria", 4, "condition"], value: { all: [simple, on] } });
    const changed = mutate(grouped, { index: 4, model: "proportional", first: on, numeric: "" });
    const weighted = mutate(changed, { set: ["criteria", 4, "checks", 0], value: { condition: on, weight: 2 } });
    expect(parseRubric(weighted).data.criteria[4]).toMatchObject({ checks: [{ condition: on, weight: 2 }] });
    const removed = mutate(weighted, { remove: ["criteria", 4] });
    expect(parseRubric(removed).data).toEqual(base);
    const range = mutate(source, { index: 0, model: "linear", first: simple, numeric: ref("boot_reply.elapsed_ns") });
    expect(parseRubric(range).data.criteria[0]).toMatchObject({ model: "linear", value: ref("boot_reply.elapsed_ns") });
  });

  it("refuses edits that would delete comments, aliases or high precision integer data", () => {
    const text = source.replace("points: 20", "points: 20 # blocked");
    expect(() => mutate(text, { remove: ["criteria", 0] })).toThrow(/комментарий/);
    expect(() => parseRubric(source + "\nkey: &base 1\ncopy: *base\n")).toThrow();
    expect(() => parseRubric(source.replace("10000000", "99000000000000001"))).toThrow();
    expect(() => parseRubric(source.replace("points: 20", "points: 20.0000000000000001"))).toThrow();
  });

  it("reproduces the 5 ms and 30 ms engine fixtures, including weighted contributions", () => {
    expect(preview(base, scenario, sample(fields, 5)).percent).toBe(100);
    const late = preview(base, scenario, sample(fields, 30));
    expect(late.percent).toBe(62.5);
    expect(late.rows[1]!.checks).toEqual([20, 10]);
    const data = sample(fields, 5);
    data[ref("first_on_gpio.rose_stable")] = false;
    expect(preview(base, scenario, data).rows[1]!.earned).toBe(10);
    expect(() => preview(base, scenario, {})).toThrow(/Заполните/);
  });

  it("distinguishes zero for a failed prerequisite, inapplicability, and a zero maximum", () => {
    const original = { ...base, gate: undefined, criteria: [
      { ...initialRule("a", simple), group: "gpio", points: 40 },
      { ...initialRule("b", simple), group: "gpio", points: 60, requires: on },
    ] };
    const values = { [simple]: true, [on]: false };
    expect(preview(original, scenario, values)).toMatchObject({ earned: 40, maximum: 100, percent: 40 });
    const hidden: Rubric = { ...original, criteria: original.criteria.map((rule, i) =>
      i ? { ...rule, requires: undefined, applies_if: on } : rule) };
    const result = preview(hidden, scenario, values);
    expect(result).toMatchObject({ earned: 40, maximum: 40, percent: 100 });
    expect(result.groups.get("gpio")).toEqual({ earned: 40, maximum: 40 });
    hidden.criteria[0]!.applies_if = on;
    expect(() => preview(hidden, scenario, values)).toThrow(/Нет применимых/);
  });

  it("uses inclusive thresholds, clips interpolation in both directions and rejects reversed bands", () => {
    const step = base.criteria[2]!, line = base.criteria[3]!;
    if (step.model !== "stepped" || line.model !== "linear") throw Error("fixture");
    expect(curve(step, 10000000)).toBe(25);
    expect(curve(step, 10000001)).toBe(10);
    expect(curve(line, 0)).toBe(25);
    expect(curve(line, 60000000)).toBe(0);
    expect(curve({ ...line, full_at: 100, zero_at: 0 }, 80)).toBe(20);
    const invalid: Rule[] = [
      { ...step, bands: [...step.bands].reverse() }, { ...line, full_at: line.zero_at },
      { ...initialRule("low", simple), model: "proportional", checks: [{ weight: 0, condition: simple }] },
    ];
    expect(inspect({ ...base, criteria: invalid }, scenario).errors).toHaveLength(3);
  });

  it("rejects references with identical units but different measurement semantics", () => {
    const route = options([{ id: "a", function: "uart_line" }, { id: "b", function: "bytes_equal" }]);
    const doc: Rubric = { ...base, gate: undefined, criteria: [initialRule("check", {
      left: ref("a.elapsed_ns"), operator: "le", right: ref("b.elapsed_ns"),
    })] };
    expect(inspect(doc, route).errors[0]).toMatch(/Несовместимые/);
  });
});
