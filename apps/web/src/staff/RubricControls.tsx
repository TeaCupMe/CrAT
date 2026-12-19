import { createContext, useContext, useEffect, useState } from "react";
import {
  weighted, models, type Compare, type Condition, type Literal, type Model,
  type Mutation, type Option, type Path, type Rule,
} from "./rubricModel";
import { curve, fmt, isRef } from "./rubricPreview";

type Context = { options: Option[]; first: Condition; apply: (change: Mutation) => void };
export const Controls = createContext<Context | null>(null);
const useControls = () => useContext(Controls)!;

export function Numeric({ label, value, update }: {
  label: string; value: number; update: (value: number) => void;
}) {
  return <label>{label}
    <input type="number" step="any" value={value} onChange={(event) => {
      if (Number.isFinite(event.target.valueAsNumber)) update(event.target.valueAsNumber);
    }} />
  </label>;
}

export function Constant({ value, update, label }: {
  value: Literal; update: (value: Literal) => void; label: string;
}) {
  const encoded = JSON.stringify(value).slice(1, -1);
  const [text, enter] = useState(encoded);
  const [invalid, warn] = useState(false);
  useEffect(() => { enter(encoded); warn(false); }, [encoded]);
  if (typeof value === "boolean") return (
    <label>{label}<select value={String(value)} onChange={(event) => update(event.target.value === "true")}>
      <option value="true">Да</option><option value="false">Нет</option>
    </select></label>
  );
  if (typeof value === "number") return <Numeric label={label} value={value} update={update} />;
  return <label>{label}
    <input value={text} aria-invalid={invalid} onChange={(event) => {
      enter(event.target.value);
      try {
        const decoded = JSON.parse('"' + event.target.value + '"');
        warn(false);
        update(decoded);
      } catch { warn(true); }
    }} onBlur={() => { if (invalid) { enter(encoded); warn(false); } }} />
    {invalid && <small role="alert">Проверьте экранирование. Значение пока не применено.</small>}
    <small>Конец строки · \r\n</small>
  </label>;
}

function literal(type?: Option["type"]) {
  return type === "number" ? 0 : type === "string" ? "OK\r\n" : true;
}

function Metrics({ value, choices, select, label = "Метрика" }: {
  value: string; choices: Option[]; select: (option: Option) => void; label?: string;
}) {
  return <label>{label}
    <select value={value} onChange={(e) => select(choices.find((f) => f.ref === e.target.value)!)}>
      {!choices.some((c) => c.ref === value) && <option value={value}>{value} · нет в списке</option>}
      {choices.map((f) => <option key={f.ref} value={f.ref}>{f.title}</option>)}
    </select>
  </label>;
}

const operators = { eq: "=", ne: "≠", lt: "<", le: "≤", gt: ">", ge: "≥" };

function Comparison({ value, path }: { value: Compare; path: Path }) {
  const { options, apply } = useControls();
  const left = options.find((f) => f.ref === value.left);
  const candidates = options.filter((f) => left && left.quantity === f.quantity);
  const set = (right: Literal) => apply({ set: [...path, "right"], value: right });
  return <>
    <Metrics value={String(value.left)} choices={options} select={(metric) => apply({
      set: path, value: { left: metric.ref, operator: "eq", right: literal(metric.type) },
    })} />
    <label>Сравнение
      <select value={value.operator} onChange={(event) => apply({ set: [...path, "operator"], value: event.target.value })}>
        {Object.entries(operators).map(([op, text]) =>
          <option key={op} value={op} disabled={left?.type !== "number" && !["eq", "ne"].includes(op)}>{text}</option>)}
      </select>
    </label>
    <label>С чем сравнить
      <select value={isRef(value.right) ? value.right : ""} onChange={(e) => set(e.target.value || literal(left?.type))}>
        <option value="">Постоянное значение</option>
        {isRef(value.right) && !candidates.some((c) => c.ref === value.right) &&
          <option value={value.right}>{value.right} · несовместимо</option>}
        {candidates.map((c) => <option key={c.ref} value={c.ref}>{c.title}</option>)}
      </select>
    </label>
    {!isRef(value.right) && <Constant label="Значение" value={value.right} update={set} />}
  </>;
}

