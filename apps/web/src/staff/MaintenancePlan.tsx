import { useEffect, useState } from "react";
import { benchFailure, type Bench } from "./benchControl";
import { canDrain, validReason, type ActiveRun } from "./benchDrain";
import { readBenchProfile } from "./profileConnections";
import type { ScreenProps } from "./ui";

export type DrainRequest = (bench: Bench, run: ActiveRun, reason: string) => void;
type Props = ScreenProps & { bench: Bench; run: ActiveRun; schedule?: DrainRequest };

export default function MaintenancePlan({ api, lab, bench, run, schedule }: Props) {
  const [open, show] = useState(false);
  const [reason, explain] = useState("");
  const [pending, setPending] = useState<string | null>();
  const [error, fail] = useState("");
  const allowed = canDrain(lab, bench, run);
  useEffect(() => {
    if (!allowed || !open) return;
    const controller = new AbortController();
    const signal = AbortSignal.any([controller.signal, AbortSignal.timeout(15000)]);
    fail("");
    setPending(undefined);
    readBenchProfile(api, lab, bench, signal)
      .then((profile) => { if (!controller.signal.aborted) setPending(profile.drain_run_id); })
      .catch((e) => { if (!controller.signal.aborted) fail(benchFailure(e)); });
    return () => controller.abort();
  }, [api, lab, bench, allowed, open]);

  if (!allowed) return null;
  if (!open) return <button disabled={!schedule} onClick={() => show(true)}>Обслуживание после запуска</button>;
  return <form onSubmit={(e) => {
    e.preventDefault();
    if (pending === null && validReason(reason)) schedule?.(bench, run, reason);
  }}>
    <h3>{bench.name} · r{bench.revision}</h3>
    {error ? <p role="alert">{error}</p> : pending === undefined ? <p role="status">Проверяем состояние стенда…</p>
      : pending !== null ? <p>{pending === run.id ? "Обслуживание уже запланировано." :
        "Активный запуск изменился. Обновите список стендов."}</p>
        : <>
          <p>Текущий запуск продолжится. После его окончания стенд перейдёт на обслуживание.
            Новых назначений не будет до возобновления работы.</p>
          <label>Причина обслуживания
            <input required value={reason} disabled={!schedule} onChange={(e) => explain(e.target.value)} />
          </label>
          {reason && !validReason(reason) && <small role="alert">Укажите причину длиной от 1 до 1024 символов.</small>}
        </>}
    <div className="actions">
      {pending === null && <button className="primary" disabled={!schedule || !validReason(reason)}>
        Запланировать обслуживание
      </button>}
      <button type="button" disabled={!schedule} onClick={() => { show(false); explain(""); setPending(undefined); }}>Закрыть</button>
    </div>
  </form>;
}
