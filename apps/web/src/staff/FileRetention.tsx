import { useEffect, useRef, useState } from "react";
import type { Source } from "./measurements";
import type { ScreenProps } from "./ui";
import {
  holds, kinds, protectFiles, readRetention, retentionError, validReason, type View,
} from "./retention";
import "./retention.css";

function Stamp({ value }: { value: string }) {
  return <time dateTime={value}>{new Date(value).toLocaleString("ru", { timeZoneName: "short" })}</time>;
}

function Inventory({ view, trial }: { view: View; trial: boolean }) {
  const erased = view.artifacts.some((entry) => entry.deleted_at);
  return <>
    <p>{view.protected ? "Файлы защищены от автоматической очистки." : "Защита от очистки не установлена."}
      {view.enabled ? " Автоматическая очистка на сервере включена." : " Автоматическая очистка на сервере отключена."}</p>
    {!view.artifacts.length && <p>Нет сведений о файлах.</p>}
    {view.artifacts.map((entry, i) => (
      <div className="retained-file" key={i}>
        <strong>{kinds[entry.kind]}</strong>
        {entry.run_id && !trial && <small>Запуск · <code>{entry.run_id}</code></small>}
        {entry.deleted_at ? <p>Удалено · <Stamp value={entry.deleted_at} /></p> : <>
          <p>{entry.expires_at ? <>Срок хранения до <Stamp value={entry.expires_at} /></> : "Срок хранения не определён"}</p>
          {entry.reason_code && <small>{holds[entry.reason_code]}</small>}
        </>}
      </div>
    ))}
    {erased && <p>Удалённые файлы недоступны. Защита не восстанавливает их.</p>}
    {view.artifacts.some((entry) => entry.kind === "measurements" && entry.deleted_at) &&
      <p>Повторный анализ удалённых сигналов невозможен.</p>}
    {!trial && <p>{view.can_recalculate
      ? "Сохранённых метрик достаточно для перерасчёта по рубрике."
      : "Перерасчёт по сохранённым метрикам сейчас недоступен."} Очистка не меняет опубликованную оценку.</p>}
  </>;
}

export default function FileRetention({ api, lab, kind, id, phase }: ScreenProps & Source & { phase?: string }) {
  const [data, show] = useState<View>();
  const [message, notify] = useState("");
  const [error, fail] = useState("");
  const [reason, explain] = useState("");
  const [confirmed, consent] = useState(false);
  const [busy, wait] = useState(false);
  const [retry, reload] = useState(0);
  const [submit] = useState(() => protectFiles(api));
  const writing = useRef<AbortController | undefined>(undefined);
  useEffect(() => {
    if (writing.current) return;
    const controller = new AbortController();
    const signal = AbortSignal.any([controller.signal, AbortSignal.timeout(15000)]);
    show(undefined);
    fail("");
    notify("");
    consent(false);
    readRetention(api, lab, { kind, id }, signal)
      .then((value) => { if (!controller.signal.aborted) show(value); })
      .catch((e) => { if (!controller.signal.aborted) fail(retentionError(e, kind)); });
    return () => controller.abort();
  }, [api, lab, kind, id, phase, retry]);
  useEffect(() => () => writing.current?.abort(), []);

  async function update() {
    if (!data || !confirmed || !validReason(reason) || writing.current) return;
    const controller = new AbortController();
    writing.current = controller;
    wait(true);
    fail("");
    notify("");
    try {
      const signal = AbortSignal.any([controller.signal, AbortSignal.timeout(15000)]);
      const saved = await submit(lab, { kind, id }, data, reason, signal);
      if (controller.signal.aborted) return;
      show(saved);
      notify(saved.protected ? "Защита установлена." : "Защита снята.");
      explain("");
    } catch (e) {
      if (!controller.signal.aborted) {
        show(undefined);
        fail(retentionError(e, kind));
      }
    } finally {
      writing.current = undefined;
      if (!controller.signal.aborted) { consent(false); wait(false); }
    }
  }

  return <section className="file-retention" aria-label="Хранение исходных данных">
    <div className="heading">
      <h3>Хранение исходных данных</h3>
      <button disabled={busy} onClick={() => reload(retry + 1)}>Обновить сведения о хранении</button>
    </div>
    {error ? <p role="alert">{error}</p> : !data ? <p role="status">Проверяем сроки…</p> : <>
      {message && <p role="status">{message}</p>}
      <Inventory view={data} trial={kind === "test"} />
      {data.can_protect && <details key={data.revision}>
        <summary>{data.protected ? "Снять защиту" : "Защитить файлы"}</summary>
        <form onSubmit={(event) => { event.preventDefault(); void update(); }}>
          <p>{kind === "test" ? "Действие относится к файлам этого тестового запуска."
            : "Действие относится ко всем текущим и будущим запускам этой сдачи."}
            {data.protected && " После снятия защиты файлы с истёкшим сроком могут быть удалены при ближайшей очистке."}</p>
          <label>Причина изменения защиты
            <textarea rows={2} required value={reason} disabled={busy}
              onChange={(event) => { explain(event.target.value); consent(false); }} />
          </label>
          {reason && !validReason(reason) && <small role="alert">Укажите от 1 до 1024 символов.</small>}
          <label className="consent">
            <input type="checkbox" checked={confirmed} disabled={busy || !validReason(reason)}
              onChange={(event) => consent(event.target.checked)} />
            {data.protected ? "Разрешить очистку по сроку хранения" : "Запретить автоматическую очистку файлов"}
          </label>
          <button type="submit" className="primary" disabled={busy || !confirmed || !validReason(reason)}>
            {busy ? "Сохраняем…" : "Подтвердить изменение защиты"}
          </button>
        </form>
      </details>}
    </>}
  </section>;
}
