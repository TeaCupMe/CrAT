import { useEffect, useState } from "react";
import { StaffError } from "./client";
import { readAttempt, resolveGrade, type RecordView } from "./journalData";
import type { Schema, StaffClient } from "./client";
import { Badge, Icon, status, type Row, type ScreenProps } from "./ui";

const receipt = {
  pending: "Ожидается запись в Moodle",
  confirmed: "Оценка записана в Moodle",
  blocked: "Конфликт с оценкой Moodle",
};
const reasons: Record<string, string> = {
  not_applicable: "Не применяется", gate_failed: "Не выполнено условие допуска",
  requires_failed: "Не выполнено обязательное условие", zero_maximum: "Без баллов",
  checks_failed: "Выполнена часть проверок", skipped: "Пропущено", timeout: "Истекло время",
};
const score = (g: Schema["GradeRevision"]) => g.value + " / " + g.scale.maximum;

function Resolution({ api, row, onSaved }: { api: StaffClient; row: Row; onSaved: () => void }) {
  const [busy, pending] = useState(false);
  const [message, warn] = useState("");
  if (!row.grade) return null;
  return (
    <form className="resolution" onSubmit={async (event) => {
      event.preventDefault();
      if (busy) return;
      const data = new FormData(event.currentTarget);
      pending(true);
      warn("");
      try {
        await resolveGrade(api, row, String(data.get("value")), String(data.get("reason")));
        onSaved();
      } catch (error) {
        if (error instanceof StaffError && error.status === 403)
          warn("Проверьте балл и подтвердите доступ заново в Moodle.");
        else if (error instanceof StaffError && error.status === 409)
          warn("Оценка изменилась. Обновите журнал перед повторной записью.");
        else warn("Запись не подтверждена. Сначала проверьте историю оценок.");
      } finally {
        pending(false);
      }
    }}>
      <h3>Решение преподавателя</h3>
      <p>
        Откройте «Настроить CrAT» в задании Moodle. Для конфликта этой попытки разрешите запись
        итогового балла и в течение 60 секунд подтвердите здесь то же значение.
        Если изменилась шкала, нужен отдельный пересчёт.
      </p>
      <label>Итог из {row.grade.scale.maximum}
        <input name="value" type="number" min="0" max={row.grade.scale.maximum} step="0.00001" required />
      </label>
      <label>Основание решения
        <input name="reason" pattern=".*\S.*" maxLength={500} required />
      </label>
      <button type="submit" className="primary" disabled={busy}>
        {busy ? "Записываем…" : "Подтвердить новую оценку"}
      </button>
      {message && <p role="alert">{message}</p>}
    </form>
  );
}

function Detail({ api, row, onSaved }: { api: StaffClient; row: Row; onSaved: () => void }) {
  const [record, set] = useState<RecordView>();
  const [failed, fail] = useState(false);
  useEffect(() => {
    const controller = new AbortController();
    const signal = AbortSignal.any([controller.signal, AbortSignal.timeout(15000)]);
    readAttempt(api, row, signal).then((data) => {
      if (!controller.signal.aborted) set(data);
    }).catch(() => {
      if (!controller.signal.aborted) fail(true);
    });
    return () => controller.abort();
  }, [api, row]);
  if (failed) return <p role="alert">Данные изменились или доступ истёк. Обновите журнал.</p>;
  if (!record) return <p role="status">Загружаем сведения о сдаче…</p>;
  const { detail, report } = record;
  const { submission } = detail.attempt;
  return (
    <div className="journal-detail">
      <h3>Курс {submission.course_id} · Задание {submission.assignment_id} · Сдача {submission.external_attempt_id}</h3>
      <small>Проверка v{detail.check.version} · {detail.check.id}</small>
      <small>SHA-256 · {submission.firmware.sha256}</small>
      {detail.runs.map((run) => <p key={run.id}>Запуск №{run.number} · {run.status} · {new Date(run.assigned_at).toLocaleString("ru")}</p>)}
      {detail.grades.length > 0 && (
        <>
          <h3>История оценок</h3>
          {detail.grades.map((grade) => <div key={grade.revision}>Редакция {grade.revision} · {score(grade)}</div>)}
        </>
      )}
      {report && (
        <>
          <h3>{receipt[report.delivery]}</h3>
          {report.delivery === "blocked" && <Resolution api={api} row={row} onSaved={onSaved} />}
          <p>{report.feedback}</p>
          <h3>Критерии проверки</h3>
          {report.criteria.map((criterion) => (
            <div className="between criterion" key={criterion.id}>
              <div>
                {criterion.name}
                <small>{reasons[criterion.explanation] ?? criterion.explanation} · {criterion.visible ? "В отчёте студента" : "Для преподавателя"}</small>
              </div>
              <strong>{criterion.earned} / {criterion.maximum}</strong>
            </div>
          ))}
        </>
      )}
    </div>
  );
}

