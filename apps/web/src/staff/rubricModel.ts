import { isMap, isScalar, isSeq, parseDocument, visit } from "yaml";

export type Path = (number | string)[];
export type Literal = number | boolean | string;
export type Compare = { left: Literal; operator: "eq" | "ne" | "lt" | "le" | "gt" | "ge"; right: Literal };
export type Condition = string | { all: Condition[] } | { any: Condition[] } | Compare;
export type Check = Condition | { condition: Condition; weight?: number };
export type Band = { up_to: number; points: number };
export const models = {
  binary: "Всё или ничего", proportional: "По доле проверок",
  stepped: "По ступеням", linear: "Линейная",
};
export type Model = keyof typeof models;
export type Rule = {
  id: string; name: string; points: number; group?: string; applies_if?: Condition; requires?: Condition;
} & (
  | { model: "binary"; condition: Condition }
  | { model: "proportional"; checks: Check[] }
  | { model: "stepped"; value: string; bands: Band[]; otherwise: number }
  | { model: "linear"; value: string; full_at: number; zero_at: number }
);
export type Rubric = {
  kind: "rubric"; schema_version: "1.0"; metadata: { name: string; id: string };
  gate?: Condition; criteria: Rule[];
};
export type Metric = { id: string; function: string; name?: string };
export type Option = { ref: string; title: string; type: "boolean" | "string" | "number"; quantity: string };
export const ref = (name: string) => "${metrics." + name + "}";
const gpio = ["rose", "fell", "rose_stable", "fell_stable", "unchanged_low", "unchanged_high"];
const durations = ["uart_line", "bytes_equal", "edge_delay", "edge_skew"];

export function options(metrics: Metric[]) {
  const result: Option[] = [];
  for (const metric of metrics) {
    const { id, function: algorithm } = metric;
    const add = (field: string, type: Option["type"], quantity: string = type) => {
      const label = id + (field ? "." + field : "");
      result.push({ ref: ref(label), title: label + (metric.name ? " · " + metric.name : ""), type, quantity });
    };
    if (algorithm === "gpio_window") gpio.forEach((field) => add(field, "boolean"));
    if (algorithm === "uart_line") add("", "string");
    if (algorithm === "bytes_equal") add("", "boolean");
    if (algorithm === "pwm_stats") {
      add("enough_periods", "boolean");
      add("periods", "number", "complete_period_count");
    }
    if (durations.includes(algorithm)) add("elapsed_ns", "number", algorithm + ".ns");
  }
  return result;
}

export function weighted(c: Check): c is { condition: Condition; weight?: number } {
  return typeof c === "object" && "condition" in c;
}
type Dict = Record<string, unknown>;
const map = (v: unknown): v is Dict => !!v && typeof v === "object" && !Array.isArray(v);
const list = (v: unknown, test: (x: unknown) => boolean) => Array.isArray(v) && v.every(test);
const operand = (v: unknown) => ["string", "boolean", "number"].includes(typeof v);
function condition(v: unknown): boolean {
  if (typeof v === "string") return true;
  if (!map(v)) return false;
  if ("all" in v || "any" in v) return list(v.all ?? v.any, condition);
  return operand(v.left) && operand(v.right) && ["eq", "ne", "lt", "le", "gt", "ge"].includes(String(v.operator));
}

function rule(v: unknown) {
  if (!map(v) || typeof v.id !== "string" || typeof v.name !== "string" ||
      !Number.isFinite(v.points) || (v.group != null && typeof v.group !== "string") ||
      (v.requires != null && !condition(v.requires)) || (v.applies_if != null && !condition(v.applies_if)))
    return false;
  switch (v.model) {
    case "binary": return condition(v.condition);
    case "linear": return typeof v.value === "string" && Number.isFinite(v.zero_at) && Number.isFinite(v.full_at);
    case "stepped": return typeof v.value === "string" && Number.isFinite(v.otherwise)
      && list(v.bands, (b) => map(b) && Number.isFinite(b.up_to) && Number.isFinite(b.points));
    case "proportional": return list(v.checks, (c) => condition(c) ||
      (map(c) && condition(c.condition) && (c.weight === undefined || Number.isFinite(c.weight))));
    default: return false;
  }
}

function decimalToken(text: string) {
  return text.replace(/^\+/, "").replace(/(\.\d*?)0+$/, "$1").replace(/\.$/, "");
}

