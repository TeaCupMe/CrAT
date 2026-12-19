import { useEffect, useRef, useState } from "react";
import type { Schema } from "./client";
import { budgetFailure, mayGrant, readBudget, requestExtra, validReason } from "./runControl";
import type { Row, ScreenProps } from "./ui";

type Budget = Schema["RunBudget"];
function explanation(budget: Budget) {
  if (budget.extra_consumed) return "Дополнительное испытание использовано.";
  if (budget.extra_granted) return (budget.extra_assignment_losses ?? 0) >= budget.assignment_limit
    ? "Лимит подготовки дополнительного испытания исчерпан."
    : "Дополнительное испытание уже разрешено.";
  if (budget.reason_code === "not_virtual") return "Для этой сдачи дополнительное испытание не предусмотрено.";
  return "Дополнительное испытание сейчас недоступно.";
}

export default function RunBudget({ api, lab, row }: ScreenProps & { row: Row }) {
  const [data, show] = useState<Budget>();
  const [error, fail] = useState("");
  const [reason, explain] = useState("");
  const [confirmed, confirm] = useState(false);
  const [busy, wait] = useState(false);
  const [saved, notify] = useState(false);
  const [revision, refresh] = useState(0);
  const [submit] = useState(() => requestExtra(api));
  const writing = useRef<AbortController | undefined>(undefined);
  useEffect(() => {
    if (writing.current) return;
    const controller = new AbortController();
    show(undefined);
    fail("");
    confirm(false);
    const signal = AbortSignal.any([controller.signal, AbortSignal.timeout(15000)]);
    readBudget(api, lab, row.id, signal)
      .then((value) => { if (!controller.signal.aborted) show(value); })
      .catch((e) => { if (!controller.signal.aborted) fail(budgetFailure(e)); });
    return () => controller.abort();
  }, [api, lab, row.id, revision]);
  useEffect(() => () => writing.current?.abort(), []);

  async function grant() {
    if (!data || !confirmed || writing.current || !validReason(reason)) return;
    wait(true);
    fail("");
    const controller = new AbortController();
    writing.current = controller;
    try {
      const signal = AbortSignal.any([controller.signal, AbortSignal.timeout(30000)]);
      const updated = await submit(lab, row, data, reason, signal);
      if (controller.signal.aborted) return;
      show(updated);
      explain("");
      notify(true);
    } catch (error) {
      if (!controller.signal.aborted) {
        show(undefined);
        fail(budgetFailure(error));
      }
    } finally {
      writing.current = undefined;
      if (!controller.signal.aborted) {
        wait(false);
        confirm(false);
      }
    }
  }

  return <section className="run-budget">
    <div className="heading">
      <h3>Лимит испытаний</h3>
      <button disabled={busy} onClick={() => { notify(false); refresh(revision + 1); }}>Перечитать лимит</button>
    </div>
    {error ? <p role="alert">{error}</p> : !data ? <p role="status">Проверяем лимит…</p> :
      <>
        <p>Прошивок всего · {data.flash_count} · Автоматический лимит · {data.automatic_limit}</p>
        <small>Сбои до прошивки · {data.assignment_losses} · Лимит подготовки · {data.assignment_limit}</small>
        {data.extra_granted && data.extra_assignment_losses !== null && !data.extra_consumed &&
          <small>Неудачных подготовок дополнительного испытания · {data.extra_assignment_losses} из {data.assignment_limit}</small>}
        {saved && <p role="status">Разрешение выдано. Обновите журнал, чтобы узнать состояние проверки.</p>}
        {mayGrant(lab, row, data) ? <form onSubmit={(event) => { event.preventDefault(); void grant(); }}>
          <p>Можно разрешить одно дополнительное испытание этой сдачи. Сервер вернёт её в очередь.</p>
          <label>Причина дополнительного испытания
            <textarea required maxLength={1024} rows={2} value={reason} disabled={busy}
              onChange={(event) => { explain(event.target.value); confirm(false); }} />
          </label>
          <label className="consent">
            <input type="checkbox" checked={confirmed} disabled={!validReason(reason) || busy}
              onChange={(event) => confirm(event.target.checked)} />
            Разрешить повторную проверку этой сдачи
          </label>
          <button type="submit" className="primary" disabled={busy || !confirmed || !validReason(reason)}>
            {busy ? "Подтверждаем…" : "Назначить дополнительное испытание"}
          </button>
        </form> : <p>{explanation(data)}</p>}
      </>}
  </section>;
}
