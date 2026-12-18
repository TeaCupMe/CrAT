import control from "../../../../examples/scenarios/loop_control.yaml?raw";
import { describe, it, expect } from "vitest";
import sample from "../../../../examples/scenarios/uart_gpio_control.yaml?raw";
import { parseSource, appendBlock, replaceField, choices } from "./visualModel";

describe("DSL 1.0", () => {
  it.each(["\n", "\r\n"])("preserves exact source except the selected value with %j", nl => {
    const text = sample.replace("offset: 100ms}", "offset: 100ms} # окно").replace(/\r?\n/g, nl);
    const {groups, data} = parseSource(text);
    expect(groups).toHaveLength(6);
    const field = groups[0]!.blocks[4]!.fields.find(f => f.key === "wait_until.offset")!;
    expect(replaceField(text, field, "100ms")).toBe(text);
    const next = replaceField(text, field, "150ms");
    expect(next).toBe(text.replace("offset: 100ms}", 'offset: "150ms"}'));
    expect(parseSource(next).data).toEqual(parseSource(text.replace("offset: 100ms}", "offset: 150ms}")).data);
    expect(parseSource(text).data).toEqual(data);
    expect(() => replaceField(text, field, "invalid")).toThrow();
  });
  it("preserves branch and loop comments, quotes, order and references", () => {
    let src = sample.replace("    steps:\n      - call:", "    steps:\n      # вызов\n      - call:");
    for (const op of Object.keys(choices) as (keyof typeof choices)[])
      src = appendBlock(src, parseSource(src).groups[1]!, op);
    const branches = parseSource(src).groups[1]!.blocks.at(-1)!.children;
    expect(branches.map(b => b.title)).toEqual(["Если да", "Иначе"]);
    src = appendBlock(src, branches[0]!, "Повтор");
    const nested = parseSource(src).groups[1]!.blocks.at(-1)!.children[0]!.blocks[1]!.children[0]!;
    const next = replaceField(src, nested.blocks[0]!.fields[0]!, "400ms");
    expect(next).toContain("# вызов");
    expect(next).toContain('# Каждая пара');
    expect(next).toContain('"duration":"400ms"');
    expect(next.replace('"duration":"400ms"', '"duration":"100ms"')).toBe(src);
  });
  it("rejects ambiguous or damaged YAML without replacing the input", () => {
    for (const invalid of ["tests: [", sample + "\nkind: scenario", sample.replace("30s", "&time 30s"), sample.replace("uart.flush", "uart.unknown")])
      expect(() => parseSource(invalid)).toThrow();
  });
});

it("round-trips the runner's nested L1 scenario, including test conditions and comments", () => {
  const text = control.replace("count: 2", "count: 2 # два запроса");
  const { groups } = parseSource(text);
  const loop = groups.find(g => g.title.startsWith("Состояние при включении"))!.blocks[0]!;
  expect(loop.op).toBe("repeat");
  const condition = loop.children[0]!.blocks[1]!;
  expect(condition.children.map(c => c.title)).toEqual(["Если да", "Иначе"]);
  const reason = condition.children[1]!.blocks[0]!.fields[0]!;
  const updated = replaceField(text, reason, "Первый ответ неверен");
  expect(updated).toBe(text.replace("Неверный ответ", '"Первый ответ неверен"'));
  expect(parseSource(updated).data).toEqual(
    parseSource(text.replace("Неверный ответ", "Первый ответ неверен")).data,
  );
});
