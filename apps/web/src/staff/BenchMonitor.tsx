import { useCallback, useEffect, useRef, useState } from "react";
import type { Schema } from "./client";
import type { Bench } from "./benchControl";
import {
  createReadReceipt, elapsed, feedError, notificationTitles, readNotices, readQueue,
  readIncidents, reasons, stages, type DeviceScope, type QueueFilter, type NoticeFilter,
} from "./queueFeed";
import { Icon, type ScreenProps } from "./ui";
import MaintenancePlan, { type DrainRequest } from "./MaintenancePlan";
import "./monitor.css";

export type Target = { pane: "pi" } | { pane: "benches"; bench?: string; instrument?: string } | { pane: "queue"; work?: string } | { pane: "notices"; device?: DeviceScope };
type Props = ScreenProps & {
  benches: Bench[]; schedule?: DrainRequest; target: Target; jump: (target: Target) => void; locked: boolean;
};
type Notice = Schema["StaffNotification"];
type Feed<T> = { page?: T; error?: string };
const time = (date: string) => new Date(date).toLocaleString("ru");
const stateNames = { QUEUED: "Ожидает", ACTIVE: "В работе", HISTORY: "История" };

export function useFeed<T>(read: (signal: AbortSignal) => Promise<T>) {
  const [state, show] = useState<Feed<T>>({});
  const [sequence, reload] = useState(0);
  useEffect(() => {
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout>;
    async function fetchPage() {
      try {
        const page = await read(AbortSignal.any([controller.signal, AbortSignal.timeout(15000)]));
        if (!controller.signal.aborted) show({ page });
      } catch (e) {
        if (!controller.signal.aborted) show({ error: feedError(e) });
      }
      if (!controller.signal.aborted) timer = setTimeout(fetchPage, 30000);
    }
    show({});
    void fetchPage();
    return () => { controller.abort(); clearTimeout(timer); };
  }, [read, sequence]);
  return { ...state, refresh: () => reload((value) => value + 1) };
}

function Pager({ cursor, next, go }: { cursor?: string; next?: string | null; go: (value?: string) => void }) {
  return <div className="actions">
    {cursor && <button onClick={() => go()}>В начало</button>}
    {next && <button onClick={() => go(next)}>Дальше<Icon name="right" /></button>}
  </div>;
}