function Predicate({ value, path }: { value: Condition; path: Path }) {
  const { apply, options, first } = useControls();
  const logic = options.filter((option) => option.type === "boolean");
  const type = typeof value === "string" ? "signal" : "all" in value ? "all" : "any" in value ? "any" : "compare";
  const children = typeof value === "string" ? null : "all" in value ? value.all : "any" in value ? value.any : null;
  function switchTo(kind: string) {
    const metric = options[0];
    const next = kind === "signal" ? logic[0]?.ref : kind === "compare" && metric
      ? { left: metric.ref, operator: "eq", right: literal(metric.type) }
      : { [kind]: children ?? [value] };
    apply({ set: path, value: next });
  }
  return (
    <div className="predicate">
      <label>Тип условия
        <select value={type} onChange={(e) => switchTo(e.target.value)}>
          <option value="signal" disabled={!logic.length}>Логическая метрика</option>
          <option value="compare" disabled={!options.length}>Сравнение</option>
          <option value="all">Все условия</option>
          <option value="any">Любое условие</option>
        </select>
      </label>
      {typeof value === "string"
        ? <Metrics value={value} choices={logic} select={(m) => apply({ set: path, value: m.ref })} />
        : "left" in value && <Comparison value={value} path={path} />}
      {children && <>
        {children.map((item, index) => (
          <div key={index}>
            <Predicate value={item} path={[...path, type, index]} />
            <button disabled={children.length <= 1} onClick={() => apply({ remove: [...path, type, index] })}>
              Удалить условие {index + 1}
            </button>
          </div>
        ))}
        <button onClick={() => apply({ list: [...path, type], append: first })}>Добавить условие</button>
      </>}
    </div>
  );
}

export function Optional({ label, path, value, hint }: {
  label: string; path: Path; value?: Condition; hint: string;
}) {
  const { apply, first } = useControls();
  return (
    <details>
      <summary>{label} · {value ? "Задано" : "Нет"}</summary>
      <small>{hint}</small>
      {value && <Predicate path={path} value={value} />}
      <button onClick={() => apply(value ? { remove: path } : { set: path, value: first })}>
        {value ? "Убрать" : "Добавить"} · {label.toLowerCase()}
      </button>
    </details>
  );
}

function Plot({ rule }: { rule: Extract<Rule, { model: "linear" | "stepped" }> }) {
  if (rule.model === "linear" ? rule.full_at === rule.zero_at
      : !rule.bands.length || rule.bands.some((b, i) => i > 0 && b.up_to <= rule.bands[i - 1]!.up_to))
    return <p>Проверьте границы для построения графика.</p>;
  const bounds = rule.model === "linear" ? [rule.full_at, rule.zero_at] : rule.bands.map((band) => band.up_to);
  const low = Math.min(0, ...bounds), high = Math.max(1, ...bounds) * 1.1;
  const position = (x: number, y: number) => [
    8 + 284 * (x - low) / (high - low), 92 - 84 * y / (rule.points || 1),
  ].join(",");
  const coords = [low, ...bounds.sort((a, b) => a - b), high]
    .flatMap((x, i) => {
      const current = position(x, curve(rule, x));
      if (rule.model === "linear" || !i || i > rule.bands.length) return [current];
      return [current, position(x, rule.bands[i]?.points ?? rule.otherwise)];
    });
  return (
    <figure>
      <svg viewBox="0 0 300 100" role="img" aria-label="Баллы в зависимости от значения метрики">
        <path d="M8 8 V92 H292" fill="none" stroke="currentColor" />
        <polyline points={coords.join(" ")} fill="none" stroke="var(--link)" strokeWidth="3" />
      </svg>
      <figcaption>Значение от {fmt(low)} до {fmt(high)} · максимум {fmt(rule.points)}</figcaption>
    </figure>
  );
}

