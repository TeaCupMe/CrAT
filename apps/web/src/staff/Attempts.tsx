import { useState } from "react";
import {
  Badge,
  Icon,
  initials,
  key,
  Notice,
  Score,
  status,
  title,
  useData,
  v,
  type Row,
  type ScreenProps,
} from "./ui";
import type { Schema, StaffClient } from "./client";

function Detail({ row, api, refresh }: { row: Row; api: StaffClient; refresh: () => void }) {
  const { value, error } = useData(
    () => (row.grade ? api("getStaffReport", { path: { id: row.id } }) : Promise.resolve(null)),
    [row.id, row.grade?.revision],
  );
  const [reason, setReason] = useState("");
  const [issue, setIssue] = useState("");
  const retry = async () => {
    try {
      await api("requestExtraRun", {
        path: { id: row.id },
        key: key(),
        body: { schema_version: v, reason },
      });
      refresh();
    } catch (e) {
      setIssue((e as Error).message);
    }
  };
  return (
    <aside className="card detail">
      <div className="between">
        <h2>Попытка №{row.attempt_number + 1}</h2>
        <Badge state={row.status} />
      </div>
      <div className="identity">
        <span className="avatar">{initials(row.student)}</span>
        <div>
          <b>{row.student}</b>
          <small>
            {row.group} · {row.submitted_at.slice(11, 16)} МСК
          </small>
        </div>
      </div>
      {value ? (
        <>
          <div className="summary">
            <Score grade={value.grade} />
            <div>
              <b>Итоговый балл</b>
              <small>Ревизия {value.grade.revision}</small>
              <span className="sync">
                <Icon name={value.delivery === "confirmed" ? "check" : "sync"} size={15} />{" "}
                {value.delivery === "confirmed" ? "Передано в Moodle" : "Ожидает передачи"}
              </span>
            </div>
          </div>
          {!!value.criteria.length && (
            <>
              <h3>Критерии оценки</h3>
              <div className="criteria">
                {value.criteria.map((c) => (
                  <details key={c.id}>
                    <summary>
                      <Icon size={14} name="right" />
                      <span>
                        {c.name}
                        {!c.visible && <small>Скрыто от студента</small>}
                      </span>
                      <strong className={c.earned === c.maximum ? "" : "miss"}>
                        {c.earned} / {c.maximum}
                      </strong>
                    </summary>
                    <p>{c.explanation}</p>
                  </details>
                ))}
              </div>
            </>
          )}
          <div className="feedback">
            <b>Комментарий студенту</b>
            <p>{value.feedback}</p>
          </div>
        </>
      ) : row.grade ? (
        <Notice error={error} />
      ) : (
        <div className="pending">
          <Icon name={row.problem ? "warn" : row.current_test ? "pulse" : "clock"} size={36} />
          <h3>
            {row.problem
              ? "Техническая ошибка"
              : row.current_test
                ? "Идёт испытание"
                : "Ожидание стенда"}
          </h3>
          <p>
            {row.problem ||
              row.current_test ||
              "Проверка начнётся, когда освободится совместимый стенд."}
          </p>
          {row.problem && (
            <>
              <label>
                Причина повторного запуска
                <input
                  value={reason}
                  onChange={(e) => setReason(e.target.value)}
                  placeholder="Например, связь восстановлена"
                />
              </label>
              <button className="primary" disabled={!reason.trim()} onClick={retry}>
                Назначить повтор
              </button>
              {issue && <p role="alert">{issue}</p>}
            </>
          )}
        </div>
      )}
      <div className="footnote">
        <Icon name="chip" size={16} />
        {row.bench_name ?? "Стенд ещё не назначен"} · Версия 3
      </div>
    </aside>
  );
}

type Preview = Schema["RecalculationPreview"];
function Results({
  rows,
  api,
  done,
  preview,
}: {
  rows: Row[];
  api: StaffClient;
  done: () => void;
  preview: Preview;
}) {
  const [selected, select] = useState<string[]>([]);
  const [message, set] = useState("");
  const [busy, sending] = useState(false);
  async function confirm() {
    sending(true);
    try {
      await api("confirmRecalculation", {
        key: key(),
        path: { id: preview.operation_id },
        body: { schema_version: v, evaluation_ids: selected },
      });
      done();
    } catch (e) {
      set((e as Error).message);
    } finally {
      sending(false);
    }
  }
  return (
    <section className="card box">
      <h2>Предпросмотр перерасчёта</h2>
      <p>
        Рубрика v4 · Выберите изменения для публикации. Оценки сохранятся только после
        подтверждения.
      </p>
      {preview.rows.map((r) => {
        const eid = r.evaluation_id;
        const before = Number(r.previous?.value),
          after = Number(r.proposed?.value);
        return (
          <label className="choice" key={r.attempt_id}>
            <input
              type="checkbox"
              disabled={!eid || busy}
              checked={!!eid && selected.includes(eid)}
              onChange={(e) =>
                eid &&
                select(e.target.checked ? [...selected, eid] : selected.filter((id) => id !== eid))
              }
            />
            <b>{rows.find((row) => row.id === r.attempt_id)?.student}</b>
            {r.excluded ? (
              <span>
                {r.excluded === "manual_override" ? "Ручная оценка" : "Недостаточно данных"}
              </span>
            ) : (
              <strong className={before > after ? "miss" : "sync"}>
                {before} → {after} ·{" "}
                {before > after ? "Снижение" : before === after ? "Без изменений" : "Повышение"}
              </strong>
            )}
          </label>
        );
      })}
      <div className="actions">
        <button className="primary" disabled={!selected.length || busy} onClick={confirm}>
          Подтвердить выбранные ({selected.length})
        </button>
      </div>
      {message && <p role="alert">{message}</p>}
    </section>
  );
}