function Queue({ api, lab, initial, benches, jump, schedule }: Pick<Props, "api" | "lab" | "benches" | "jump" | "schedule"> & { initial?: string }) {
  const [filter, change] = useState<QueueFilter>({ work_id: initial });
  const { page, error, refresh } = useFeed(useCallback((signal) =>
    readQueue(api, lab, filter, signal), [api, lab, filter]));
  function update(next: Partial<QueueFilter>) {
    change({ ...filter, cursor: undefined, ...next });
  }
  const equipment = new Map(benches.map((bench) => [bench.id, bench]));
  const bindings = new Set(page?.binding_ids);
  if (filter.binding_id) bindings.add(filter.binding_id);
  return <section className="monitor card box" aria-label="Очередь испытаний">
    <div className="heading">
      <h2>Очередь испытаний</h2>
      <button onClick={refresh}>Обновить очередь</button>
    </div>
    <p>Сначала новые события. Порядок назначения определяет планировщик.</p>
    <div className="queue-fields">
      <label>Этап
        <select value={filter.state ?? ""} onChange={(e) => update({ state: e.target.value as QueueFilter["state"] || undefined })}>
          <option value="">{filter.work_id ? "Все этапы" : "Ожидание и работа"}</option>
          {Object.entries(stateNames).map(([value, text]) => <option key={value} value={value}>{text}</option>)}
        </select>
      </label>
      <label>Стенд
        <select value={filter.bench_id ?? ""} onChange={(e) => update({ bench_id: e.target.value || undefined })}>
          <option value="">Все стенды</option>
          {benches.map((bench) => <option key={bench.id} value={bench.id}>{bench.name}</option>)}
        </select>
      </label>
      <label>Привязка Moodle
        <select value={filter.binding_id ?? ""} onChange={(e) => update({ binding_id: e.target.value || undefined })}>
          <option value="">Все привязки</option>
          {[...bindings].map((id) => <option key={id}>{id}</option>)}
        </select>
      </label>
      <button onClick={() => change({})}>Сбросить фильтры</button>
    </div>
    {filter.work_id && <p>Одна работа · <code>{filter.work_id}</code> <button onClick={() => update({ work_id: undefined })}>Все работы</button></p>}
    {filter.bench_id && <p>Для ожидающих работ фильтр показывает совместимые стенды. Числа относятся ко всей лаборатории.</p>}
    {error ? <p role="alert">{error}</p> : !page ? <p role="status">Загружаем очередь…</p> : <>
      <p>Снимок · {time(page.observed_at)} · Обновление каждые 30 с</p>
      {!page.items.length && <p>По этому запросу работ нет.</p>}
      {page.items.map((item) => {
        const bench = item.bench_id && equipment.get(item.bench_id);
        return <article key={item.state + item.id}>
          <div className="heading">
            <strong>{item.origin === "TEST" ? "Тестовый запуск" : "Сдача"} · {stateNames[item.state]}</strong>
            <span>{time(item.since)}{item.state === "QUEUED" && " · Ожидание " + elapsed(item.since, page.observed_at)}</span>
          </div>
          <small>Работа · <code>{item.work_id}</code></small>
          {item.binding_id && <small>Привязка · <code>{item.binding_id}</code></small>}
          {item.run_status && <p>{stages[item.run_status]} · Запуск <code>{item.id}</code></p>}
          {item.reason && <p>{reasons[item.reason]} Совместимо · {item.compatible} · Доступно сейчас · {item.available}</p>}
          <div className="actions">
            {item.bench_id && <button onClick={() => jump({ pane: "benches", bench: item.bench_id! })}>
              Стенд · {bench ? bench.name : item.bench_id}
            </button>}
            {!filter.work_id && <button onClick={() => change({ work_id: item.work_id })}>История работы</button>}
          </div>
          {bench && item.state === "ACTIVE" && lab.roles.includes("admin") && (
            bench.state === "BUSY" ? <MaintenancePlan key={bench.id + ":" + bench.revision}
              api={api} lab={lab} bench={bench} run={item} schedule={schedule} />
              : <small>Обновите список стендов перед планированием обслуживания.</small>
          )}
        </article>;
      })}
    </>}
    <Pager cursor={filter.cursor} next={page?.next_cursor} go={(cursor) => update({ cursor })} />
  </section>;
}

