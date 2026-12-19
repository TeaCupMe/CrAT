import { lazy, Suspense, useEffect, useState } from "react";
import type { Schema, StaffClient } from "./client";
import { createTrial, explainTrial, readChoices, readTrial, trialHistory } from "./testLaunch";
import { Icon } from "./ui";
import { readRetention, retentionError } from "./retention";
import { canTest } from "./benchControl";
import TestScore from "./TestScore";
import "./trial.css";

const FileRetention = lazy(() => import("./FileRetention"));
const MeasurementViewer = lazy(() => import("./MeasurementViewer"));

type Props = { api: StaffClient; actor: string; lab: Schema["Laboratory"]; exit: () => void };
type Choices = Awaited<ReturnType<typeof readChoices>>;
type Progress = Awaited<ReturnType<typeof readTrial>>;
const stages: Record<Schema["RunStatus"], string> = {
  ASSIGNED: "Стенд назначен", PREPARING: "Подготовка", FLASHING: "Загрузка модели",
  EXECUTING: "Выполнение сценария", UPLOADING: "Отправка измерений",
  COMPLETED: "Завершён", FAILED: "Ошибка", EXPIRED: "Время истекло", CANCELLED: "Отменён",
};
const states = {
  PENDING: "В очереди", RUNNING: "Запуск выполняется",
  FAILED: "Запуск не завершён", SUCCEEDED: "Измерения получены",
};

function Tracking({ api, lab, id, recent, forget }: Pick<Props, "api" | "lab"> & {
  id: string; recent: string[]; forget: (completed: boolean) => void;
}) {
  const [open, measure] = useState(false);
  const [result, update] = useState<Progress>();
  const [error, fail] = useState("");
  const [retry, refresh] = useState(0);
  useEffect(() => {
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout>;
    const poll = async () => {
      fail("");
      try {
        const signal = AbortSignal.any([controller.signal, AbortSignal.timeout(15000)]);
        const current = await readTrial(api, id, signal);
        if (controller.signal.aborted) return;
        update(current);
        if (["PENDING", "RUNNING"].includes(current.operation.status)) timer = setTimeout(poll, 2000);
      } catch (e) {
        if (!controller.signal.aborted) {
          update(undefined);
          fail(explainTrial(e));
        }
      }
    };
    void poll();
    return () => { controller.abort(); clearTimeout(timer); };
  }, [api, id, retry]);
  const terminal = result && ["SUCCEEDED", "FAILED"].includes(result.operation.status);
  return <section className="card box">
    <h2 role="status">{result ? states[result.operation.status] : error ? "Статус неизвестен" : "Уточняем статус…"}</h2>
    <p>Запуск <code>{id}</code></p>
    {result?.run && <>
      <p>Стенд <code>{result.run.bench_id}</code></p>
      <p>Назначен {new Date(result.run.assigned_at).toLocaleString("ru")} · {stages[result.run.status]}</p>
    </>}
    {error && <p role="alert">{error}</p>}
    {result?.operation.status === "SUCCEEDED" && result.run?.status === "COMPLETED" &&
      <TestScore key={id} api={api} id={id} />}
    {!terminal && <p>Можно вернуться к лабораториям. Закрытие окна не отменяет запуск.</p>}
    <div className="actions">
      {error && <button onClick={() => refresh(retry + 1)}>Проверить статус</button>}
      {result?.operation.status === "SUCCEEDED" &&
        <button onClick={() => measure(true)}>Измерения</button>}
      {(terminal || error) && <button onClick={() => forget(result?.operation.status === "SUCCEEDED")}>{terminal ? "Новый запуск" : "Убрать из отслеживания"}</button>}
    </div>
    {result && canTest(lab) && <Suspense fallback={<p role="status">Проверяем сроки…</p>}>
      <FileRetention api={api} lab={lab} kind="test" id={id} phase={result.operation.status} />
    </Suspense>}
    {open && result?.operation.status === "SUCCEEDED" && <Suspense fallback={<p role="status">Открываем измерения…</p>}>
      <MeasurementViewer api={api} source={{ kind: "test", id }} close={() => measure(false)}
        alternatives={recent.filter((other) => other !== id).map((other) => ({ id: other, label: "TEST · " + other }))} />
    </Suspense>}
  </section>;
}

function Samples() {
  const [board, select] = useState("blackpill");
  return <aside className="card box">
    <h2>Только для симулятора</h2>
    <p>Код из файла не исполняется. Не прошивайте эти файлы на плату.</p>
    <p><b>reference.bin</b> моделирует эталонное поведение, <b>partial.bin</b> выполняет задание частично.</p>
    <label>Платформа для генератора
      <select value={board} onChange={(event) => select(event.target.value)}>
        <option value="blackpill">BlackPill · STM32F411CEU6</option>
        <option value="bluepill">BluePill · STM32F103C8T6</option>
      </select>
    </label>
    <p>Выберите платформу стенда. Выполните в корне проекта с установленными зависимостями.</p>
    <code>uv run --no-sync python -m crat_server.demo_worker samples --profile examples/profiles/{board}_basic.yaml --output .cache/samples-{board}</code>
    <p>Откройте один из файлов из <b>.cache/samples-{board}</b>.</p>
  </aside>;
}