function document(source: string) {
  const doc = parseDocument(source, { schema: "core" });
  const error = doc.errors[0] ?? doc.warnings[0];
  if (error) throw Error(error.message);
  visit(doc, {
    Alias() { throw Error("Используйте YAML для ссылок и якорей."); },
    Node(_, node) {
      if (node.anchor || node.tag) throw Error("Используйте YAML для тегов и якорей.");
      if (isScalar(node) && typeof node.value === "number" &&
          (!Number.isFinite(node.value) || Math.abs(node.value) > Number.MAX_SAFE_INTEGER ||
            (node.source && /^[+-]?\d+\.\d+$/.test(node.source) &&
              decimalToken(node.source) !== String(node.value) && !String(node.value).includes("e"))))
        throw Error("Число вне диапазона конструктора. Продолжите в YAML.");
    },
  });
  return doc;
}

export function parseRubric(source: string) {
  const doc = document(source);
  const value: unknown = doc.toJS({ maxAliasCount: 0 });
  if (!map(value) || value.kind !== "rubric" || value.schema_version !== "1.0" ||
      !map(value.metadata) || typeof value.metadata.name !== "string" || typeof value.metadata.id !== "string" ||
      (value.gate != null && !condition(value.gate)) || !list(value.criteria, rule))
    throw Error("Проверьте структуру рубрики 1.0 и числовые поля в YAML.");
  return { doc, data: value as Rubric };
}

export function scenarioOptions(source: string) {
  const data: unknown = document(source).toJS({ maxAliasCount: 0 });
  if (!map(data) || !Array.isArray(data.metrics) || !data.metrics.every((m) =>
    map(m) && typeof m.id === "string" && typeof m.function === "string"))
    throw Error("Сценарий не содержит описаний метрик.");
  return options(data.metrics);
}

export type Mutation =
  | { set: Path; value: unknown } | { remove: Path }
  | { list: Path; append: unknown } | { list: Path; move: number; by: number }
  | { index: number; model: Model; first: Condition; numeric: string };

export function initialRule(id: string, first: Condition): Rule {
  return { id, name: "Новый критерий", points: 10, model: "binary", condition: first };
}

// Keep unchanged nodes, including comments, flow style and unknown extension fields.
// Simple scalar edits replace just the token so unrelated lines remain byte-identical.
export function mutate(source: string, change: Mutation) {
  const { doc, data } = parseRubric(source);
  const comments = () => {
    const values: string[] = [];
    visit(doc, { Node(_, node) {
      if (node.commentBefore) values.push(node.commentBefore);
      if (node.comment) values.push(node.comment);
    } });
    return values;
  };
  const previous = comments();
  if ("set" in change) {
    const node = doc.getIn(change.set, true);
    if (isScalar(node) && node.range && ["number", "string", "boolean"].includes(typeof change.value)
        && node.type !== "BLOCK_LITERAL" && node.type !== "BLOCK_FOLDED") {
      const next = source.slice(0, node.range[0]) + JSON.stringify(change.value) + source.slice(node.range[1]);
      parseRubric(next);
      return next;
    }
    doc.setIn(change.set, change.value);
  } else if ("remove" in change) {
    doc.deleteIn(change.remove);
  } else if ("list" in change) {
    const list = doc.getIn(change.list, true);
    if (!isSeq(list)) throw Error("Ожидается список.");
    if ("append" in change) list.add(doc.createNode(change.append));
    else {
      const end = change.move + change.by;
      if (end < 0 || end >= list.items.length) return source;
      const [one] = list.items.splice(change.move, 1);
      list.items.splice(end, 0, one);
    }
  } else {
    const node = doc.getIn(["criteria", change.index], true);
    const item = data.criteria[change.index];
    if (!item || !isMap(node)) throw Error("Выберите критерий.");
    const numeric = item.model === "stepped" || item.model === "linear" ? item.value : change.numeric;
    const first = item.model === "binary" ? item.condition : change.first;
    for (const field of ["checks", "condition", "value", "bands", "otherwise", "zero_at", "full_at"]) node.delete(field);
    node.set("model", change.model);
    if (change.model === "binary") node.set("condition", doc.createNode(first));
    if (change.model === "proportional") node.set("checks", doc.createNode([first]));
    if (change.model === "stepped" || change.model === "linear") node.set("value", numeric);
    if (change.model === "linear") {
      node.set("full_at", 10000000);
      node.set("zero_at", 50000000);
    }
    if (change.model === "stepped") {
      node.set("bands", doc.createNode([{ up_to: 10000000, points: item.points }]));
      node.set("otherwise", 0);
    }
  }
  const rendered = doc.toString({ lineWidth: 0 });
  const verified = parseRubric(rendered);
  if (JSON.stringify(verified.data) !== JSON.stringify(doc.toJS({ maxAliasCount: 0 })))
    throw Error("Не удалось сохранить смысл YAML. Исправьте документ в текстовом режиме.");
  for (const comment of previous) {
    if (comment.split("\n").some((line) => !rendered.includes("#" + line)))
      throw Error("Изменение затрагивает комментарий. Перенесите его в YAML перед удалением поля.");
  }
  return rendered;
}
