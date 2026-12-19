import { useEffect, useRef, useState } from "react";
import { type Schema, type StaffClient } from "./client";
import { denied } from "./reportPolicies";
import { Icon, status } from "./ui";
import {
  choices, difference, failure, gradeText, limit, outdated, readInputs,
  recalculationClient, remember, restore,
  type Context, type Inputs, type Job, type Preview, type Row,
} from "./recalculation";

type Props = {
  api: StaffClient; scope: Context; close: () => void; onDenied: () => void;
  onLocked: (value: boolean) => void; openJournal: () => void;
};

function toggle(ids: string[], id: string, selected: boolean) {
  return selected ? [...ids, id] : ids.filter((item) => item !== id);
}

function attempt(row: Row) {
  return row.student + " · №" + (row.attempt_number + 1) + " · " + new Date(row.submitted_at).toLocaleString("ru");
}

function Picker({ inputs, busy, submit }: {
  inputs: Inputs; busy: boolean; submit: (ids: string[], rubric: string) => void;
}) {
  const [rubric, choose] = useState("");
  const [ids, select] = useState<string[]>([]);
  const [query, search] = useState("");
  const visible = inputs.attempts.filter((row) =>
    attempt(row).toLowerCase().includes(query.toLowerCase().trim()));
  const union = [...new Set([...ids, ...visible.map((a) => a.id)])];

  if (!inputs.attempts.length) return <p>Для этой привязки пока нет сдач.</p>;
  if (!inputs.rubrics.length) return <p>Опубликуйте рубрику для лаборатории или общего доступа в разделе «Сценарии и материалы».</p>;

  return (
    <fieldset disabled={busy}>
      <legend>Выберите от 1 до {limit} сдач</legend>
      <p>Предпросмотр использует сохранённые результаты. Оценки останутся прежними до подтверждения.</p>
      <label>Опубликованная рубрика
        <select value={rubric} onChange={(event) => choose(event.target.value)}>
          <option value="">Выберите версию</option>
          {inputs.rubrics.map((r) => (
            <option key={r.item_id} value={r.published.id}>{r.name} · v{r.published.version}</option>
          ))}
        </select>
      </label>
      <label>Поиск по студенту, номеру или дате
        <input type="search" value={query} onChange={(event) => search(event.target.value)} />
      </label>
      <div className="actions">
        <button disabled={union.length > limit || union.length === ids.length}
          onClick={() => select(union)}>Выбрать найденные ({visible.length})</button>
        <button disabled={!ids.length} onClick={() => select([])}>Снять все отметки</button>
      </div>
      {union.length > limit && <p>Уточните поиск или выберите сдачи по отдельности.</p>}
      <div className="grade-rows">
        {visible.map((row) => (
          <label key={row.id}>
            <input type="checkbox" checked={ids.includes(row.id)}
              disabled={ids.length >= limit && !ids.includes(row.id)}
              onChange={(e) => select(toggle(ids, row.id, e.target.checked))} />
            <span>{attempt(row)}<small>{status[row.status]} · {gradeText(row.grade)}</small></span>
          </label>
        ))}
      </div>
      <button className="primary" disabled={!rubric || !ids.length} onClick={() => submit(ids, rubric)}>
        Предпросмотр ({ids.length})
      </button>
    </fieldset>
  );
}

function Diff({ preview, inputs, busy, submit }: {
  preview: Preview; inputs: Inputs; busy: boolean; submit: (ids: string[]) => void;
}) {
  const [selected, select] = useState<string[]>([]);
  const eligible = choices(preview);
  const increases = preview.rows.filter((row) => difference(row) === "Повышение").map((r) => r.evaluation_id!);
  const decreases = preview.rows.filter((row) =>
    row.evaluation_id && selected.includes(row.evaluation_id) && difference(row) === "Снижение").length;
  return (
    <fieldset disabled={busy}>
      <legend>Сравнение оценок</legend>
      <p>Допущено {eligible.length} из {preview.rows.length}. Исключённые попытки сохранят прежние оценки.</p>
      <div className="actions">
        <button disabled={!increases.length} onClick={() => select(increases)}>Только повышения</button>
        <button disabled={!eligible.length} onClick={() => select(eligible)}>Выбрать все доступные</button>
        <button disabled={!selected.length} onClick={() => select([])}>Снять все отметки</button>
      </div>
      <div className="grade-rows">
        {preview.rows.map((row) => {
          const id = row.evaluation_id;
          const change = difference(row);
          const source = inputs.attempts.find((item) => item.id === row.attempt_id)!;
          return (
            <label key={row.attempt_id}>
              <input type="checkbox" disabled={!id || !!row.excluded} checked={!!id && selected.includes(id)}
                onChange={(event) => id && select(toggle(selected, id, event.target.checked))} />
              <span>{attempt(source)}
                <small>{gradeText(row.previous)}{row.proposed && " → " + gradeText(row.proposed)}</small>
                <b className={change === "Снижение" ? "miss" : ""}>{change}</b>
              </span>
            </label>
          );
        })}
      </div>
      {decreases > 0 && <p role="alert">Выбраны работы со снижением оценки · {decreases}</p>}
      {!!eligible.length && <p>После подтверждения CrAT обновит выбранные оценки и поставит их в очередь передачи в Moodle.</p>}
      <button className="primary" disabled={!selected.length} onClick={() => submit(selected)}>
        Подтвердить выбранные ({selected.length})
      </button>
    </fieldset>
  );
}

