import { weighted, type Compare, type Condition, type Literal, type Option, type Rubric, type Rule } from "./rubricModel";

import { decimal, Fraction, one, zero } from "./fraction";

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

export class PreviewProblem extends Error {
  constructor(public status: "INCONCLUSIVE" | "TECHNICAL_ERROR" | "CONFIGURATION_ERROR", message: string) {
    super(message);
  }
}

export type Measurements = {
  uncertainty: Record<string, number | null>;
  timeouts: string[];
};

export function metricName(field: string) {
  return field.slice(2, -1).split(".")[1]!;
}

type Interval = { low: Fraction; high: Fraction };
type Decision = { pass: boolean; timeout?: boolean };
const success = { pass: true };

function compare(operator: Compare["operator"], left: Interval, right: Interval, repeated: boolean) {
  const low = repeated ? 0 : left.low.compare(right.high);
  const high = repeated ? 0 : left.high.compare(right.low);
  const exact = low === 0 && high === 0;
  const apart = high < 0 || low > 0;
  const [pass, fail] = {
    lt: [high < 0, low >= 0], le: [high <= 0, low > 0],
    gt: [low > 0, high <= 0], ge: [low >= 0, high < 0],
    eq: [exact, apart], ne: [apart, exact],
  }[operator] as [boolean, boolean];
  if (!pass && !fail)
    throw new PreviewProblem("INCONCLUSIVE", "Погрешность не позволяет однозначно сравнить значения.");
  return { pass };
}

function intervalScore(rule: RangeRule, { low, high }: Interval) {
  if (rule.model === "linear") {
    const full = decimal(rule.full_at), start = decimal(rule.zero_at);
    const points = (value: Fraction) => {
      const ratio = value.sub(start).div(full.sub(start));
      const bounded = ratio.compare(zero) < 0 ? zero : ratio.compare(one) > 0 ? one : ratio;
      return decimal(rule.points).mul(bounded);
    };
    const score = points(low);
    if (score.compare(points(high)) !== 0)
      throw new PreviewProblem("INCONCLUSIVE", rule.name + " · балл меняется внутри интервала погрешности.");
    return score;
  }

  // Test every band intersecting [low, high]. Equal endpoint scores alone are insufficient.
  let previous: Fraction | undefined;
  const scores = new Set<number>();
  for (const band of rule.bands) {
    const upper = decimal(band.up_to);
    if (upper.compare(low) >= 0 && (!previous || previous.compare(high) < 0)) scores.add(band.points);
    previous = upper;
  }
  if (!previous || previous.compare(high) < 0) scores.add(rule.otherwise);
  if (scores.size !== 1)
    throw new PreviewProblem("INCONCLUSIVE", rule.name + " · интервал пересекает ступени с разными баллами.");
  return decimal([...scores][0]!);
}

function decisions(values: Values, measurements?: Measurements) {
  const missing = (v: Literal) => isRef(v) && !!measurements?.timeouts.includes(metricName(v));
  const operand = (v: Literal) => isRef(v) ? values[v]! : v;
  function range(v: Literal): Interval {
    const value = decimal(Number(operand(v)));
    const error = measurements && isRef(v) && v.endsWith(".elapsed_ns}") ? measurements.uncertainty[v] : 0;
    if (error == null || !Number.isSafeInteger(error) || error < 0)
      throw new PreviewProblem("TECHNICAL_ERROR", v + " · не задана погрешность в целых наносекундах.");
    const low = value.sub(decimal(error));
    return { low: isRef(v) && low.compare(zero) < 0 ? zero : low, high: value.add(decimal(error)) };
  }

  function decide(expr?: Condition): Decision {
    if (expr == null) return success;
    if (typeof expr === "string") return missing(expr)
      ? { pass: false, timeout: true } : { pass: values[expr] === true };
    if ("all" in expr || "any" in expr) {
      // Inspect all branches so a successful sibling cannot conceal an ambiguous measurement.
      const children = ("all" in expr ? expr.all : expr.any).map(decide);
      const pass = "all" in expr ? children.every((item) => item.pass) : children.some((item) => item.pass);
      return { pass, timeout: !pass && children.some((item) => item.timeout) };
    }
    if (missing(expr.left) || missing(expr.right)) return { pass: false, timeout: true };
    const a = operand(expr.left), b = operand(expr.right);
    if (typeof a === "number" && typeof b === "number")
      return compare(expr.operator, range(expr.left), range(expr.right), expr.left === expr.right);
    return { pass: expr.operator === "eq" ? a === b : a !== b };
  }
  return { decide, numeric: (rule: RangeRule) => missing(rule.value) ? zero : intervalScore(rule, range(rule.value)) };
}