function choices(items: Choices["targets"]) {
  return items.map(({ key, label }) => <option key={key} value={key}>{label}</option>);
}

export default function TestLaunchPanel({ api, actor, lab, exit }: Props) {
  const [recent, rememberRun] = useState<string[]>([]);
  const [history] = useState(() => trialHistory(actor, lab.id));
  const [id, track] = useState(history.read);
  const [stored, remember] = useState(true);
  const [launch] = useState(() => createTrial(api));
  const [busy, wait] = useState(false);
  const [data, show] = useState<Choices>();
  const [error, fail] = useState("");
  const [retry, refresh] = useState(0);
  const labId = lab.id;
  const allowed = lab.permissions.includes("test_run");
  useEffect(() => {
    if (id) return;
    const controller = new AbortController();
    const signal = AbortSignal.any([controller.signal, AbortSignal.timeout(15000)]);
    show(undefined);
    fail("");
    readChoices(api, lab, signal).then((items) => {
      if (!controller.signal.aborted) show(items);
    }).catch((e) => {
      if (!controller.signal.aborted) fail(explainTrial(e));
    });
    return () => controller.abort();
  }, [api, id, labId, allowed, retry]);

  function follow(next: string) {
    remember(history.save(next));
    track(next);
    fail("");
  }

  return <section className="trial">
    <div className="heading">
      <h1>Тестовый запуск</h1>
      <button disabled={busy} onClick={exit}>К лабораториям</button>
    </div>
    <p>{lab.name} · Виртуальный стенд. Пробный балл виден только вам и не передаётся в Moodle.</p>
    {!stored && <p role="alert">Хранилище вкладки недоступно. После перезагрузки статус может потеряться.</p>}
    {id ? <Tracking key={id} api={api} lab={lab} id={id} recent={recent} forget={(completed) => {
      if (completed) rememberRun([id, ...recent].slice(0, 10));
      follow("");
    }} /> :
      <div className="trial-grid">
        <section className="card box">
          <div className="between">
            <h2>Параметры</h2>
            <button disabled={busy} onClick={() => refresh(retry + 1)}>Обновить список</button>
          </div>
          {!data ? (!error && <p role="status">Загружаем стенды и материалы…</p>)
            : !data.targets.length ? <p>Нужен зарегистрированный виртуальный стенд вне обслуживания.</p>
            : !data.scenarios.length ? <p>Создайте черновик или опубликуйте сценарий в этой лаборатории.</p>
            : <form onSubmit={async (e) => {
              e.preventDefault();
              if (busy) return;
              const values = new FormData(e.currentTarget);
              wait(true);
              fail("");
              try { follow((await launch(lab, data, values)).id); }
              catch (e) { fail(explainTrial(e)); }
              finally { wait(false); }
            }}>
              <label>Стенд или профиль
                <select name="target" required disabled={busy}>{choices(data.targets)}</select>
              </label>
              <small>Если подходящий стенд занят или отключён, запрос останется в очереди.</small>
              <label>Сценарий
                <select name="scenario" required disabled={busy}>{choices(data.scenarios)}</select>
              </label>
              <small>Черновик запускается в сохранённой ревизии.</small>
              <label>Рубрика
                <select name="rubric" disabled={busy}>
                  <option value="">Без рубрики</option>
                  {choices(data.rubrics)}
                </select>
              </label>
              <small>Версия фиксируется после проверки совместимости.</small>
              <label>Контрольный файл симулятора
                <input type="file" name="firmware" required accept=".bin" disabled={busy} />
              </label>
              <button className="primary" type="submit" disabled={busy}>
                <Icon name="pulse" />{busy ? "Отправляем…" : "Запустить сценарий"}
              </button>
            </form>}
          {error && <p role="alert">{error}</p>}
        </section>
        <div>
          {canTest(lab) && <details className="card box">
            <summary>Открыть свой запуск по UUID</summary>
            <p>Введите идентификатор из карточки запуска, чтобы вернуться к результатам или изменить защиту файлов.</p>
            <form onSubmit={async (event) => {
              event.preventDefault();
              if (busy) return;
              const previous = String(new FormData(event.currentTarget).get("test")).toLowerCase();
              wait(true);
              fail("");
              try {
                await readRetention(api, lab, { kind: "test", id: previous }, AbortSignal.timeout(15000));
                follow(previous);
              } catch (error) { fail(retentionError(error, "test")); }
              finally { wait(false); }
            }}>
              <label>UUID тестового запуска
                <input required name="test" disabled={busy} pattern="[a-fA-F0-9]{8}-([a-fA-F0-9]{4}-){3}[a-fA-F0-9]{12}" />
              </label>
              <button type="submit" disabled={busy}>Открыть запуск</button>
            </form>
          </details>}
          <Samples />
        </div>
      </div>}
  </section>;
}
