import { isMap, isSeq, isScalar, parseDocument, LineCounter, visit } from "yaml";
import Ajv2020 from "ajv/dist/2020";
import scenarioSchema from "../../../../packages/contracts/schemas/v1/Scenario.schema.json";

export type Path = (string | number)[];
export type Field = { key: string; value: string | number | boolean; start: number; end: number };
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
  const doc = parseDocument(source, { lineCounter, schema: "core" });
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
          // Block scalars can contain comments on the style indicator. Edit them in YAML.
          if (item.type === "BLOCK_FOLDED" || item.type === "BLOCK_LITERAL") return;
          if (typeof v === "string" || typeof v === "number" || typeof v === "boolean")
            fields.push({ key: parts.join("."), value: v, start: item.range[0], end: item.range[1] });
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

export function replaceField(source: string, field: Field, text: string) {
  const { start, end, value } = field;
  if (text === String(value)) return source;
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
  const block = JSON.stringify(choices[kind]);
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
  seq.add(before.doc.createNode(choices[kind]));
  if (JSON.stringify(after.data) !== JSON.stringify(before.doc.toJS())) throw Error("Проверьте отступы в YAML.");
  return next;
}
