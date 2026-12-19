import { useCallback, useEffect, useMemo, useState, type ReactNode } from "react";
import type { ScreenProps } from "./ui";
import { readBenchProfile } from "./profileConnections";
import { canEnroll, driverNames, indications, readMonitors, type Monitor } from "./piEnrollment";
import { useFeed } from "./BenchMonitor";

type Props = ScreenProps & {
  locked: boolean; add?: () => void; form?: ReactNode;
  issue: (monitor: Monitor) => void;
  ticket?: { id: string; content: ReactNode; dismiss: () => void };
};

function Instruments({ api, lab, monitor }: ScreenProps & { monitor: Monitor }) {
  const [models, label] = useState<Map<string, string>>();
  const [failed, fail] = useState(false);
  const { bench_id, profile: { id, version, sha256 } } = monitor;
  const ref = useMemo(() => ({ id: bench_id, profile: { id, version, sha256 } }), [bench_id, id, version, sha256]);
  useEffect(() => {
    const controller = new AbortController();
    const signal = AbortSignal.any([controller.signal, AbortSignal.timeout(15000)]);
    readBenchProfile(api, lab, ref, signal).then(({ profile }) => {
      if (!controller.signal.aborted)
        label(new Map(Object.entries(profile.instruments).map(([name, device]) => [name, device.model])));
    }).catch(() => { if (!controller.signal.aborted) fail(true); });
    return () => controller.abort();
  }, [api, lab, ref]);
  return <>
    {failed && <p role="alert">Не удалось сверить модели с профилем. Обновите список и проверьте права.</p>}
    {!monitor.instruments.length && <p>Пока нет сведений о приборах.</p>}
    {monitor.instruments.map((item) => (
      <div className="instrument" key={item.instrument}>
        <strong>{driverNames[item.driver]} · {item.instrument}</strong>
        {models?.has(item.instrument) && <small>В профиле · {models.get(item.instrument)}</small>}
        <p>{indications[item.presence]}</p>
      </div>
    ))}
  </>;
}

export default function PiMonitors({ api, lab, locked, add, form, issue, ticket }: Props) {
  const { page, error } = useFeed(useCallback((signal) => readMonitors(api, lab, signal), [api, lab]));
  const [expanded, expand] = useState("");
  useEffect(() => {
    // The key's countdown unmounts when a new report supersedes this card.
    // Clear the in-memory key as well, even after a temporary polling error.
    if (ticket && (error || (page && !page.some((item) => item.bench_id === ticket.id && !item.registered))))
      ticket.dismiss();
  }, [page, error, ticket]);
  return <section aria-label="Пассивное наблюдение Raspberry Pi">
    <div className="card box new-bench">
      <div className="heading">
        <h2>Наблюдение за Raspberry Pi</h2>
        {add && <button className="primary" disabled={locked || !page} onClick={add}>Добавить наблюдение</button>}
      </div>
      <p>Только присутствие приборов и права доступа. Наблюдатель не получает задания, не открывает UART,
        не управляет GPIO и не прошивает плату. Показания не подтверждают исправность или допуск стенда.</p>
      <p>Обновление каждые 30 с. На странице «Оборудование» отдельно доступны виртуальные стенды.</p>
      {!add && !form && <p>Для добавления опубликуйте аппаратный профиль лаборатории или общий профиль.</p>}
      {page && form}
      <details className="pi-steps">
        <summary>Регистрация и запуск на Raspberry Pi</summary>
        <p>Подготовьте карту оборудования и каталог состояния. Получите одноразовый ключ у нужной записи
          и введите его в скрытое поле регистрации на Raspberry Pi.</p>
        {location.protocol === "https:"
          ? <code>crat-runner register-monitor-pi --state /var/lib/crat-monitor --origin {location.origin}</code>
          : <p>Откройте панель по HTTPS для регистрации наблюдателя.</p>}
        <p>Запустите наблюдение. Для одной проверки добавьте <code>--once</code>.</p>
        <code>crat-runner monitor-pi --state /var/lib/crat-monitor --map /etc/crat-runner/pi3-map.json</code>
      </details>
    </div>
    {error ? <p role="alert">{error}</p> : !page ? <p role="status">Загружаем наблюдения…</p>
      : !page.length ? <p>В этой лаборатории наблюдений пока нет.</p>
      : <div className="tiles">
        {page.map((monitor) => {
          const id = monitor.bench_id;
          return <article className="card box bench" key={id}>
            <div className="heading">
              <h2>{monitor.name}</h2>
              <b>{!monitor.registered ? "Ждёт регистрации" : monitor.online ? "На связи" : "Нет связи"}</b>
            </div>
            <small>Без допуска к испытаниям · r{monitor.revision}</small>
            <small>Идентификатор · {id}</small>
            <small>Профиль · v{monitor.profile.version} · {monitor.profile.id}</small>
            <p>Последний отчёт · {monitor.last_seen ? new Date(monitor.last_seen).toLocaleString("ru") : "Нет данных"}</p>
            {!monitor.online && monitor.instruments.length > 0 &&
              <p className="note">Показаны последние известные сведения. Состояние могло измениться.</p>}
            {monitor.registered && <>
              <button aria-expanded={expanded === id} onClick={() => expand(expanded === id ? "" : id)}>
                {expanded === id ? "Скрыть приборы" : "Показать приборы"} · {monitor.instruments.length}
              </button>
              {expanded === id && <Instruments key={monitor.profile.id} api={api} lab={lab} monitor={monitor} />}
            </>}
            {ticket?.id === id && !monitor.registered ? ticket.content : monitor.invitation_pending ?
              <p>Приглашение уже выдано. Повторный просмотр недоступен.</p>
              : canEnroll(monitor) && <button disabled={locked} onClick={() => issue(monitor)}>Выдать ключ наблюдения</button>}
          </article>;
        })}
      </div>}
  </section>;
}