type Filter = { search?: string; status?: Row["status"]; assignment_id?: string; cursor?: string };

export function Journal({ api, lab, initialAssignment }: ScreenProps & { initialAssignment?: string }) {
  const [filter, change] = useState<Filter>({ assignment_id: initialAssignment });
  const [page, setPage] = useState<Schema["AttemptPage"]>();
  const [selected, select] = useState("");
  const [failed, fail] = useState(false);
  function load(next: Filter) {
    change(next);
    setPage(undefined);
    fail(false);
    select("");
  }
  useEffect(() => {
    const controller = new AbortController();
    const signal = AbortSignal.any([controller.signal, AbortSignal.timeout(15000)]);
    api("listAttempts", { path: { lab: lab.id }, query: { limit: 15, ...filter }, signal })
      .then((data) => { if (!controller.signal.aborted) setPage(data); })
      .catch(() => { if (!controller.signal.aborted) fail(true); });
    return () => controller.abort();
  }, [api, lab.id, filter]);
  useEffect(() => {
    const timer = setTimeout(() => load({ ...filter }), 5 * 60 * 1000);
    return () => clearTimeout(timer);
  }, [filter]);

  return (
    <section className="journal card box" aria-label="Журнал сдач">
      <div className="heading">
        <h2>Сдачи · {lab.name}</h2>
        <button onClick={() => load({ ...filter })}><Icon name="sync" />Обновить журнал</button>
      </div>
      <form className="actions" onSubmit={(e) => {
        e.preventDefault();
        const fields = new FormData(e.currentTarget);
        const status = fields.get("status") as Row["status"] | "";
        load({ status: status || undefined, search: String(fields.get("search")).trim() || undefined, assignment_id: filter.assignment_id });
      }}>
        <input type="search" name="search" maxLength={512} placeholder="ID студента, курса или сдачи" aria-label="Поиск по идентификатору" />
        <select name="status" aria-label="Состояние проверки">
          <option value="">Все состояния</option>
          {Object.entries(status).map(([code, text]) => <option key={code} value={code}>{text}</option>)}
        </select>
        <button type="submit" className="primary"><Icon name="search" />Найти</button>
      </form>
      {filter.assignment_id && <button onClick={() => load({ ...filter, assignment_id: undefined, cursor: undefined })}><Icon name="cross" />Все привязки</button>}
      {failed ? <p role="alert">Журнал недоступен. Обновите сеанс и проверьте права в Moodle.</p>
        : !page ? <p role="status">Запрашиваем сдачи…</p>
        : !page.items.length && <p>Доступных сдач по этому запросу нет. Откройте «Настроить CrAT» в задании Moodle для подтверждения прав на пять минут и обновите журнал.</p>}
      {page?.items.map((row) => (
        <article key={row.id}>
          <button className="journal-row" aria-expanded={row.id === selected} onClick={() => select(row.id === selected ? "" : row.id)}>
            <span>
              <strong>{row.student} · Попытка №{row.attempt_number + 1}</strong>
              <small>{new Date(row.submitted_at).toLocaleString("ru")}{row.bench_name && " · " + row.bench_name}</small>
              {row.problem && <small>{row.problem}</small>}
            </span>
            <Badge state={row.status} />
            <strong>{row.grade ? score(row.grade) : "—"}</strong>
            <Icon name={selected === row.id ? "up" : "down"} />
          </button>
          {selected === row.id && (
            <>
              <Detail api={api} row={row} onSaved={() => load({ ...filter })} />
              {!filter.assignment_id && <button onClick={() => load({ ...filter, assignment_id: row.assignment_id, cursor: undefined })}>Сдачи по этой привязке</button>}
            </>
          )}
        </article>
      ))}
      <div className="actions">
        {filter.cursor && <button onClick={() => load({ ...filter, cursor: undefined })}>В начало</button>}
        {page?.next_cursor && <button onClick={() => load({ ...filter, cursor: page.next_cursor ?? undefined })}>Дальше<Icon name="right" /></button>}
      </div>
    </section>
  );
}
