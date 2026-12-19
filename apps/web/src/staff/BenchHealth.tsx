import { lazy, Suspense, useEffect, useRef, useState } from "react";
import { benchFailure, health, mayManage, type Bench } from "./benchControl";
import type { Schema } from "./client";
import { instrumentRows, readHealth } from "./runControl";
import type { ScreenProps } from "./ui";

const BenchDiagram = lazy(() => import("./BenchDiagram"));

type Counters = Schema["BenchHealth"];
function Counter({ item, limit }: {
  item: Pick<Counters, "failures" | "quarantined" | "last_failure">; limit: number;
}) {
  return <div className={"failure-counter" + (item.quarantined ? " quarantined" : "")}>
    <strong>{item.quarantined ? "Карантин" : "Нет блокировки"}</strong>
    {" · "}Сбоев {item.failures} из {limit}
    {item.last_failure && <small>Последний сбой · {item.last_failure.code}
      {" · "}<time dateTime={item.last_failure.at}>{new Date(item.last_failure.at).toLocaleString("ru")}</time>
    </small>}
  </div>;
}

export default function BenchHealth({ api, lab, bench, initial, incidents }: ScreenProps & {
  bench: Bench; initial?: string; incidents?: (name: string) => void;
}) {
  const [open, expand] = useState(!!initial);
  const diagramButton = useRef<HTMLButtonElement>(null);
  const [diagram, reveal] = useState(false);
  const [selected, select] = useState(initial ?? "");
  const [status, show] = useState<Counters>();
  const [error, fail] = useState("");
  const [check, refresh] = useState(0);
  const allowed = mayManage(lab) && bench.state !== "UNREGISTERED";
  useEffect(() => {
    show(undefined);
    fail("");
    if (!allowed || !open) return;
    const controller = new AbortController();
    const signal = AbortSignal.any([controller.signal, AbortSignal.timeout(15000)]);
    readHealth(api, lab, bench, signal)
      .then((value) => { if (!controller.signal.aborted) show(value); })
      .catch((e) => { if (!controller.signal.aborted) fail(benchFailure(e)); });
    return () => controller.abort();
  }, [api, allowed, lab, bench, check, open]);

  const current = allowed && open ? status : undefined;
  const rows = instrumentRows(bench, current);
  const blocked = current?.quarantined || current?.instruments.some((counter) => counter.quarantined);
  return <details open={open} onToggle={(event) => expand(event.currentTarget.open)}>
    <summary>Оборудование и диагностика · {rows.length}</summary>
    <small>Стенд · {bench.id}</small>
    <small>Профиль · {bench.profile.id}</small>
    <small>SHA-256 · {bench.profile.sha256}</small>
    {mayManage(lab) && open && <>
      <div className="actions">
        <button ref={diagramButton} aria-expanded={diagram} onClick={() => { select(""); reveal(!diagram); }}>
          {diagram ? "Скрыть схему" : "Схема профиля"}
        </button>
      </div>
      {diagram && <Suspense fallback={<p role="status">Открываем схему…</p>}>
        <BenchDiagram key={bench.profile.id} api={api} lab={lab} bench={bench} selected={selected}
          select={select} incidents={incidents} />
      </Suspense>}
    </>}
    {allowed && <>
      <div className="heading">
        <h3>Блокировка стенда</h3>
        <button onClick={() => refresh(check + 1)}>Проверить блокировки</button>
      </div>
      {error ? <p role="alert">{error}</p> : current
        ? <Counter item={current} limit={current.failure_limit} /> : <p role="status">Проверяем состояние…</p>}
      {blocked && <p className="note">Устраните причину сбоя. Для снятия карантина требуется успешная диагностика
        после команды {bench.state === "MAINTENANCE" ? "«Возобновить работу»" : "«Самодиагностика» или «Восстановить»"}.</p>}
    </>}
    {!rows.length && <p>Нет данных диагностики по этой версии профиля.</p>}
    {rows.map(({ name, device, counter }) => (
      <div className="instrument" data-selected={selected === name} key={name}>
        <div className="heading">
          <b>{name}</b>
          {device ? <span className={device.status === "AVAILABLE" ? "sync" : "miss"}>{health[device.status]}</span>
            : <span>Нет данных раннера</span>}
        </div>
        {device && <>
          <small>{device.driver} · {device.driver_version}</small>
          <small>{device.channels.join(" · ")}</small>
        </>}
        {counter && current && <Counter item={counter} limit={current.failure_limit} />}
        {mayManage(lab) && <div className="actions">
          <button onClick={() => { select(name); reveal(true); diagramButton.current?.focus(); }}>Связи · {name}</button>
          {incidents && <button onClick={() => incidents(name)}>Инциденты · {name}</button>}
        </div>}
      </div>
    ))}
    {rows.length > 0 && <small>Доступность и каналы взяты из последнего сообщения раннера.
      Обновите список стендов для получения новых данных.</small>}
  </details>;
}
