import { useEffect, useMemo, useState } from "react";
import type { Schema } from "./client";
import { readMaterials, readVersion } from "./draftCommands";
import { canUse, examples } from "./materials";
import {
  initialRule, models, mutate, parseRubric, ref, scenarioOptions,
  type Condition, type Mutation, type Option, type Rubric,
} from "./rubricModel";
import { fmt, inspect, metricName, preview, PreviewProblem, sample, type Measurements, type Values } from "./rubricPreview";
import { Constant, Controls, Optional, RuleForm } from "./RubricControls";
import { Icon, type ScreenProps } from "./ui";
import "./rubric.css";

type Props = ScreenProps & {
  source: string; edit: (source: string) => void; visibility: Schema["Visibility"];
};

function Results({ rubric, options }: { rubric: Rubric; options: Option[] }) {
  const [values, setValues] = useState<Values>({});
  const [measurements, measure] = useState<Measurements>({ uncertainty: {}, timeouts: [] });
  const [scale, setScale] = useState("100");
  const { errors, fields } = inspect(rubric, options);
  const timed = fields.filter((f) => f.ref.endsWith(".elapsed_ns}"));
  const timeouts = new Set(fields.filter((field) => field.type === "string" ||
    field.quantity.endsWith(".ns")).map((field) => metricName(field.ref)));
  function example(ms: number) {
    setValues(sample(fields, ms));
    measure({ uncertainty: Object.fromEntries(timed.map((field) => [field.ref, 0])), timeouts: [] });
  }
  let summary;
  let message = "";
  let issue = "";
  if (!errors.length) {
    try {
      summary = preview(rubric, options, values, measurements, scale.trim().replace(",", "."));
    } catch (error) {
      message = (error as Error).message;
      if (error instanceof PreviewProblem) issue = error.status;
    }
  }
  return (
    <section className="card box">
      <h2>Предпросмотр</h2>
      <p>Один замер на поле. Оценки студентов не меняются.</p>
      {errors.length > 0 && <ul role="alert">{errors.map((error) => <li key={error}>{error}</li>)}</ul>}
      {fields.length > 0 && <>
        <div className="actions">
          <button onClick={() => example(5)}>Пример 5 мс</button>
          <button onClick={() => example(30)}>Пример 30 мс</button>
        </div>
        <small>В примерах погрешность равна нулю, логические поля истинны.</small>
        <details>
          <summary>Значения метрик · {fields.length}</summary>
          <small>Введите время и погрешность в наносекундах. Для неизвестной погрешности оставьте поле пустым.</small>
          {[...timeouts].map((name) => <label key={name} className="timeout">
            <input type="checkbox" checked={measurements.timeouts.includes(name)}
              onChange={(e) => measure({ ...measurements, timeouts: e.target.checked
                ? [...measurements.timeouts, name] : measurements.timeouts.filter((v) => v !== name) })} />
            Тайм-аут · {name}
          </label>)}
          {fields.map((field) => {
            if (measurements.timeouts.includes(metricName(field.ref))) return null;
            const update = (value: Values[string]) => setValues({ ...values, [field.ref]: value });
            return <div key={field.ref}>
              {field.type === "number"
                ? <label>{field.title}
                  <input type="number" min="0" step="1" value={String(values[field.ref] ?? "")}
                    onChange={(e) => update(e.target.value ? e.target.valueAsNumber : "")} />
                </label>
                : values[field.ref] === undefined
                  ? <button onClick={() => update(field.type === "boolean" ? false : "")}>Задать · {field.title}</button>
                  : <Constant label={field.title} value={values[field.ref]!} update={update} />}
              {field.quantity.endsWith(".ns") && <label>Погрешность ± нс · {metricName(field.ref)}
                <input type="number" min="0" step="1" value={measurements.uncertainty[field.ref] ?? ""}
                  onChange={(e) => measure({ ...measurements, uncertainty: {
                    ...measurements.uncertainty, [field.ref]: e.target.value ? e.target.valueAsNumber : null,
                  } })} />
              </label>}
            </div>;
          })}
        </details>
      </>}
      <label>Максимум оценки
        <input inputMode="decimal" maxLength={30} value={scale} onChange={(e) => setScale(e.target.value)} />
      </label>
      {message && <div className="note" role="status">
        <strong>{issue === "INCONCLUSIVE" ? "Неопределённый результат" : "Расчёт недоступен"}</strong>
        <p>{message}</p><small>Оценка не выставлена</small>
      </div>}
      {summary && <>
        <div className="rubric-total" role="status">
          <strong>{fmt(summary.earned)} из {fmt(summary.maximum)}</strong> · {fmt(summary.percent)} %
          <div>Оценка · {summary.grade.replace(".", ",")} из {scale}</div>
        </div>
        {summary.rows.map((item, index) => <div className="breakdown" key={index}>
          <b>{item.rule.name}</b>
          <div>{fmt(item.earned)} из {fmt(item.maximum)}</div>
          {item.reason && <small>{item.reason}</small>}
          {item.checks.length > 0 && <small>Вклад проверок · {item.checks.map(fmt).join(" + ")}</small>}
        </div>)}
        {[...summary.groups].map(([name, group]) => (
          <p key={name}>Группа {name} · {fmt(group.earned)} из {fmt(group.maximum)}</p>
        ))}
      </>}
    </section>
  );
}

