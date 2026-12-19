import { useEffect, useRef, useState } from "react";
import type { Schema, StaffClient } from "./client";
import {
  compareSource, fullWindow, readIndex, readWindow, TraceProblem,
  type Fragment, type Index, type Page, type Source, type WindowNs,
} from "./measurements";
import { modes } from "./evidence";
import { exportTrace, refreshIndex, type Format } from "./traceExport";
import { adjustWindow, alignedWindow, delta } from "./traceMath";
import Waveforms from "./Waveforms";
import "./measurements.css";

type Choice = { id: string; label: string };
type Props = {
  report?: Schema["StaffReport"];
  api: StaffClient; source: Source; alternatives: Choice[]; criterion?: string; close: () => void;
};
type Metric = Schema["MeasurementMetric"];

const names: Record<Metric["status"], string> = {
  ok: "Получено", uncertain: "Неопределённость", timeout: "Тайм-аут",
  skipped: "Пропуск", technical_error: "Ошибка",
};

function display(metric: Metric) {
  const text = typeof metric.value === "boolean" ? metric.value ? "Да" : "Нет"
    : metric.value === null ? "—" : JSON.stringify(metric.value).slice(1, -1);
  return <>
    {text} {metric.unit === "ns" ? "нс" : metric.unit}
    {metric.uncertainty_ns !== null && <> ± {metric.uncertainty_ns} нс</>}
    <small>{names[metric.status]}</small>
  </>;
}

function Metrics({ part, other }: { part: Fragment; other?: Fragment }) {
  if (!part.metrics.length) return <p>Для записи метрики не заданы.</p>;
  return <div className="scope-scroll">
    <table>
      <thead><tr><th>Метрика</th><th>Значение</th>{other && <><th>Сравнение</th><th>Изменение</th></>}</tr></thead>
      <tbody>{part.metrics.map((metric, i) => {
        const second = other?.metrics.find((m) => m.id === metric.id && m.quantity === metric.quantity && m.unit === metric.unit);
        return <tr key={i}>
          <th>{metric.id}<small>{metric.quantity}</small></th>
          <td>{display(metric)}</td>
          {other && <>
            <td>{second ? display(second) : "—"}</td>
            <td>{second && second.status === "ok" && metric.status === "ok"
              ? delta(metric.value, second.value) : "—"}</td>
          </>}
        </tr>;
      })}</tbody>
    </table>
  </div>;
}

const describe = (part: Fragment) => [part.test, "№" + part.iteration, part.measurement, part.channels.join(", ")].join(" · ");
const problem = (error: unknown) => error instanceof TraceProblem ? error.message
  : "Не удалось прочитать запись. Проверьте доступ и обновите данные.";

function Download({ api, source, index, part, bounds, digital }: {
  api: StaffClient; source: Source; index: Index; part: Fragment; bounds: WindowNs; digital: boolean;
}) {
  const active = useRef<AbortController | undefined>(undefined);
  const [busy, wait] = useState(false);
  const [error, fail] = useState("");
  useEffect(() => () => active.current?.abort(), [index, part, bounds]);
  async function save(format: Format) {
    active.current?.abort();
    const controller = new AbortController();
    active.current = controller;
    wait(true);
    fail("");
    try {
      const signal = AbortSignal.any([controller.signal, AbortSignal.timeout(30000)]);
      const blob = await exportTrace(api, source, index, part.id, bounds, format, signal);
      signal.throwIfAborted();
      const anchor = document.createElement("a");
      anchor.href = URL.createObjectURL(blob);
      const name = source.evidence?.mode ?? "test";
      anchor.download = name + "-measurements-" + index.run_id + "." + format;
      anchor.click();
      setTimeout(() => URL.revokeObjectURL(anchor.href), 30000);
    } catch (e) {
      if (!controller.signal.aborted) fail(problem(e));
    } finally {
      if (active.current === controller) wait(false);
    }
  }
  return <>
    <div className="actions">
      <button disabled={busy} onClick={() => save("csv")}>CSV · сводка</button>
      <button disabled={busy} onClick={() => save("json")}>JSON · сводка</button>
      {source.evidence?.mode === "physical" && <button disabled={busy} onClick={() => save("window.json")}>JSON · события окна</button>}
      {digital && <button disabled={busy} onClick={() => save("vcd")}>VCD · окно GPIO</button>}
    </div>
    {error && <p role="alert">{error}</p>}
  </>;
}