export default function BenchMonitor({ api, lab, benches, target, jump, locked, schedule }: Props) {
  const [filter, change] = useState<NoticeFilter>({});
  const [busy, mark] = useState("");
  const [message, notify] = useState("");
  const [confirm] = useState(() => createReadReceipt(api));
  const writing = useRef<AbortController | undefined>(undefined);
  const active = target.pane === "notices";
  const device = active ? target.device : undefined;
  const { page, error, refresh } = useFeed(useCallback((signal) =>
    device ? readIncidents(api, lab, filter, device, signal) : readNotices(api, lab, active ? filter : {}, signal, !active),
  [api, lab, filter, active, device]));
  useEffect(() => () => writing.current?.abort(), []);
  async function acknowledge(item: Notice) {
    if (writing.current) return;
    const controller = new AbortController();
    writing.current = controller;
    mark(item.id);
    notify("");
    try {
      await confirm(lab, item, AbortSignal.any([controller.signal, AbortSignal.timeout(15000)]));
    } catch (e) {
      if (!controller.signal.aborted) notify(feedError(e));
    } finally {
      writing.current = undefined;
      if (!controller.signal.aborted) { mark(""); refresh(); }
    }
  }
  return <>
    <nav className="actions bench-tabs" aria-label="Наблюдение за стендами">
      <button aria-pressed={target.pane === "benches"} disabled={locked || !!busy} onClick={() => jump({ pane: "benches" })}>
        <Icon name="chip" />Оборудование
      </button>
      <button aria-pressed={target.pane === "pi"} disabled={locked || !!busy} onClick={() => jump({ pane: "pi" })}>
        <Icon name="chip" />Raspberry Pi
      </button>
      <button aria-pressed={target.pane === "queue"} disabled={locked || !!busy} onClick={() => jump({ pane: "queue" })}>
        <Icon name="list" />Очередь
      </button>
      <button aria-pressed={active} disabled={locked || !!busy} onClick={() => jump({ pane: "notices" })}>
        <Icon name="warn" />Уведомления{page && " · " + page.unread_count}
      </button>
    </nav>
    {target.pane === "queue" && <Queue key={target.work} api={api} lab={lab} benches={benches} jump={jump} initial={target.work} schedule={schedule} />}
    {active && <section className="monitor card box" aria-label="Уведомления лаборатории">
      <div className="heading">
        <h2>Уведомления лаборатории</h2>
        <button disabled={!!busy} onClick={refresh}>Обновить уведомления</button>
      </div>
      {device && <div className="actions">
        <strong>Прибор · {device.instrument}</strong>
        <button disabled={!!busy} onClick={() => jump({ pane: "benches", ...device })}>К прибору</button>
        <button disabled={!!busy} onClick={() => jump({ pane: "notices" })}>Все уведомления</button>
      </div>}
      <p>Счётчик показывает все непрочитанные события лаборатории. Обновление каждые 30 с.</p>
      <div className="queue-fields">
        <label>Важность<select value={filter.severity ?? ""} disabled={!!busy}
          onChange={(e) => change({ ...filter, severity: e.target.value as Notice["severity"] || undefined, cursor: undefined })}>
          <option value="">Любая</option>
          <option value="CRITICAL">Критические</option>
          <option value="WARNING">Предупреждения</option>
        </select></label>
        <label>Прочтение<select disabled={!!busy} value={filter.unread === undefined ? "" : String(filter.unread)}
          onChange={(e) => change({ ...filter, unread: e.target.value ? e.target.value === "true" : undefined, cursor: undefined })}>
          <option value="">Все</option>
          <option value="true">Непрочитанные</option>
          <option value="false">Прочитанные</option>
        </select></label>
      </div>
      {message && <p role="alert">{message}</p>}
      {error ? <p role="alert">{error}</p> : !page ? <p role="status">Ищем события…</p> : <>
        {!page.items.length && <p>{page.next_cursor ? "На этих страницах событий нет. Перейдите дальше." : "Событий по этому запросу нет."}</p>}
        {page.items.map((item) => (
          <article key={item.id} className={item.severity}>
            <div className="heading">
              <strong>{notificationTitles[item.code]}{item.instrument && " · " + item.instrument}</strong>
              <span>{item.severity === "CRITICAL" ? "Критическое" : "Предупреждение"}</span>
            </div>
            <small>{time(item.created_at)} · {item.read_at ? "Прочитано" : "Не прочитано"}</small>
            {item.resolved_at && <small>Устранено · {time(item.resolved_at)}</small>}
            <div className="actions">
              {item.bench_id && <button disabled={!!busy} onClick={() => jump({ pane: "benches", bench: item.bench_id!, instrument: item.instrument ?? undefined })}>
                Стенд · {benches.find((b) => b.id === item.bench_id)?.name ?? item.bench_id}
              </button>}
              {item.work_id && <button disabled={!!busy} onClick={() => jump({ pane: "queue", work: item.work_id! })}>К работе</button>}
              {!item.read_at && <button disabled={!!busy} onClick={() => void acknowledge(item)}>
                {busy === item.id ? "Отмечаем…" : "Отметить прочитанным"}
              </button>}
            </div>
          </article>
        ))}
      </>}
      {!busy && <Pager cursor={filter.cursor} next={page?.next_cursor} go={(cursor) => change({ ...filter, cursor })} />}
    </section>}
  </>;
}