const filters = ["ALL", "QUEUED", "RUNNING", "COMPLETED", "TECHNICAL_ERROR"] as const;
export function Attempts({ lab, api }: { lab: ScreenProps["lab"]; api: StaffClient }) {
  const [filter, choose] = useState<(typeof filters)[number]>("ALL");
  const [search, find] = useState("");
  const [selected, pick] = useState("");
  const [preview, show] = useState<Preview>();
  const [tick, update] = useState(0);
  const [message, set] = useState("");
  const { value, error } = useData(
    () => api("listAttempts", { path: { lab: lab.id }, query: { limit: 50 } }),
    [lab.id, tick],
  );
  const rows = value?.items ?? [];
  const hits = rows.filter((row) =>
    row.student.toLocaleLowerCase().includes(search.trim().toLocaleLowerCase()),
  );
  const visible = hits.filter((row) => filter === "ALL" || row.status === filter);
  const active = visible.find((row) => row.id === selected) ?? visible[0];
  function refresh() {
    update((t) => t + 1);
    choose("ALL");
    find("");
  }
  async function recalculate() {
    set("");
    try {
      const op = await api("previewRecalculation", {
        key: key(),
        body: {
          schema_version: v,
          attempt_ids: rows.filter((a) => a.grade || a.problem).map((a) => a.id),
          rubric_version_id: "b0000000-0000-4000-8000-000000000014",
        },
      });
      show(await api("getRecalculation", { path: { id: op.id } }));
    } catch (e) {
      set((e as Error).message);
    }
  }
  return (
    <>
      <div className="heading">
        <div>
          <h1>{preview ? "Перерасчёт" : "Попытки"}</h1>
          <p>Лабораторная №1 · {title}</p>
        </div>
        {preview ? (
          <button onClick={() => show(undefined)}>Вернуться к попыткам</button>
        ) : (
          <button onClick={recalculate} disabled={!value || !lab.permissions.includes("grade")}>
            <Icon name="sync" size={16} />
            Перерасчёт
          </button>
        )}
      </div>
      {message && (
        <p role="status" className="note">
          {message}
        </p>
      )}
      {preview ? (
        <Results
          preview={preview}
          rows={rows}
          api={api}
          done={() => {
            show(undefined);
            refresh();
            set("Оценки обновлены в макете. Передача в Moodle ожидается.");
          }}
        />
      ) : !value ? (
        <Notice error={error} />
      ) : (
        <>
          <div className="filters" role="group" aria-label="Состояние попытки">
            {filters.map((f) => (
              <button
                key={f}
                aria-pressed={f === filter}
                onClick={() => {
                  choose(f);
                  pick("");
                }}
              >
                {f !== "ALL" && <span className={"dot " + f} />}
                {f === "ALL" ? "Все" : f === "COMPLETED" ? "Проверены" : status[f]}
                <em>{f === "ALL" ? hits.length : hits.filter((r) => r.status === f).length}</em>
              </button>
            ))}
          </div>
          <div className="split">
            <section className="card table">
              <div className="between tableTop">
                <h2>
                  Сдачи <span className="subtle">· {visible.length}</span>
                </h2>
                <label className="search">
                  <Icon name="search" size={17} />
                  <input
                    aria-label="Поиск студента"
                    placeholder="Поиск студента"
                    value={search}
                    onChange={(e) => find(e.target.value)}
                  />
                </label>
              </div>
              <div className="row columns">
                <span>Студент</span>
                <span>Попытка</span>
                <span>Статус</span>
                <span>Балл</span>
              </div>
              {visible.map((r) => (
                <button
                  className="row"
                  key={r.id}
                  aria-pressed={r.id === active?.id}
                  onClick={() => pick(r.id)}
                >
                  <span className="identity">
                    <span className={"avatar tint" + (rows.indexOf(r) % 5)}>
                      {initials(r.student)}
                    </span>
                    <span>
                      <b>{r.student}</b>
                      <small>
                        {r.group} · {r.submitted_at.slice(11, 16)}
                      </small>
                    </span>
                  </span>
                  <span className="number">№{r.attempt_number + 1}</span>
                  <Badge state={r.status} />
                  <strong>{r.grade ? Number(r.grade.value) : "—"}</strong>
                  <Icon name="right" size={15} />
                </button>
              ))}
              {!active && (
                <div className="box">
                  <h3>Нет подходящих попыток</h3>
                  <button onClick={refresh}>Сбросить фильтры</button>
                </div>
              )}
              <div className="tableBottom">18 декабря 2026 · Время московское</div>
            </section>
            {active && (
              <Detail
                row={active}
                key={active.id}
                api={api}
                refresh={() => {
                  pick(active.id);
                  refresh();
                }}
              />
            )}
          </div>
        </>
      )}
    </>
  );
}