type RecordProps = Pick<Props, "api" | "alternatives" | "source"> & {
  index: Index; part: Fragment; choose: (id: string) => void;
};

function RecordView({ api, source, index, part, choose, alternatives }: RecordProps) {
  const [bounds, zoom] = useState(() => fullWindow(part));
  const [comparison, compare] = useState("");
  const [view, show] = useState<{ page: Page; other?: Fragment; overlay?: Page }>();
  const [error, fail] = useState("");
  const repeated = index.fragments.filter((entry) => entry.test === part.test &&
    entry.measurement === part.measurement && entry.id !== part.id);
  const { kind, id, evidence } = source;
  useEffect(() => {
    const controller = new AbortController();
    const signal = AbortSignal.any([controller.signal, AbortSignal.timeout(30000)]);
    show(undefined);
    fail("");
    const load = async () => {
      const base = { kind, id, evidence };
      if (comparison) await refreshIndex(api, base, index, signal);
      const page = await readWindow(api, base, index, part, bounds, signal);
      if (!comparison) return { page };
      const inRun = comparison.startsWith("repeat-");
      const target = inRun ? base : await compareSource(api, base, comparison, signal);
      const alternate = inRun ? index : await readIndex(api, target, signal);
      if (!alternate.available) throw new TraceProblem("Сравниваемая запись недоступна.");
      if (alternate.scenario_sha256 !== index.scenario_sha256)
        throw new TraceProblem("Версии сценария различаются. Сравнение сигналов и метрик недоступно.");
      const other = alternate.fragments.find((f) =>
        f.test === part.test && f.measurement === part.measurement &&
        (inRun ? "repeat-" + f.id === comparison : f.iteration === part.iteration));
      if (!other || JSON.stringify(other.channels) !== JSON.stringify(part.channels))
        throw new TraceProblem("Нет совпадающего измерения с теми же каналами.");
      const aligned = alignedWindow(part, bounds, other);
      if (!aligned) throw new TraceProblem("Окно за пределами второго фрагмента. Вернитесь к полной записи.");
      const overlay = await readWindow(api, target, alternate, other, aligned, signal);
      return { page, other, overlay };
    };
    load().then((data) => { if (!controller.signal.aborted) show(data); })
      .catch((e) => { if (!controller.signal.aborted) fail(problem(e)); });
    return () => controller.abort();
  }, [api, kind, id, evidence, part, index, bounds, comparison]);
  const span = bounds.to_ns - bounds.from_ns;
  const full = span === part.end_ns - part.start_ns;
  return <>
    {(alternatives.length > 0 || repeated.length > 0) && <label>Сравнить с
      <select value={comparison} onChange={(e) => compare(e.target.value)}>
        <option value="">Без сравнения</option>
        {repeated.map((entry) => <option key={entry.id} value={"repeat-" + entry.id}>Повтор №{entry.iteration}</option>)}
        {alternatives.map((item) => <option key={item.id} value={item.id}>{item.label}</option>)}
      </select>
    </label>}
    <h3>{part.measurement} · {part.clock}</h3>
    <small>Окно {bounds.from_ns} … {bounds.to_ns} нс по часам записи</small>
    <div className="actions">
      <button disabled={bounds.from_ns === part.start_ns} onClick={() => zoom(adjustWindow(part, bounds, "left"))}>Раньше</button>
      <button disabled={span <= 1} onClick={() => zoom(adjustWindow(part, bounds, "in"))}>Приблизить</button>
      <button disabled={full} onClick={() => zoom(adjustWindow(part, bounds, "out"))}>Отдалить</button>
      <button disabled={bounds.to_ns === part.end_ns} onClick={() => zoom(adjustWindow(part, bounds, "right"))}>Позже</button>
      <button disabled={full} onClick={() => zoom(fullWindow(part))}>Весь фрагмент</button>
    </div>
    {error ? <p role="alert">{error}</p> : !view ? <p role="status">Читаем окно сигнала…</p> : <>
      <Waveforms part={part} page={view.page} overlay={view.overlay} zoom={zoom} />
      {(source.kind === "test" || index.evaluation_id) && <>
        <h3>Метрики фрагмента</h3>
        <Metrics part={part} other={view.other} />
      </>}
      {!!view.overlay?.uart.length && <details><summary>UART второй записи</summary>
        <Waveforms part={view.other!} page={view.overlay} zoom={(window) => {
          const aligned = alignedWindow(view.other!, window, part);
          if (aligned) zoom(aligned);
        }} />
      </details>}
      <Download api={api} source={source} index={index} part={part} bounds={bounds}
        digital={!!view.page.channels.length} />
    </>}
    {!!repeated.length && <details>
      <summary>Повторения · {repeated.length + 1}</summary>
      {[part, ...repeated].sort((a, b) => a.iteration - b.iteration).map((entry) => <div key={entry.id}>
        <button onClick={() => choose(entry.id)}>Повтор №{entry.iteration}</button>
        <Metrics part={entry} />
      </div>)}
    </details>}
  </>;
}

