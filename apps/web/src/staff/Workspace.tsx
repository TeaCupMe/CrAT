import { useRef, useState } from "react";
import { StaffError, type Schema } from "./client";
import { Icon, key, Notice, title, useData, v, type ScreenProps } from "./ui";

export function Editor({ api, lab, change }: { change: () => void } & ScreenProps) {
  const { value, error } = useData(async () => {
    const card = (await api("listContent", { path: { lab: lab.id } })).items[0];
    return card ? await api("getDraft", { path: { id: card.item_id } }) : null;
  }, [lab.id]);
  if (value === undefined) return <Notice error={error} />;
  if (!value)
    return (
      <section className="card box">
        <h2>Сценарии</h2>
        <p>В этой лаборатории нет сценариев.</p>
      </section>
    );
  return <DraftEditor api={api} lab={lab} change={change} initial={value} />;
}
function DraftEditor({
  api,
  change,
  initial,
}: ScreenProps & { change: () => void; initial: Schema["ContentDraft"] }) {
  const [draft, update] = useState(initial);
  const [text, type] = useState(initial.source_yaml);
  const [message, set] = useState("");
  const [stale, mark] = useState(false);
  const [valid, allow] = useState(false);
  const [diagnostic, show] = useState<Schema["Diagnostic"]>();
  const [busy, lock] = useState(false);
  const editor = useRef<HTMLTextAreaElement>(null);
  const path = { id: draft.item_id };
  function edit(s: string) {
    type(s);
    allow(false);
    show(undefined);
    set("");
  }
  async function run(action: "reload" | "check" | "publish") {
    lock(true);
    set("");
    try {
      if (action === "reload") {
        const revision = await api("getDraft", { path });
        update(revision);
        edit(revision.source_yaml);
        mark(false);
      } else if (action === "check") {
        const saved =
          text === draft.source_yaml
            ? draft
            : await api("saveDraft", {
                path,
                key: key(),
                body: { schema_version: v, expected_revision: draft.revision, source_yaml: text },
              });
        update(saved);
        const check = await api("validateDraft", {
          path,
          key: key(),
          body: { schema_version: v, expected_revision: saved.revision },
        });
        show(check.diagnostics[0]);
        allow(!check.diagnostics.length);
        if (!check.diagnostics.length)
          set(
            "Ошибок в образце нет. Совместимых стендов — " + check.compatible_benches.length + ".",
          );
      } else {
        const version = await api("publishDraft", {
          path,
          key: key(),
          body: {
            schema_version: v,
            expected_revision: draft.revision,
            comment: "Проверено в макете",
          },
        });
        update({ ...draft, published: version.reference });
        allow(false);
        set(
          "Опубликована версия " +
            version.reference.version +
            ". Привязка в Moodle сохранена без изменений.",
        );
      }
    } catch (e) {
      if (e instanceof StaffError && e.problem.code === "revision_conflict") mark(true);
      set((e as Error).message);
    } finally {
      lock(false);
    }
  }
  function locate() {
    if (!diagnostic || !editor.current) return;
    const area = editor.current;
    const pos =
      text
        .split("\n")
        .slice(0, diagnostic.line - 1)
        .reduce((a, l) => a + l.length + 1, 0) +
      diagnostic.column -
      1;
    area.focus();
    area.setSelectionRange(pos, pos + 4);
    area.scrollTop = Math.max(0, diagnostic.line - 4) * 22;
  }
  return (
    <>
      <div className="heading">
        <div>
          <h1>Сценарий</h1>
          <p>
            {title} · Черновик r{draft.revision}
          </p>
        </div>
        <button disabled={busy || !valid || stale} onClick={() => run("publish")}>
          Опубликовать версию
        </button>
      </div>
      <div className="split">
        <section className="card code">
          <div className="between">
            <b>uart_gpio_control.yaml</b>
            <span>v{draft.published?.version}</span>
          </div>
          <textarea
            ref={editor}
            aria-label="Сценарий YAML"
            spellCheck={false}
            value={text}
            disabled={busy}
            onChange={(e) => edit(e.target.value)}
          />
          <div className="actions">
            <button className="primary" disabled={busy || stale} onClick={() => run("check")}>
              Сохранить и проверить
            </button>
            <button disabled={busy} onClick={() => edit(initial.source_yaml)}>
              Вернуть образец
            </button>
          </div>
        </section>
        <aside className="card box">
          <h2>Проверка сценария</h2>
          <p>
            Макет использует сценарий первой лабораторной. Для проверки диагностики замените один
            вывод.
          </p>
          <button onClick={() => edit(initial.source_yaml.replace("pin: PA5", "pin: PA99"))}>
            Подставить неверный вывод
          </button>
          {diagnostic && (
            <div role="alert" className="note error">
              <b>
                Строка {diagnostic.line} · Столбец {diagnostic.column}
              </b>
              <p>{diagnostic.message}</p>
              <button onClick={locate}>К месту ошибки</button>
            </div>
          )}
          <hr />
          <h3>Одновременное изменение</h3>
          <p>Измените черновик в другой вкладке макета, затем попробуйте сохранить свой текст.</p>
          <button
            disabled={stale || busy}
            onClick={() => {
              change();
              edit(text + "\n");
              set("Вторая вкладка сохранила изменения.");
            }}
          >
            Изменить в другой вкладке
          </button>
          {message && (
            <p role="status" className="note">
              {message}
            </p>
          )}
          {stale && (
            <>
              <p>
                Локальный текст остаётся в редакторе. Скопируйте нужные изменения перед загрузкой.
              </p>
              <button onClick={() => run("reload")}>Загрузить серверную версию</button>
            </>
          )}
        </aside>
      </div>
    </>
  );
}