const phases = {
  PENDING: "В очереди", RUNNING: "Выполняется", SUCCEEDED: "Выполнено", FAILED: "Ошибка",
};

export default function GradePreview({ api, scope, close, onDenied, onLocked, openJournal }: Props) {
  const [client] = useState(() => recalculationClient(api, scope));
  const [inputs, setInputs] = useState<Inputs>();
  const [job, setJob] = useState(() => restore(scope));
  const [operation, show] = useState<Schema["Operation"]>();
  const [preview, display] = useState<Preview>();
  const [busy, sending] = useState(false);
  const [persisted, saved] = useState(true);
  const [retry, reload] = useState(0);
  const [readError, blocked] = useState("");
  const [error, fail] = useState("");
  const request = useRef<AbortController | null>(null);

  useEffect(() => () => request.current?.abort(), []);
  useEffect(() => {
    onLocked(busy);
    return () => onLocked(false);
  }, [busy, onLocked]);

  useEffect(() => {
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout>;
    const signal = () => AbortSignal.any([controller.signal, AbortSignal.timeout(20000)]);
    async function poll() {
      try {
        if (!job) {
          const result = await readInputs(api, scope, signal());
          if (!controller.signal.aborted) setInputs(result);
          return;
        }
        const state = await client.status(job, signal());
        if (controller.signal.aborted) return;
        show(state);
        if (state.status === "PENDING" || state.status === "RUNNING") {
          timer = setTimeout(poll, 2000);
        } else if (job.stage === "preview" && state.status === "SUCCEEDED") {
          const result = await readInputs(api, scope, signal());
          const data = await client.preview(job, result, state.total, signal());
          if (!controller.signal.aborted) {
            setInputs(result);
            display(data);
          }
        }
      } catch (error) {
        if (controller.signal.aborted) return;
        if (denied(error)) onDenied();
        else blocked(failure(error));
      }
    }
    void poll();
    return () => {
      clearTimeout(timer);
      controller.abort();
    };
  }, [api, client, retry, job]);

  function transition(next?: Job) {
    saved(remember(scope, next));
    setInputs(undefined);
    show(undefined);
    display(undefined);
    fail("");
    blocked("");
    setJob(next);
  }

  async function submit(action: (signal: AbortSignal) => Promise<Job>) {
    if (request.current) return;
    const controller = new AbortController();
    request.current = controller;
    sending(true);
    fail("");
    try {
      const next = await action(AbortSignal.any([controller.signal, AbortSignal.timeout(20000)]));
      if (!controller.signal.aborted) transition(next);
    } catch (error) {
      if (controller.signal.aborted) return;
      if (denied(error)) onDenied();
      else fail(failure(error));
    } finally {
      request.current = null;
      sending(false);
    }
  }

  const rubric = inputs?.rubrics.find((r) => r.published.id === job?.rubric);
  const finished = operation?.status === "SUCCEEDED" || operation?.status === "FAILED";
  const failed = operation?.status === "FAILED";

  return (
    <section>
      <h2>Перерасчёт · {scope.card.name}</h2>
      <p>{scope.card.course} · Проверка v{scope.card.check.version}</p>
      {job && (
        <div className="note">
          <strong>{job.stage === "preview" ? "Предпросмотр" : "Подтверждение"}</strong>
          <p role="status">{operation
            ? phases[operation.status] + " · " + operation.processed + " из " + operation.total
            : "Запрашиваем состояние…"}</p>
          <small>Операция · {job.id}</small>
          <small>Рубрика · {rubric ? rubric.name + " v" + rubric.published.version : job.rubric}</small>
          {!persisted && <p role="alert">Хранилище вкладки недоступно. До завершения не покидайте страницу.</p>}
        </div>
      )}
      {busy && <p role="status">Отправляем запрос…</p>}
      {readError && <div role="alert">
        <p>{readError}</p>
        <button onClick={() => { blocked(""); reload(retry + 1); }}>Повторить чтение</button>
      </div>}
      {error && <p role="alert">{error}</p>}
      {!job && !inputs && !readError && <p role="status">Загружаем сдачи и рубрики…</p>}
      {!job && inputs && <Picker inputs={inputs} busy={busy}
        submit={(ids, rubric) => submit((signal) => client.start(inputs, ids, rubric, signal))} />}
      {job && preview && inputs && error !== outdated && <Diff preview={preview} inputs={inputs} busy={busy}
        submit={(ids) => submit((signal) => client.confirm(job, preview, ids, signal))} />}
      {failed && <p role="alert">{operation.errors?.some((e) => e.code === "revision_conflict")
        ? outdated : "Операция не завершена. Проверьте доступ и совместимость рубрики."}</p>}
      {job?.stage === "confirm" && operation?.status === "SUCCEEDED" &&
        <p role="status">CrAT применил изменения. Передачу оценок в Moodle можно проверить в журнале.</p>}
      <div className="actions">
        {finished && <button disabled={busy} onClick={() => transition()}>Новый предпросмотр</button>}
        <button disabled={busy} onClick={close}>К правилам отчёта</button>
        <button disabled={busy} onClick={openJournal}><Icon name="list" />К сдачам</button>
      </div>
    </section>
  );
}
