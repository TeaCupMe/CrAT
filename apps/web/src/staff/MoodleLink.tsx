import { useEffect, useState } from "react";
import type { Schema, StaffClient } from "./client";

export function MoodleLink({ api, lab }: { api: StaffClient; lab: string }) {
  const [site, setSite] = useState<Schema["MoodleIntegration"]>();
  const [ticket, setTicket] = useState<Schema["LinkCode"]>();
  const [warning, setWarning] = useState("");
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    const controller = new AbortController();
    const signal = AbortSignal.any([controller.signal, AbortSignal.timeout(15000)]);
    api("listIntegrations", { path: { lab }, signal })
      .then(({ items }) => {
        if (!controller.signal.aborted) setSite(items[0]);
      })
      .catch(() => {
        if (!controller.signal.aborted) setWarning("Не удалось проверить подключение Moodle.");
      });
    return () => controller.abort();
  }, [api, lab]);

  useEffect(() => {
    if (!ticket) return;
    const timer = setTimeout(() => setTicket(undefined), Date.parse(ticket.expires_at) - Date.now());
    return () => clearTimeout(timer);
  }, [ticket]);

  async function issue() {
    if (!site || busy) return;
    setBusy(true);
    setWarning("");
    setTicket(undefined);
    try {
      const code = await api("issueTeacherCode", {
        path: { id: site.id },
        key: crypto.randomUUID(),
        signal: AbortSignal.timeout(15000),
      });
      setTicket(code);
    } catch {
      setWarning("Код не получен. Проверьте сеанс и запросите новый код.");
    } finally {
      setBusy(false);
    }
  }

  if (!site && !warning) return null;
  return (
    <div className="moodle-link">
      {warning && <p role="alert">{warning}</p>}
      {site?.linked ? (
        <p>Учётная запись Moodle связана</p>
      ) : ticket ? (
        <div role="status">
          <p>Вставьте код в настройках CrAT в задании Moodle. Не передавайте его другим людям.</p>
          <code dir="ltr">{ticket.code}</code>
          <p>Действует до {new Date(ticket.expires_at).toLocaleTimeString("ru")}</p>
          <button onClick={() => setTicket(undefined)}>Скрыть код</button>
        </div>
      ) : site && (
        <button disabled={busy} onClick={issue}>
          {busy ? "Получаем код…" : "Получить код для Moodle"}
        </button>
      )}
    </div>
  );
}
