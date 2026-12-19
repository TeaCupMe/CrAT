import { useEffect, useRef, useState } from "react";
import type { Schema, StaffClient } from "./client";
import {
  approved, explain, proposed, readConflict, resolveConflict, type Action, type Conflict,
} from "./gradeDecision";
import type { Row } from "./ui";

const choices: Record<Action, string> = {
  rescale_auto: "Применить расчёт CrAT",
  accept_moodle: "Принять оценку Moodle",
  manual: "Назначить вручную",
};

function score(grade?: Schema["Grade"] | null) {
  return grade ? grade.value + " из " + grade.scale.maximum : "Нет оценки";
}

export default function GradeDecision({ api, row, onSaved }: {
  api: StaffClient; row: Row; onSaved: () => void;
}) {
  const [current, show] = useState<Conflict>();
  const [action, choose] = useState<Action>("manual");
  const [manual, enter] = useState("");
  const [reason, explainReason] = useState("");
  const [error, fail] = useState("");
  const [reading, refresh] = useState(0);
  const [busy, saving] = useState(false);
  const [now, tick] = useState(Date.now);
  const request = useRef<AbortController | null>(null);
  useEffect(() => () => request.current?.abort(), []);
  useEffect(() => {
    const controller = new AbortController();
    const signal = AbortSignal.any([controller.signal, AbortSignal.timeout(15000)]);
    const reload = () => {
      if (!request.current) refresh((n) => n + 1);
    };
    window.addEventListener("focus", reload);
    show(undefined);
    fail("");
    readConflict(api, row, signal).then((data) => {
      if (controller.signal.aborted) return;
      show(data);
      tick(Date.now());
    }).catch((error) => {
      if (!controller.signal.aborted) fail(explain(error));
    });
    return () => {
      controller.abort();
      window.removeEventListener("focus", reload);
    };
  }, [api, row, reading]);
  useEffect(() => {
    if (!current?.approval_expires_at) return;
    const timer = setInterval(() => tick(Date.now()), 1000);
    return () => clearInterval(timer);
  }, [current]);

  const proposedGrade = current && proposed(current, action, manual);
  const authorized = !!current && approved(current, action, proposedGrade, now);
  const seconds = current?.approval_expires_at
    ? Math.ceil((Date.parse(current.approval_expires_at) - now) / 1000) : 0;

  async function submit() {
    if (!current || !authorized || !reason.trim() || request.current) return;
    const controller = new AbortController();
    request.current = controller;
    saving(true);
    fail("");
    try {
      const signal = AbortSignal.any([controller.signal, AbortSignal.timeout(20000)]);
      await resolveConflict(api, row, current, action, manual, reason, signal);
      if (!controller.signal.aborted) onSaved();
    } catch (error) {
      if (!controller.signal.aborted) {
        show(undefined);
        fail(explain(error));
      }
    } finally {
      request.current = null;
      saving(false);
    }
  }

  return (
    <form className="resolution" onSubmit={(event) => { event.preventDefault(); void submit(); }}>
      <h3>Решение преподавателя</h3>
      <p>В Moodle откройте «Настроить CrAT» → «Конфликты оценок» и подтвердите способ и балл
        для этой попытки. Разрешение действует 60 секунд.</p>
      <small>Попытка · {row.id}</small>
      {error && <p role="alert">{error}</p>}
      {!current && !error && <p role="status">Проверяем конфликт…</p>}
      {current && (
        <>
          <h3>{current.reason === "scale_changed" ? "Изменилась шкала" : "Оценка изменена вручную"}</h3>
          <p>Оспорено · {score(current.disputed_grade)} · редакция {current.disputed_grade.revision}<br />
            Сейчас в CrAT · {score(current.current_grade)} · редакция {current.current_grade.revision}<br />
            В Moodle · {score(current.observed)}<br />
            Действующая шкала · до {current.current_scale.maximum}</p>
          <label>Способ решения
            <select value={action} disabled={busy} onChange={(event) => choose(event.target.value as Action)}>
              <option value="rescale_auto" disabled={!proposed(current, "rescale_auto", "")}>
                {choices.rescale_auto} · {score(current.automatic_proposal)}
              </option>
              <option value="accept_moodle" disabled={!proposed(current, "accept_moodle", "")}>
                {choices.accept_moodle} · {score(current.observed)}
              </option>
              <option value="manual">{choices.manual}</option>
            </select>
          </label>
          {current.observed && !proposed(current, "accept_moodle", "") &&
            <p>Оценку Moodle нельзя принять в текущей шкале. Выберите другой способ.</p>}
          {action === "manual" && (
            <label>Итог из {current.current_scale.maximum}
              <input inputMode="decimal" required value={manual} disabled={busy}
                onChange={(event) => enter(event.target.value)} />
            </label>
          )}
          {manual && action === "manual" && !proposedGrade &&
            <p role="alert">Введите балл в пределах шкалы, до пяти знаков после запятой.</p>}
          <label>Основание решения
            <input required value={reason} disabled={busy} maxLength={1000}
              onChange={(event) => explainReason(event.target.value)} />
          </label>
          {current.approved_action && seconds > 0
            ? <p>Разрешено в Moodle · {choices[current.approved_action]} · {score(current.approved_grade)}
              {" · осталось " + seconds + " с"}</p>
            : <p>Действующего подтверждения Moodle нет.</p>}
          {current.approved_action && seconds > 0 && !authorized &&
            <p role="status">Выберите подтверждённый способ и укажите согласованный балл.</p>}
          <p>{action === "rescale_auto"
            ? "Студент сохранит доступ к ранее открытой части отчёта."
            : "Студент увидит итоговый балл и комментарий без критериев."}</p>
          <button className="primary" type="submit" disabled={!authorized || busy || !reason.trim()}>
            {busy ? "Записываем…" : "Подтвердить новую оценку" + (proposedGrade ? " · " + score(proposedGrade) : "")}
          </button>
        </>
      )}
      <button type="button" disabled={busy} onClick={() => refresh(reading + 1)}>Проверить разрешение</button>
    </form>
  );
}
