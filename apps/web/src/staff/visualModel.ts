import { CST, isMap, isSeq, isScalar, parseDocument, LineCounter, visit, type YAMLSeq } from "yaml";
import Ajv2020 from "ajv/dist/2020";
import scenarioSchema from "../../../../packages/contracts/schemas/v1/Scenario.schema.json";

export type Path = (string | number)[];
export type Field = {
  key: string;
  value: string | number | boolean;
  start: number;
  end: number;
  multilinePath?: Path;
};
export type Block = {
  op: string; path: Path; line: number; fields: Field[]; children: Group[];
};
export type Group = { title: string; path: Path; blocks: Block[] };

const ajv = new Ajv2020();
ajv.addKeyword("discriminator");
const validate = ajv.compile(scenarioSchema);
const phases: Record<string, string> = {
  setup: "Подготовка", before_each: "До итерации", steps: "Шаги",
  after_each: "После итерации", teardown: "Завершение",
};

export function parseSource(source: string) {
  const lineCounter = new LineCounter();
  const doc = parseDocument(source, { lineCounter, schema: "core", keepSourceTokens: true });
  const issue = doc.errors[0] ?? doc.warnings[0];
  if (issue) throw Error(issue.message);
  visit(doc, {
    Alias() { throw Error("Ссылки YAML не поддерживаются."); },
    Node(_, node) {
      if (node.anchor || node.tag) throw Error("Якоря и теги YAML не поддерживаются.");
    },
  });
  const data = doc.toJS({ maxAliasCount: 0 });
  if (!validate(data)) {
    const err = validate.errors?.[0];
    throw Error("Ошибка структуры DSL 1.0 · " + (err?.instancePath || "/") + " · " + err?.message);
  }
  function group(title: string, path: Path): Group {
    const list = doc.getIn(path, true);
    if (!isSeq(list)) throw Error("Ожидается список шагов");
    const blocks = list.items.map((node, i): Block => {
      if (!isMap(node) || !node.range) throw Error("Ожидается операция");
      const at = [...path, i];
      const op = node.items.map(p => String(p.key)).find(k => !["name", "id", "on_timeout"].includes(k))!;
      const children: Group[] = [];
      const fields: Field[] = [];
      function walk(item: unknown, parts: Path) {
        if (isScalar(item) && item.range) {
          const v = item.value;
          if (typeof v === "string" || typeof v === "number" || typeof v === "boolean") {
            const multiline = item.type === "BLOCK_FOLDED" || item.type === "BLOCK_LITERAL";
            fields.push({
              key: parts.join("."), value: v, start: item.range[0], end: item.range[1],
              multilinePath: multiline ? [...at, ...parts] : undefined,
            });
          }
        } else if (isMap(item)) {
          for (const pair of item.items) walk(pair.value, [...parts, String(pair.key)]);
        } else if (isSeq(item)) {
          const key = parts[1];
          if (parts.length === 2 && (op === "repeat" && key === "steps" ||
              op === "if" && (key === "then" || key === "else"))) {
            children.push(group(key === "steps" ? "Тело цикла" : key === "then" ? "Если да" : "Иначе", [...at, ...parts]));
          } else item.items.forEach((x, j) => walk(x, [...parts, j]));
        }
      }
      walk(node, []);
      return { op, path: at, line: lineCounter.linePos(node.range[0]).line, fields, children };
    });
    return { title, path, blocks };
  }
  const groups: Group[] = [];
  function stages(title: string, path: Path) {
    for (const [key, label] of Object.entries(phases)) {
      if (doc.hasIn([...path, key])) groups.push(group(title + " · " + label, [...path, key]));
    }
  }
  const sequences = doc.get("sequences", true);
  if (isMap(sequences)) for (const p of sequences.items) stages(String(p.key), ["sequences", String(p.key)]);
  if (doc.has("setup")) groups.push(group("Подготовка сценария", ["setup"]));
  const tests = doc.get("tests", true);
  if (isSeq(tests)) tests.items.forEach((_, i) => stages(String(doc.getIn(["tests", i, "name"])), ["tests", i]));
  if (doc.has("teardown")) groups.push(group("Завершение сценария", ["teardown"]));
  return { groups, doc, data };
}

// Only rewrite the block scalar token. Its header may carry a comment and
// the last line break may also separate it from the next operation.
function replaceMultiline(source: string, field: Field, path: Path, text: string) {
  const { doc } = parseSource(source);
  const node = doc.getIn(path, true);
  if (!isScalar(node) || node.srcToken?.type !== "block-scalar" ||
      node.range?.[0] !== field.start || node.range?.[1] !== field.end)
    throw Error("Шаг изменился. Выберите его заново.");
  const token = node.srcToken;
  CST.setScalarValue(token, text, { afterKey: true });
  const original = source.slice(field.start, field.end);
  const nl = original.includes("\r\n") ? "\r\n" : "\n";
  let replacement = CST.stringify(token).replace(/\r?\n/g, nl);
  if (!original.endsWith("\n") && replacement.endsWith(nl))
    replacement = replacement.slice(0, -nl.length);
  const next = source.slice(0, field.start) + replacement + source.slice(field.end);
  node.value = text;
  if (JSON.stringify(parseSource(next).data) !== JSON.stringify(doc.toJS()))
    throw Error("Не удалось сохранить переносы строк. Проверьте значение в YAML.");
  return next;
}