export default function MeasurementViewer({ api, source, alternatives, criterion, close, report }: Props) {
  const [index, show] = useState<Index>();
  const [error, fail] = useState("");
  const [selected, choose] = useState("");
  const [filter, limit] = useState(criterion ?? "");
  const [reload, refresh] = useState(0);
  const { kind, id, evidence } = source;
  useEffect(() => {
    const controller = new AbortController();
    show(undefined);
    fail("");
    const signal = AbortSignal.any([controller.signal, AbortSignal.timeout(20000)]);
    readIndex(api, { kind, id, evidence }, signal, report)
      .then((data) => { if (!controller.signal.aborted) show(data); })
      .catch((e) => { if (!controller.signal.aborted) fail(problem(e)); });
    return () => controller.abort();
  }, [api, kind, id, evidence, reload, report]);
  const title = useRef<HTMLHeadingElement>(null);
  useEffect(() => { title.current?.focus(); }, []);
  const entries = index?.fragments.filter((f) => !filter || f.criteria_ids.includes(filter)) ?? [];
  const part = entries.find((f) => f.id === selected) ?? entries[0];
  const criteria = [...new Set(index?.fragments.flatMap((f) => f.criteria_ids))];
  return <section className="measurements" aria-label="Измерения">
    <div className="heading">
      <h2 ref={title} tabIndex={-1}>Измерения{evidence && " · " + modes[evidence.mode]}</h2>
      <div className="actions">
        <button onClick={() => refresh(reload + 1)}>Перечитать</button>
        <button onClick={close}>Закрыть измерения</button>
      </div>
    </div>
    {error ? <p role="alert">{error}</p> : !index ? <p role="status">Ищем записи…</p>
      : !index.available ? <p role="status">{index.reason || "Измерения недоступны."}</p>
      : <>
        {evidence?.mode === "physical" && <p>
          RX отмечен по блокам чтения CP2102. TX отмечает начало отправки.
          Интервалы показывают время хоста без подтверждённой точности на линии.
        </p>}
        <small>Запуск {index.run_id} · Сценарий SHA-256 {index.scenario_sha256}</small>
        <div className="scope-fields">
          {(criteria.length > 0 || filter) && <label>Критерий
            <select value={filter} onChange={(e) => { limit(e.target.value); choose(""); }}>
              <option value="">Все критерии</option>
              {filter && !criteria.includes(filter) && <option>{filter}</option>}
              {criteria.map((key) => <option key={key}>{key}</option>)}
            </select>
          </label>}
          {part && <label>Фрагмент
            <select value={part.id} onChange={(e) => choose(e.target.value)}>
              {entries.map((entry) => <option key={entry.id} value={entry.id}>{describe(entry)}</option>)}
            </select>
          </label>}
        </div>
        {part ? <RecordView key={part.id} index={index} api={api} source={source} alternatives={alternatives}
          part={part} choose={choose} /> : <p>Нельзя связать критерий с записью. Выберите все критерии.</p>}
      </>}
  </section>;
}
