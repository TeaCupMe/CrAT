import blackPill from "../../../../examples/scenarios/uart_gpio_control_f411.yaml?raw";
import control from "../../../../examples/scenarios/loop_control.yaml?raw";
import { describe, it, expect } from "vitest";
import sample from "../../../../examples/scenarios/uart_gpio_control.yaml?raw";
import { parseSource, appendBlock, changeBlock, replaceField, choices } from "./visualModel";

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


describe("moving and inserting YAML steps", () => {
  it.each(["\n", "\r\n"])("moves block comments and preserves surrounding source with %j", nl => {
    const first = '      # первый замер\n      - log: {message: "Первый"} # A';
    const second = '      # второй замер\n      - log:\n          message: |-\n            Строка 1\n            Строка 2';
    const header = sample.slice(0, sample.indexOf("tests:\n")) + "tests:\n  - id: check\n    name: Проверка\n    steps:\n";
    const source = (header + first + "\n" + second).replaceAll("\n", nl);
    const steps = (s: string) => parseSource(s).groups.at(-1)!.blocks;
    const moved = changeBlock(source, steps(source)[0]!, 1);
    expect(moved).toBe((header + second + "\n" + first).replaceAll("\n",nl));
    expect(changeBlock(moved, steps(moved)[1]!, -1)).toBe(source);
    const inserted = changeBlock(source, steps(source)[1]!, "Пауза");
    expect(inserted).toBe((header + first + '\n      - {"delay":{"duration":"100ms"}}\n' + second).replaceAll("\n",nl));
    expect(() => changeBlock(source, steps(source)[0]!, -1)).toThrow();
    expect(() => changeBlock(source, steps(source)[1]!, 1)).toThrow();
  });

  it("preserves comments and whitespace around inline operations in a conditional", () => {
    const one = '{log: {message: "первый"}}';
    const two = '{delay: {duration: 21ms}}';
    const source = control.replace("else: [{log: {message: LOW}}]", "else: [" + one + ",  " + two + "] # конец");
    const list = (s: string) => parseSource(s).groups.at(-1)!.blocks[1]!.children[1]!.blocks;
    const moved = changeBlock(source, list(source)[1]!, -1);
    expect(moved).toBe(source.replace(one + ",  " + two, two + ",  " + one));
    expect(changeBlock(moved, list(moved)[0]!, 1)).toBe(source);
    const inserted = changeBlock(source, list(source)[1]!, "Сброс");
    expect(inserted).toBe(source.replace(two, '{"reset":{}}, ' + two));
  });

  it("moves a whole nested loop with its if and restores it byte-for-byte", () => {
    const list = (s: string) => parseSource(s).groups[1]!.blocks;
    const moved = changeBlock(control, list(control)[0]!, 1);
    expect(list(moved).map(b=>b.op)).toEqual(["gpio.read", "repeat"]);
    expect(list(moved)[1]!.children[0]!.blocks[1]!.op).toBe("if");
    expect(changeBlock(moved, list(moved)[1]!, -1)).toBe(control);
  });
});

describe("multiline operation parameters", () => {
  const nestedReason = (s: string) =>
    parseSource(s).groups[1]!.blocks[0]!.children[0]!.blocks[1]!.children[1]!.blocks[0]!.fields[0]!;

  it.each(["\n", "\r\n"])("preserves comments, folded values and surrounding YAML with %j", nl => {
    for (const style of ["|-", ">-", "|", ">+", "|2-"]) {
      const source = control.replace(
        "- abort_scenario: {reason: Неверный ответ}",
        "- abort_scenario:\n                      reason: " + style +
          " # оставить комментарий\n                        Первая\n                        Вторая",
      ).replaceAll("\n", nl);
      const field = nestedReason(source);
      expect(field.multilinePath).toBeDefined();
      expect(replaceField(source, field, String(field.value))).toBe(source);
      const text = 'Ошибка "UART"\n# это строка сообщения\n\n  Проверьте вход\n';
      const next = replaceField(source, field, text);
      const changed = nestedReason(next);
      expect(changed.value).toBe(text);
      expect(next.slice(0, changed.start)).toBe(source.slice(0, field.start));
      expect(next.slice(changed.end)).toBe(source.slice(field.end));
      expect(next).toContain(style[0] + " # оставить комментарий" + nl);
      if (nl === "\r\n") expect(next.replaceAll(nl, "")).not.toContain("\n");
    }
  });

  it("keeps an unterminated final literal and indentation in nested YAML", () => {
    const source = control.replace(/else: \[\{log: \{message: LOW\}\}\]\s*$/,
      "else:\n            - log:\n                message: |- # метка\n                  LOW");
    const last = (s: string) =>
      parseSource(s).groups.at(-1)!.blocks[1]!.children[1]!.blocks[0]!.fields[0]!;
    const edited = replaceField(source, last(source), "Новое\nзначение");
    expect(edited).toBe(source.replace(/LOW$/, "Новое\n                  значение"));
    expect(last(edited).value).toBe("Новое\nзначение");
  });
});

it("edits the BlackPill demo without changing the F411 target or the five tests", () => {
  const { groups } = parseSource(blackPill);
  expect(groups).toHaveLength(6);
  const delay = groups[0]!.blocks[4]!.fields.find(f => f.key === "wait_until.offset")!;
  const next = replaceField(blackPill, delay, "120ms");
  expect(next).toBe(blackPill.replace("offset: 100ms}", 'offset: "120ms"}'));
  expect(parseSource(next).data).toMatchObject({ target: { platform: "stm32f411ceu6" } });
  expect(parseSource(next).groups.map(g => g.title)).toEqual(groups.map(g => g.title));
});

it.each([[blackPill, "PA1"], [sample, "PA5"]] as const)("adds GPIO reads using the board pin %#", (source, pin) => {
  const changed = appendBlock(source, parseSource(source).groups[1]!, "Чтение GPIO");
  expect(changed).toContain(JSON.stringify({ "gpio.read": { pin, save_as: "level" } }));
  expect(source).toContain("gpio.read: {pin: " + pin + ",");
});