export function RuleForm({ rule, index }: { rule: Rule; index: number }) {
  const { apply, options, first } = useControls();
  const numbers = options.filter((option) => option.type === "number");
  const path = ["criteria", index];
  const set = (field: string, value: unknown) => apply({ set: [...path, field], value });
  return <>
    <label>Название критерия<input value={rule.name} onChange={(e) => set("name", e.target.value)} /></label>
    <div className="pair">
      <label>Идентификатор<input value={rule.id} onChange={(e) => set("id", e.target.value)} /></label>
      <label>Группа<input value={rule.group ?? ""} placeholder="Например, uart"
        onChange={(e) => e.target.value ? set("group", e.target.value) : apply({ remove: [...path, "group"] })} /></label>
    </div>
    <Numeric label="Стоимость" value={rule.points} update={(n) => set("points", n)} />
    <label>Модель начисления
      <select value={rule.model} onChange={(e) => apply({
        index, model: e.target.value as Model, first, numeric: numbers[0]?.ref ?? "",
      })}>
        {Object.entries(models).map(([model, title]) => <option key={model} value={model}
          disabled={!numbers.length && ["linear", "stepped"].includes(model)}>{title}</option>)}
      </select>
    </label>
    <small>При смене модели параметры начисления заменяются.</small>
    {rule.model === "binary" && <Predicate path={[...path, "condition"]} value={rule.condition} />}
    {rule.model === "proportional" && <>
      {rule.checks.map((c, i) => {
        const route = [...path, "checks", i];
        return <fieldset key={i}>
          <legend>Проверка {i + 1}</legend>
          <Predicate path={weighted(c) ? [...route, "condition"] : route} value={weighted(c) ? c.condition : c} />
          <Numeric label="Вес" value={weighted(c) ? c.weight ?? 1 : 1} update={(weight) => apply(
            weighted(c) ? { set: [...route, "weight"], value: weight } : { set: route, value: { condition: c, weight } }
          )} />
          <button disabled={rule.checks.length < 2} onClick={() => apply({ remove: route })}>Удалить проверку</button>
        </fieldset>;
      })}
      <button onClick={() => apply({ list: [...path, "checks"], append: first })}>Добавить проверку</button>
    </>}
    {(rule.model === "linear" || rule.model === "stepped") && <>
      <Metrics value={rule.value} choices={numbers} select={(m) => set("value", m.ref)} />
      <small>{rule.value.endsWith(".elapsed_ns}") ? "Время в наносекундах" : "Количество периодов"}</small>
      {rule.model === "linear" ? <div className="pair">
        <Numeric label="Полный балл при" value={rule.full_at} update={(n) => set("full_at", n)} />
        <Numeric label="Ноль при" value={rule.zero_at} update={(n) => set("zero_at", n)} />
      </div> : <>
        {rule.bands.map((band, i) => {
          const route = [...path, "bands", i];
          return <fieldset key={i}>
            <legend>Ступень {i + 1}</legend>
            <div className="pair">
              <Numeric label="До включительно" value={band.up_to}
                update={(value) => apply({ set: [...route, "up_to"], value })} />
              <Numeric label="Баллы" value={band.points}
                update={(value) => apply({ set: [...route, "points"], value })} />
            </div>
            <button disabled={rule.bands.length < 2} onClick={() => apply({ remove: route })}>Удалить ступень</button>
          </fieldset>;
        })}
        <button onClick={() => apply({ list: [...path, "bands"], append: {
          up_to: (rule.bands.at(-1)?.up_to ?? 0) + 1, points: 0,
        } })}>Добавить ступень</button>
        <Numeric label="Выше последней границы" value={rule.otherwise} update={(n) => set("otherwise", n)} />
      </>}
      <Plot rule={rule} />
    </>}
    <Optional label="Условие успеха" path={[...path, "requires"]} value={rule.requires}
      hint="Если условие не выполнено, начисляется ноль, стоимость остаётся в максимуме." />
    <Optional label="Применимость" path={[...path, "applies_if"]} value={rule.applies_if}
      hint="Если критерий неприменим к варианту, его стоимость исключается из максимума." />
  </>;
}
