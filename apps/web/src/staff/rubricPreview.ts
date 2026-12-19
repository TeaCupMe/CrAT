import { weighted, type Condition, type Literal, type Option, type Rubric, type Rule } from "./rubricModel";

export const isRef = (v: Literal): v is string => typeof v === "string" && v.startsWith("${");
export const fmt = (n: number) => n.toLocaleString("ru", { maximumFractionDigits: 4 });
export type Values = Record<string, Literal>;
type RangeRule = Extract<Rule, { model: "stepped" | "linear" }>;

export function curve(rule: RangeRule, x: number) {
  if (rule.model === "stepped") return rule.bands.find((band) => x <= band.up_to)?.points ?? rule.otherwise;
  const ratio = (x - rule.zero_at) / (rule.full_at - rule.zero_at);
  return rule.points * Math.min(1, Math.max(0, ratio));
}

function compatible(rule: Rule) {
  if (rule.points < 0) return "Отрицательная стоимость";
  if (rule.model === "linear" && rule.zero_at === rule.full_at) return "Границы линейной модели совпадают";
  if (rule.model === "stepped") {
    if (!rule.bands.length || rule.bands.some((b, i) => i > 0 && b.up_to <= rule.bands[i - 1]!.up_to))
      return "Границы ступеней должны строго возрастать";
    if ([...rule.bands.map((b) => b.points), rule.otherwise].some((p) => p < 0 || p > rule.points))
      return "Баллы ступени вне диапазона критерия";
  }
  if (rule.model === "proportional" && (!rule.checks.length ||
    rule.checks.some((c) => weighted(c) && (c.weight ?? 1) <= 0))) return "Укажите проверки с положительными весами";
}

export function inspect(rubric: Rubric, options: Option[]) {
  const errors = new Set<string>();
  const fields = new Map<string, Option>();
  const id = /^[A-Za-z_][A-Za-z0-9_]*$/;
  if (!id.test(rubric.metadata.id) || !rubric.metadata.name.trim()) errors.add("Проверьте название и код рубрики");
  function quantity(value: Literal) {
    if (typeof value === "string" && value.includes("${") && !isRef(value))
      errors.add("Некорректная ссылка · " + value);
    if (!isRef(value)) return typeof value;
    const field = options.find((option) => option.ref === value);
    if (!field) errors.add("Нет метрики " + value);
    else fields.set(value, field);
    return field?.quantity;
  }
  function validate(expr?: Condition) {
    if (expr == null) return;
    if (typeof expr === "string") {
      if (quantity(expr) !== "boolean") errors.add("Требуется логическое поле · " + expr);
      return;
    }
    if ("all" in expr || "any" in expr) {
      const list = "all" in expr ? expr.all : expr.any;
      if (!list.length) errors.add("Группа условий пуста");
      list.forEach(validate);
      return;
    }
    const a = quantity(expr.left), b = quantity(expr.right);
    if (!a || !b) return;
    const literalNumber = (a === "number" && b !== "boolean" && b !== "string") ||
      (b === "number" && a !== "boolean" && a !== "string");
    if (a !== b && !literalNumber) errors.add("Несовместимые величины · " + expr.left + " и " + expr.right);
    if ((a === "boolean" || a === "string") && !["eq", "ne"].includes(expr.operator))
      errors.add("Порядок задан только для числовых величин");
  }
  validate(rubric.gate);
  const ids = new Set<string>();
  for (const rule of rubric.criteria) {
    if (!id.test(rule.id) || (rule.group != null && !id.test(rule.group)))
      errors.add("Проверьте идентификатор критерия или группы · " + rule.name);
    if (ids.has(rule.id)) errors.add("Повтор идентификатора · " + rule.id);
    ids.add(rule.id);
    if (!rule.name.trim()) errors.add("Укажите название критерия · " + rule.id);
    const problem = compatible(rule);
    if (problem) errors.add(rule.name + " · " + problem);
    validate(rule.requires);
    validate(rule.applies_if);
    if (rule.model === "binary") validate(rule.condition);
    else if (rule.model === "proportional") {
      for (const item of rule.checks) validate(weighted(item) ? item.condition : item);
    } else {
      quantity(rule.value);
      if (fields.get(rule.value)?.type !== "number") errors.add("Нужно числовое поле · " + rule.name);
    }
  }
  if (!rubric.criteria.some((rule) => rule.points > 0)) errors.add("Максимум рубрики должен быть положительным");
  return { errors: [...errors], fields: [...fields.values()] };
}

export function sample(fields: Option[], milliseconds: number): Values {
  return Object.fromEntries(fields.map(({ ref, type, quantity }) => [
    ref, type === "boolean" ? true : type === "number"
      ? quantity === "complete_period_count" ? 10 : milliseconds * 1000000
      : ref.includes("boot_reply") ? "OFF\r\n" : "OK\r\n",
  ]));
}

function predicate(expr: Condition, values: Values): boolean {
  if (typeof expr === "string") return values[expr] === true;
  if ("all" in expr) return expr.all.every((child) => predicate(child, values));
  if ("any" in expr) return expr.any.some((child) => predicate(child, values));
  const left = isRef(expr.left) ? values[expr.left]! : expr.left;
  const right = isRef(expr.right) ? values[expr.right]! : expr.right;
  switch (expr.operator) {
    case "eq": return left === right;
    case "ne": return left !== right;
    case "lt": return left < right;
    case "gt": return left > right;
    case "le": return left <= right;
    case "ge": return left >= right;
  }
}

export function preview(rubric: Rubric, options: Option[], values: Values) {
  const { errors, fields } = inspect(rubric, options);
  if (errors.length) throw Error(errors[0]);
  if (fields.some((field) => typeof values[field.ref] !== field.type ||
    field.type === "number" && (!Number.isFinite(values[field.ref]) || Number(values[field.ref]) < 0)))
    throw Error("Заполните все поля метрик");
  const gate = !rubric.gate || predicate(rubric.gate, values);
  const groups = new Map<string, { earned: number; maximum: number }>();
  let earned = 0, maximum = 0;
  const rows = rubric.criteria.map((rule) => {
    const applicable = !rule.applies_if || predicate(rule.applies_if, values);
    const passed = !rule.requires || predicate(rule.requires, values);
    const reason = !applicable ? "Неприменим" : !gate ? "Нет общего допуска" : !passed ? "Условие успеха не выполнено" : "";
    const points = applicable ? rule.points : 0;
    const checks: number[] = [];
    let score = 0;
    if (!reason) {
      if (rule.model === "binary") score = predicate(rule.condition, values) ? points : 0;
      else if (rule.model === "proportional") {
        const weights = rule.checks.map((c) => weighted(c) ? c.weight ?? 1 : 1);
        const sum = weights.reduce((a, b) => a + b, 0);
        rule.checks.forEach((c, i) => {
          const pass = predicate(weighted(c) ? c.condition : c, values);
          checks.push(pass ? points * weights[i]! / sum : 0);
        });
        score = checks.reduce((a, b) => a + b, 0);
      } else score = curve(rule, Number(values[rule.value]));
    }
    earned += score;
    maximum += points;
    if (rule.group) {
      const group = groups.get(rule.group) ?? { earned: 0, maximum: 0 };
      groups.set(rule.group, { earned: group.earned + score, maximum: group.maximum + points });
    }
    return { rule, earned: score, maximum: points, reason, checks };
  });
  if (!maximum) throw Error("Нет применимых баллов. Итог не определён.");
  return { rows, groups, earned, maximum, percent: Math.round((earned / maximum + Number.EPSILON) * 10000) / 100 };
}