export function Benches({ api, lab }: ScreenProps) {
  const [tick, update] = useState(0);
  const [message, set] = useState("");
  const { value, error } = useData(
    () => api("listBenches", { path: { lab: lab.id } }),
    [lab.id, tick],
  );
  async function command(b: Schema["Bench"], action: Schema["BenchCommand"]["action"]) {
    try {
      await api("commandBench", {
        path: { id: b.id },
        key: key(),
        body: {
          schema_version: v,
          expected_revision: b.revision,
          action,
          reason: "Проверка оборудования в макете",
        },
      });
      update(tick + 1);
      set(
        action === "self_test"
          ? "Диагностика завершена. RDC2 не подключён."
          : "Состояние стенда обновлено.",
      );
    } catch (e) {
      set((e as Error).message);
    }
  }
  return (
    <>
      <div className="heading">
        <div>
          <h1>Стенды</h1>
          <p>{lab.name} · BluePill Basic</p>
        </div>
      </div>
      {message && (
        <p className="note" role="status">
          {message}
        </p>
      )}
      {!value ? (
        <Notice error={error} />
      ) : (
        <div className="tiles">
          {value.items.map((b) => (
            <section className="card box" key={b.id}>
              <div className="between">
                <h2>{b.name}</h2>
                <span
                  className={
                    "badge " +
                    (b.state === "READY"
                      ? "COMPLETED"
                      : b.state === "FAULTED"
                        ? "TECHNICAL_ERROR"
                        : "QUEUED")
                  }
                >
                  {b.state === "READY"
                    ? "Готов"
                    : b.state === "FAULTED"
                      ? "Неисправен"
                      : "Обслуживание"}
                </span>
              </div>
              <p>STM32F103C8T6 · Профиль v{b.profile.version}</p>
              {b.instruments.map((i) => (
                <div className="choice" key={i.instrument}>
                  <Icon name="chip" />
                  <b>{i.driver}</b>
                  <span className={i.status === "AVAILABLE" ? "sync" : "miss"}>
                    {i.status === "AVAILABLE"
                      ? "Доступен"
                      : i.status === "MISSING"
                        ? "Не подключён"
                        : "Ошибка"}
                  </span>
                </div>
              ))}
              <p className="note">{b.problem}</p>
              {lab.permissions.includes("manage_benches") && (
                <div className="actions">
                  <button
                    onClick={() => command(b, b.state === "MAINTENANCE" ? "resume" : "maintenance")}
                  >
                    {b.state === "MAINTENANCE" ? "Возобновить" : "На обслуживание"}
                  </button>
                  <button
                    disabled={b.state === "MAINTENANCE"}
                    onClick={() => command(b, "self_test")}
                  >
                    Самодиагностика
                  </button>
                </div>
              )}
            </section>
          ))}
        </div>
      )}
    </>
  );
}

export function Assignment({ api, lab, open }: { open: () => void } & ScreenProps) {
  const { value, error } = useData(
    () => api("listAssignments", { path: { lab: lab.id } }),
    [lab.id],
  );
  const card = value?.items[0];
  const [message, set] = useState("");
  const [policy, update] = useState<Schema["AssignmentCard"]>();
  const active = policy ?? card;
  if (!active) return <Notice error={error} />;
  const save = async (mode: string) => {
    try {
      const result = await api("setReportPolicy", {
        path: { id: active.id },
        key: key(),
        body: {
          schema_version: v,
          expected_revision: active.revision,
          mode: mode as Schema["ReportMode"],
          visible_details: [],
          visible_criteria: mode === "minimal" ? [] : ["0", "1", "2", "3", "4"],
        },
      });
      update(result);
      set("Видимость отчёта обновлена в макете.");
    } catch (e) {
      set((e as Error).message);
    }
  };
  return (
    <>
      <div className="heading">
        <h1>Задания</h1>
      </div>
      <section className="card box">
        <h2>{active.name}</h2>
        <p>
          {active.course} · Moodle · Версия проверки {active.check.version}
        </p>
        <hr />
        <label>
          Отчёт студента
          <select value={active.report_mode} onChange={(e) => save(e.target.value)}>
            <option value="educational">Критерии и пояснения</option>
            <option value="minimal">Только балл и комментарий</option>
          </select>
        </label>
        <p role="status">{message}</p>
        <p>Привязка к новой версии выполняется отдельно в настройках задания Moodle.</p>
        <button className="primary" onClick={open}>
          Открыть попытки <Icon name="arrow" />
        </button>
      </section>
    </>
  );
}