export function preview(
  rubric: Rubric, options: Option[], values: Values, measurements?: Measurements, scale = "100",
) {
  const { errors, fields } = inspect(rubric, options);
  if (errors.length) throw new PreviewProblem("CONFIGURATION_ERROR", errors[0]!);
  if (!/^(0|[1-9]\d*)(\.\d+)?$/.test(scale) || decimal(scale).compare(zero) <= 0)
    throw new PreviewProblem("CONFIGURATION_ERROR", "Укажите положительный максимум оценки.");
  for (const field of fields) {
    if (measurements?.timeouts.includes(metricName(field.ref))) continue;
    const value = values[field.ref];
    if (typeof value !== field.type || field.type === "number" &&
      (!Number.isSafeInteger(value) || Number(value) < 0))
      throw new PreviewProblem("TECHNICAL_ERROR", "Заполните все поля метрик. Время и количество периодов — целые неотрицательные числа.");
  }
  const { decide, numeric } = decisions(values, measurements);
  const gate = decide(rubric.gate);
  const totals = new Map<string, { earned: Fraction; maximum: Fraction }>();
  let earned = zero, maximum = zero;
  const rows = rubric.criteria.map((rule) => {
    const applies = decide(rule.applies_if);
    const excluded = !applies.pass && !applies.timeout;
    const points = excluded ? zero : decimal(rule.points);
    let score = zero;
    let checks: Fraction[] = [];
    let reason = excluded ? "Неприменим" : "";
    if (!excluded) {
      const required = decide(rule.requires);
      if (rule.model === "binary") score = decide(rule.condition).pass ? points : zero;
      else if (rule.model === "proportional") {
        const weights = rule.checks.map((c) => decimal(weighted(c) ? c.weight ?? 1 : 1));
        const total = weights.reduce((a, b) => a.add(b), zero);
        checks = rule.checks.map((c, i) =>
          decide(weighted(c) ? c.condition : c).pass ? points.mul(weights[i]!).div(total) : zero);
        score = checks.reduce((a, b) => a.add(b), zero);
      } else score = numeric(rule);
      reason = !gate.pass ? "Нет общего допуска" : !applies.pass ? "Нет ответа"
        : !required.pass ? "Условие успеха не выполнено" : "";
      if (reason) {
        score = zero;
        checks = checks.map(() => zero);
      }
    }
    earned = earned.add(score);
    maximum = maximum.add(points);
    if (rule.group) {
      const group = totals.get(rule.group) ?? { earned: zero, maximum: zero };
      totals.set(rule.group, { earned: group.earned.add(score), maximum: group.maximum.add(points) });
    }
    return { rule, earned: score.number(), maximum: points.number(), reason, checks: checks.map((x) => x.number()) };
  });
  if (maximum.compare(zero) === 0)
    throw new PreviewProblem("CONFIGURATION_ERROR", "Нет применимых баллов. Итог не определён.");
  const ratio = earned.div(maximum);
  const groups = new Map([...totals].map(([name, group]) => [name, {
    earned: group.earned.number(), maximum: group.maximum.number(),
  }]));
  return {
    rows, groups, earned: earned.number(), maximum: maximum.number(),
    percent: Number(ratio.mul(decimal(100)).hundredths()), grade: ratio.mul(decimal(scale)).hundredths(),
  };
}