export function replaceField(source: string, field: Field, text: string) {
  const { start, end, value } = field;
  if (text === String(value)) return source;
  if (field.multilinePath) return replaceMultiline(source, field, field.multilinePath, text);
  let replacement: string;
  if (typeof value === "string") replacement = JSON.stringify(text);
  else if (typeof value === "boolean" && /^(true|false)$/.test(text)) replacement = text;
  else if (typeof value === "number" && /^-?(0|[1-9]\d*)(\.\d+)?$/.test(text) && Number.isFinite(Number(text))) replacement = text;
  else throw Error("Сохраните исходный тип значения.");
  const next = source.slice(0, start) + replacement + source.slice(end);
  parseSource(next);
  return next;
}

export const choices = {
  "Пауза": { delay: { duration: "100ms" } },
  "Сообщение": { log: { message: "Новый шаг" } },
  "Сброс": { reset: {} },
  "Отправка UART": { "uart.send": { interface: "USART1", data: "STATUS\r\n" } },
  "Чтение GPIO": { "gpio.read": { pin: "PA5", save_as: "level" } },
  "Повтор": { repeat: { count: 2, steps: [{ delay: { duration: "100ms" } }] } },
  "Условие": { if: { condition: { left: 1, operator: "eq", right: 1 }, then: [{ log: { message: "Да" } }], else: [{ log: { message: "Нет" } }] } },
};

export function appendBlock(source: string, group: Group, kind: keyof typeof choices) {
  const before = parseSource(source);
  const seq = before.doc.getIn(group.path, true);
  if (!isSeq(seq) || !seq.range) throw Error("Выберите список шагов.");
  const step = kind === "Чтение GPIO" && before.doc.getIn(["target", "platform"]) === "stm32f411ceu6"
    ? { "gpio.read": { pin: "PA1", save_as: "level" } }
    : choices[kind];
  const block = JSON.stringify(step);
  let pos: number, insert: string;
  if (seq.flow) {
    pos = seq.range[0] + 1;
    if (seq.items.length) {
      const last = seq.items.at(-1);
      if (!isMap(last) || !last.range) throw Error("Нет позиции вставки.");
      pos = last.range[1];
    }
    insert = (seq.items.length ? ", " : "") + block;
  } else {
    const indent = seq.range[0] - source.lastIndexOf("\n", seq.range[0] - 1) - 1;
    const nl = source.includes("\r\n") ? "\r\n" : "\n";
    pos = seq.range[1];
    insert = (source[pos - 1] === "\n" ? "" : nl) + " ".repeat(indent) + "- " + block + nl;
  }
  const next = source.slice(0, pos) + insert + source.slice(pos);
  const after = parseSource(next);
  seq.add(before.doc.createNode(step));
  if (JSON.stringify(after.data) !== JSON.stringify(before.doc.toJS())) throw Error("Проверьте отступы в YAML.");
  return next;
}

// Keep the exact YAML spelling. The line break between adjacent entries stays in
// place, even when the last entry is at EOF without a terminating newline.
function span(source: string, sequence: YAMLSeq.Parsed, index: number) {
  const node = sequence.items[index];
  if (!isMap(node) || !node.range) throw Error("Шаг не найден.");
  if (sequence.flow) return { start: node.range[0], end: node.range[1] };
  const dash = sequence.srcToken?.items[index]?.start.find(t => t.type === "seq-item-ind");
  if (!dash) throw Error("Не удалось найти начало шага.");
  let start = source.lastIndexOf("\n", dash.offset - 1) + 1;
  const pad = source.slice(start, dash.offset);
  if (pad.trim()) throw Error("Для перемещения используйте отдельную строку для каждого шага.");
  // Include contiguous, equally indented comment lines just above the block.
  while (start > 0) {
    const line = source.lastIndexOf("\n", start - 2) + 1;
    if (!source.slice(line, start).startsWith(pad + "#")) break;
    start = line;
  }
  let end = node.range[2];
  if (source[end - 1] === "\n") end -= source[end - 2] === "\r" ? 2 : 1;
  return { start, end };
}

export function changeBlock(source: string, block: Block, action: -1 | 1 | keyof typeof choices) {
  const before = parseSource(source);
  const sequence = before.doc.getIn(block.path.slice(0,-1), true);
  const index = block.path.at(-1);
  if (!isSeq(sequence) || typeof index !== "number") throw Error("Выберите шаг.");
  const seq = sequence as YAMLSeq.Parsed;
  const {start, end} = span(source, seq, index);
  let next: string;
  if (typeof action === "number") {
    const target = index + action;
    if (target < 0 || target >= seq.items.length) throw Error("Достигнута граница списка.");
    const sibling = span(source, seq, target);
    const [first, last] = action === -1 ? [sibling, { start, end }] : [{ start, end }, sibling];
    if (first.end > last.start) throw Error("Проверьте границы шагов в YAML.");
    next = source.slice(0, first.start) + source.slice(last.start, last.end)
      + source.slice(first.end, last.start) + source.slice(first.start, first.end)
      + source.slice(last.end);
    [seq.items[index], seq.items[target]] = [seq.items[target]!, seq.items[index]!];
  } else {
    const snippet = JSON.stringify(choices[action]);
    const nl = source.includes("\r\n") ? "\r\n" : "\n";
    const indent = source.slice(start).match(/^ */)![0];
    const added = seq.flow ? snippet + ", " : indent + "- " + snippet + nl;
    next = source.slice(0, start) + added + source.slice(start);
    // Only the separate in-memory tree is mutated for the semantic cross-check.
    sequence.items.splice(index, 0, before.doc.createNode(choices[action]));
  }
  if (JSON.stringify(parseSource(next).data) !== JSON.stringify(before.doc.toJS()))
    throw Error("Изменение затрагивает другие данные. Проверьте YAML.");
  return next;
}