const templates = examples.scenario;
const starting = "BlackPill · UART и GPIO";
const baseline = scenarioOptions(templates[starting]!);

export default function RubricEditor({ api, lab, source, edit, visibility }: Props) {
  const [catalog, setCatalog] = useState<Schema["ContentCard"][]>([]);
  const [scenario, pick] = useState(starting);
  const [options, setOptions] = useState<Option[]>(baseline);
  const [warning, warn] = useState("");
  const [error, fail] = useState("");
  const [index, choose] = useState(0);
  const [undo, remember] = useState<string[]>([]);
  const parsed = useMemo(() => {
    try {
      return { data: parseRubric(source).data };
    } catch (error) {
      return { error: (error as Error).message };
    }
  }, [source]);

  useEffect(() => {
    const controller = new AbortController();
    const signal = AbortSignal.any([controller.signal, AbortSignal.timeout(15000)]);
    readMaterials(api, lab.id, signal).then((cards) => {
      if (!controller.signal.aborted) setCatalog(cards.filter((card) =>
        card.kind === "scenario" && canUse(card, visibility)));
    }).catch(() => {
      if (!controller.signal.aborted) warn("Опубликованные сценарии недоступны. Проверьте сеанс и права.");
    });
    return () => controller.abort();
  }, [api, lab.id, visibility]);

  useEffect(() => {
    let active = true;
    const item = catalog.find((card) => card.published?.id === scenario);
    async function select() {
      const source = item ? (await readVersion(api, item.item_id, scenario)).source_yaml : templates[scenario];
      if (active && source) setOptions(scenarioOptions(source));
    }
    setOptions([]);
    void select().catch(() => {
      if (active) warn("Не удалось загрузить метрики сценария.");
    });
    return () => { active = false; };
  }, [api, catalog, scenario]);

  const optionsForBool = options.find((item) => item.type === "boolean");
  const field = options[0];
  const first: Condition = optionsForBool?.ref ?? (field
    ? { left: field.ref, operator: "eq", right: field.type === "string" ? "OK\r\n" : 0 }
    : ref("signal"));
  const rubric = parsed.data;
  if (!rubric) return (
    <div className="card box">
      {!source.trim() ? (
        <button onClick={() => edit([
          'schema_version: "1.0"', "kind: rubric", "metadata:", "  id: new_rubric",
          "  name: Новая рубрика", "criteria: []", "",
        ].join("\n"))}>Начать пустую рубрику</button>
      ) : <p role="alert">{parsed.error} Перейдите в YAML для исправления.</p>}
    </div>
  );

  const rule = rubric.criteria[index];
  const groups = new Map<string, number>();
  for (const item of rubric.criteria)
    if (item.group) groups.set(item.group, (groups.get(item.group) ?? 0) + item.points);

  function apply(change: Mutation) {
    try {
      const next = mutate(source, change);
      if (next !== source) {
        remember([...undo.slice(-9), source]);
        edit(next);
        if ("move" in change) choose(change.move + change.by);
        if ("remove" in change && change.remove.length === 2 && change.remove[0] === "criteria")
          choose(Math.max(0, index - 1));
        if ("append" in change && change.list.length === 1 && change.list[0] === "criteria")
          choose(rubric!.criteria.length);
      }
      fail("");
    } catch (error) {
      fail((error as Error).message);
    }
  }

  function add() {
    let number = rubric!.criteria.length + 1;
    while (rubric!.criteria.some((item) => item.id === "rule_" + number)) number++;
    apply({ list: ["criteria"], append: initialRule("rule_" + number, first) });
  }

  return (
    <Controls.Provider value={{ options, first, apply }}>
      <div className="rubric">
        <div className="card box rubric-bar">
          <label>Сценарий для совместимости
            <select value={scenario} onChange={(e) => { pick(e.target.value); warn(""); }}>
              {catalog.map((item) => <option key={item.item_id} value={item.published!.id}>
                {item.name} · v{item.published!.version}
              </option>)}
              {Object.keys(templates).map((name) => <option key={name} value={name}>Пример · {name}</option>)}
            </select>
          </label>
          <small>Сценарий нужен для проверки полей. При создании проверки привяжите выбранную версию.</small>
          <button disabled={!undo.length} onClick={() => {
            edit(undo.at(-1)!); remember(undo.slice(0, -1)); choose(0); fail("");
          }}>Отменить правку</button>
        </div>
        {warning && <p role="alert">{warning}</p>}
        {error && <p role="alert">{error}</p>}
        <div className="rubric-grid">
          <section className="card box">
            <h2>Структура</h2>
            <label>Название рубрики<input value={rubric.metadata.name}
              onChange={(e) => apply({ set: ["metadata", "name"], value: e.target.value })} /></label>
            <label>Код рубрики<input value={rubric.metadata.id}
              onChange={(e) => apply({ set: ["metadata", "id"], value: e.target.value })} /></label>
            <Optional label="Общий допуск" path={["gate"]} value={rubric.gate}
              hint="При невыполнении все применимые критерии получат ноль." />
            <p>Максимум · {fmt(rubric.criteria.reduce((sum, item) => sum + item.points, 0))}</p>
            {[...groups].map(([name, points]) => <small key={name}>{name} · {fmt(points)}</small>)}
            {rubric.criteria.map((item, i) => (
              <button className="rubric-item" key={i} aria-pressed={i === index} onClick={() => choose(i)}>
                <b>{i + 1}. {item.name}</b>
                <small>{item.group && item.group + " · "}{models[item.model]} · {fmt(item.points)}</small>
              </button>
            ))}
            <button onClick={add}>Добавить критерий</button>
          </section>
          <section className="card box">
            <div className="between">
              <h2>Критерий {rule && index + 1}</h2>
              {rule && <div className="actions">
                {[-1, 1].map((by) => (
                  <button key={by} aria-label={by < 0 ? "Поднять" : "Опустить"}
                    disabled={!rubric.criteria[index + by]} onClick={() => apply({ list: ["criteria"], move: index, by })}>
                    <Icon name={by < 0 ? "up" : "down"} />
                  </button>
                ))}
              </div>}
            </div>
            {rule ? <>
              <RuleForm rule={rule} index={index} key={index} />
              <button onClick={() => apply({ remove: ["criteria", index] })}>Удалить критерий</button>
            </> : <p>Добавьте критерий для начисления баллов.</p>}
          </section>
          <Results rubric={rubric} options={options} key={scenario} />
        </div>
      </div>
    </Controls.Provider>
  );
}
