import f411Example from "../../../../examples/scenarios/uart_gpio_control_f411.yaml?raw";
import { lazy, Suspense } from "react";
import { useRef, useState } from "react";
import { StaffError, type Schema } from "./client";
import type { createStaffMock } from "./mock";
import { createDraftCommands, normalizeYaml } from "./draftCommands";
import { Notice, useData, v, type ScreenProps } from "./ui";

type Props = ScreenProps & {
  demo: Pick<ReturnType<typeof createStaffMock>, "sample" | "concurrentEdit" | "setEditable">;
};
type Draft = Schema["ContentDraft"];

const VisualEditor = lazy(() => import("./VisualEditor"));

export function Editor({ api, lab, demo }: Props) {
  const { value, error } = useData(async () => {
    const content = await api("listContent", { path: { lab: lab.id } });
    const card = content.items.find((item) => item.kind === "scenario");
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
  return <DraftEditor api={api} lab={lab} demo={demo} initial={value} />;
}

function download(text: string, filename: string) {
  const link = document.createElement("a");
  link.href = URL.createObjectURL(new Blob([normalizeYaml(text)], { type: "application/yaml;charset=utf-8" }));
  link.download = filename;
  link.click();
  setTimeout(() => URL.revokeObjectURL(link.href), 1000);
}

function DraftEditor({ api, demo, initial }: Props & { initial: Draft }) {
  const [draft, setDraft] = useState(initial);
  const [command] = useState(() => createDraftCommands(api));
  const [draftText, setText] = useState(initial.source_yaml);
  // Keep virtual F411 edits independent of the K5 draft and its revision.
  const [blackPill, showBlackPill] = useState(false);
  const [exampleText, setExampleText] = useState(() => normalizeYaml(f411Example));
  const text = blackPill ? exampleText : draftText;
  const filename = blackPill ? "uart_gpio_control_f411.yaml" : "uart_gpio_control.yaml";
  const [message, setMessage] = useState("");
  const [stale, setStale] = useState(false);
  const [remote, setRemote] = useState<Draft>();
  const [forbidden, setForbidden] = useState(!initial.editable);
  const [valid, setValid] = useState(false);
  const [comment, setComment] = useState("");
  const [diagnostics, setDiagnostics] = useState<Schema["Diagnostic"][]>([]);
  const [busy, setBusy] = useState(false);
  const [version, setVersion] = useState<Schema["PublishedContent"]>();
  const [visual, setVisual] = useState(false);
  const editor = useRef<HTMLTextAreaElement>(null);
  const file = useRef<HTMLInputElement>(null);
  const path = { id: draft.item_id };
  const blocked = busy || (!blackPill && (stale || forbidden));
  const dirty = draftText !== draft.source_yaml;
  const { value: versions, error } = useData(async () => {
    const refs: Schema["VersionRef"][] = [];
    let cursor: string | undefined;
    do {
      const page: Schema["VersionPage"] = await api("listVersions", { path, query: { cursor } });
      refs.push(...page.items);
      cursor = page.next_cursor ?? undefined;
    } while (cursor);
    return refs;
  }, [draft.item_id, draft.published?.id]);

  function edit(s: string) {
    if (blackPill) return setExampleText(s);
    setText(s);
    setValid(false);
    setDiagnostics([]);
    setMessage("");
  }
  function resolve(current: Draft, keep: boolean) {
    setDraft(current);
    edit(keep ? text : current.source_yaml);
    setRemote(undefined);
    setStale(false);
    setForbidden(!current.editable);
    if (keep)
      setMessage("Ваш текст в редакторе. Для записи поверх r" + current.revision + " сохраните его.");
  }
  async function run(action: () => Promise<void>) {
    setBusy(true);
    setMessage("");
    try {
      await action();
    } catch (e) {
      setValid(false);
      setMessage((e as Error).message);
      if (e instanceof StaffError && e.problem.code === "forbidden") setForbidden(true);
      if (e instanceof StaffError && e.problem.code === "revision_conflict") {
        setStale(true);
        setRemote(undefined);
        try {
          setRemote(await api("getDraft", { path }));
        } catch (readError) {
          setMessage((readError as Error).message);
        }
      }
    } finally {
      setBusy(false);
    }
  }
  async function check() {
    const saved = dirty
      ? await command("saveDraft", {
          path,
          body: { schema_version: v, expected_revision: draft.revision, source_yaml: text },
        })
      : draft;
    setDraft(saved);
    const result = await command("validateDraft", {
      path,
      body: { schema_version: v, expected_revision: saved.revision },
    });
    if (result.revision !== saved.revision) throw new Error("Проверена другая ревизия черновика.");
    setDiagnostics(result.diagnostics);
    const ok = !result.diagnostics.some((item) => item.severity === "error");
    setValid(ok);
    if (ok) setMessage("Ошибок нет. Совместимых стендов — " + result.compatible_benches.length + ".");
  }
  async function publish() {
    const published = await command("publishDraft", {
      path,
      body: { schema_version: v, expected_revision: draft.revision, comment },
    });
    setDraft({ ...draft, published: published.reference });
    setVersion(published);
    setComment("");
    setValid(false);
    setMessage(
      "Опубликована версия " + published.reference.version + ". Привязка в Moodle не изменилась.",
    );
  }
  async function restore() {
    if (!version || dirty) return;
    const restored = await command("restoreDraft", {
      path: { id: version.reference.id },
      body: { schema_version: v, expected_revision: draft.revision },
    });
    resolve(restored, false);
    setMessage(
      "В черновик r" + restored.revision + " загружена версия " + version.reference.version + ".",
    );
  }
  function locate(line: number, column?: number) {
    const area = editor.current;
    if (!area) return;
    const lines = area.value.split("\n");
    const content = lines[line - 1] ?? "";
    const offset = column ? [...content].slice(0, column - 1).join("").length : 0;
    const start = lines.slice(0, line - 1).reduce((n, s) => n + s.length + 1, 0) + offset;
    const length = column ? (content.slice(offset).match(/^[\w.-]+/)?.[0]?.length ?? 1) : content.length;
    area.focus();
    area.setSelectionRange(start, start + length);
    area.scrollTop = Math.max(0, line - 4) * 22;
  }
  return (
    <>
      <div className="heading">
        <div>
          <h1>Сценарий</h1>
          {blackPill ? (
            <p>BlackPill STM32F411CEU6 · Виртуальный пример · Только локальный экспорт</p>
          ) : (
            <p>{draft.name} · Черновик r{draft.revision}{dirty && " · Не сохранён"}</p>
          )}
        </div>
        <div className="actions">
          <button disabled={busy} onClick={() => {
            setVisual(false);
            showBlackPill(!blackPill);
          }}>
            {blackPill ? "К черновику BluePill" : "Пример BlackPill"}
          </button>
          {!blackPill && (
            <button disabled={blocked || !valid || dirty} onClick={() => run(publish)}>
              Опубликовать версию
            </button>
          )}
        </div>
      </div>
      <div className="actions">
        <button aria-pressed={!visual} onClick={() => setVisual(false)}>YAML</button>
        <button aria-pressed={visual} disabled={blocked} onClick={() => setVisual(true)}>Блоки</button>
        {visual && <button onClick={() => download(text, filename)}>Экспорт YAML</button>}
      </div>
      {visual && !blocked ? (
        <Suspense fallback={<p>Загружаем редактор…</p>}>
          <VisualEditor source={text} edit={edit} jump={line => {
            setVisual(false);
            requestAnimationFrame(() => locate(line));
          }} />
        </Suspense>
      ) : <div className="split">
        <section className="card code">
          <div className="between">
            <b>{filename}</b>
            <span>{blackPill ? "Демо" : draft.published ? "v" + draft.published.version : "Черновик"}</span>
          </div>
          <textarea
            ref={editor}
            aria-label="Сценарий YAML"
            spellCheck={false}
            value={text}
            readOnly={busy}
            onChange={(e) => edit(e.target.value)}
          />
          <div className="actions">
            {!blackPill && <>
              <button className="primary" disabled={blocked} onClick={() => run(check)}>
                Сохранить и проверить
              </button>
              <input
                ref={file}
                type="file"
                accept=".yaml,.yml"
                aria-label="Файл YAML"
                hidden
                onChange={(e) => {
                  const source = e.target.files?.[0];
                  e.target.value = "";
                  if (!source) return;
                  void run(async () => {
                    const bytes = await source.arrayBuffer();
                    const yaml = new TextDecoder("utf-8", { fatal: true }).decode(bytes);
                    edit(normalizeYaml(yaml));
                    setMessage("Файл загружен в редактор. Сохраните его для проверки.");
                  });
                }}
              />
              <button disabled={busy} onClick={() => file.current?.click()}>
                Импорт YAML
              </button>
            </>}
            <button onClick={() => download(text, filename)}>Экспорт YAML</button>
            <button disabled={busy} onClick={() => edit(blackPill ? normalizeYaml(f411Example) : demo.sample)}>
              Вернуть образец
            </button>
          </div>
        </section>
        {blackPill ? (
          <aside className="card box">
            <h2>Управление PA5 через USART1</h2>
            <p>Откройте «Блоки», чтобы изменить шаги. Редактор проверяет структуру DSL 1.0.
              Для проверки совместимости в C4 используйте профиль blackpill_basic.</p>
            <p className="note">Физический стенд требует допуска инженера. Пример не отправляется
              на оборудование и не влияет на публикации в Moodle.</p>
            <p>Правки черновика BluePill сохраняются при переключении. До выхода из раздела
              выгрузите свои изменения через «Экспорт YAML».</p>
          </aside>
        ) : <aside className="card box">
          <h2>Проверка сценария</h2>
          {message && (
            <p role="status" className="note">
              {message}
            </p>
          )}
          {diagnostics.map((d, i) => (
            <div key={i} role="alert" className={d.severity === "error" ? "note error" : "note"}>
              <b>
                Строка {d.line} · Столбец {d.column}
              </b>
              <p>{d.message}</p>
              <button onClick={() => locate(d.line, d.column)}>К месту ошибки</button>
            </div>
          ))}
          {forbidden && (
            <p role="alert">
              Доступ к записи отозван. Можно сохранить локальный текст через «Экспорт YAML».
            </p>
          )}
          {stale && (
            <>
              <p>Локальный текст остаётся в редакторе. Сравните его с новой ревизией.</p>
              {remote ? (
                <>
                  <b>На сервере · r{remote.revision}</b>
                  <pre className="revision" tabIndex={0}>
                    {remote.source_yaml}
                  </pre>
                  <div className="actions">
                    <button disabled={busy} onClick={() => resolve(remote, false)}>
                      Загрузить серверную версию
                    </button>
                    <button disabled={busy} onClick={() => resolve(remote, true)}>
                      Оставить свой текст
                    </button>
                  </div>
                </>
              ) : (
                <button
                  disabled={busy}
                  onClick={() => run(async () => setRemote(await api("getDraft", { path })))}
                >
                  Повторить загрузку
                </button>
              )}
            </>
          )}
          {valid && !blocked && (
            <label>
              Успешного тестового запуска нет. Публикация доступна без запуска.
              <input
                aria-label="Комментарий к публикации"
                placeholder="Комментарий к публикации"
                value={comment}
                onChange={(e) => setComment(e.target.value)}
              />
            </label>
          )}
          <p>В деморежиме проверяется только образец первой лабораторной.</p>
          <button
            disabled={busy}
            onClick={() => edit(demo.sample.replace("pin: PA5", "pin: PA99"))}
          >
            Подставить неверный вывод
          </button>
          <hr />
          <h3>Опубликованные версии</h3>
          {error && <p role="alert">{error}</p>}
          <label>
            Просмотреть YAML
            <select
              disabled={busy}
              value={version?.reference.id ?? ""}
              onChange={(e) => {
                const id = e.target.value;
                if (!id) return setVersion(undefined);
                void run(async () => setVersion(await api("getVersion", { path: { id } })));
              }}
            >
              <option value="">Выберите версию</option>
              {versions?.map((item) => (
                <option key={item.id} value={item.id}>
                  v{item.version}
                </option>
              ))}
            </select>
          </label>
          {version && (
            <>
              <p className="note">{version.comment || "Без комментария"}</p>
              <pre className="revision" tabIndex={0}>
                {version.source_yaml}
              </pre>
              <button disabled={blocked || dirty} onClick={() => run(restore)}>
                Восстановить в черновик
              </button>
              {dirty && <p>Сохраните изменения перед восстановлением.</p>}
            </>
          )}
          <hr />
          <h3>Одновременное изменение</h3>
          <p>Измените права или черновик в макете и попробуйте сохранить свой текст.</p>
          <div className="actions">
            <button
              disabled={blocked}
              onClick={() => {
                demo.concurrentEdit();
                setMessage("Вторая вкладка сохранила изменения.");
              }}
            >
              Изменить в другой вкладке
            </button>
            <button
              disabled={busy || stale}
              onClick={() => {
                demo.setEditable(forbidden);
                if (forbidden) setForbidden(false);
                setMessage(forbidden ? "Доступ восстановлен." : "Доступ изменён. Попробуйте сохранить.");
              }}
            >
              {forbidden ? "Вернуть доступ" : "Отозвать доступ к записи"}
            </button>
          </div>
        </aside>}
      </div>}
    </>
  );
}
