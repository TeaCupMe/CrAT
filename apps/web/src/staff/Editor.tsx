import { lazy, Suspense } from "react";
import { useRef, useState } from "react";
import { StaffError, type Schema } from "./client";
import type { createStaffMock } from "./mock";
import { key, Notice, useData, v, type ScreenProps } from "./ui";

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

const filename = "uart_gpio_control.yaml";
function download(text: string) {
  const link = document.createElement("a");
  link.href = URL.createObjectURL(new Blob([text], { type: "application/yaml;charset=utf-8" }));
  link.download = filename;
  link.click();
  setTimeout(() => URL.revokeObjectURL(link.href), 1000);
}

function DraftEditor({ api, demo, initial }: Props & { initial: Draft }) {
  const [draft, update] = useState(initial);
  const [text, type] = useState(initial.source_yaml);
  const [message, set] = useState("");
  const [stale, mark] = useState(false);
  const [remote, compare] = useState<Draft>();
  const [forbidden, deny] = useState(!initial.editable);
  const [valid, allow] = useState(false);
  const [comment, describe] = useState("");
  const [diagnostics, show] = useState<Schema["Diagnostic"][]>([]);
  const [busy, lock] = useState(false);
  const [version, preview] = useState<Schema["PublishedContent"]>();
  const [visual, mode] = useState(false);
  const editor = useRef<HTMLTextAreaElement>(null);
  const file = useRef<HTMLInputElement>(null);
  const path = { id: draft.item_id };
  const blocked = busy || stale || forbidden;
  const dirty = text !== draft.source_yaml;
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
    type(s);
    allow(false);
    show([]);
    set("");
  }
  function resolve(current: Draft, keep: boolean) {
    update(current);
    edit(keep ? text : current.source_yaml);
    compare(undefined);
    mark(false);
    deny(!current.editable);
    if (keep)
      set("Ваш текст в редакторе. Для записи поверх r" + current.revision + " сохраните его.");
  }
  async function run(action: () => Promise<void>) {
    lock(true);
    set("");
    try {
      await action();
    } catch (e) {
      allow(false);
      set((e as Error).message);
      if (e instanceof StaffError && e.problem.code === "forbidden") deny(true);
      if (e instanceof StaffError && e.problem.code === "revision_conflict") {
        mark(true);
        compare(undefined);
        try {
          compare(await api("getDraft", { path }));
        } catch (readError) {
          set((readError as Error).message);
        }
      }
    } finally {
      lock(false);
    }
  }
  async function check() {
    const saved = dirty
      ? await api("saveDraft", {
          path,
          key: key(),
          body: { schema_version: v, expected_revision: draft.revision, source_yaml: text },
        })
      : draft;
    update(saved);
    const result = await api("validateDraft", {
      path,
      key: key(),
      body: { schema_version: v, expected_revision: saved.revision },
    });
    if (result.revision !== saved.revision) throw new Error("Проверена другая ревизия черновика.");
    show(result.diagnostics);
    const ok = !result.diagnostics.some((item) => item.severity === "error");
    allow(ok);
    if (ok) set("Ошибок нет. Совместимых стендов — " + result.compatible_benches.length + ".");
  }
  async function publish() {
    const published = await api("publishDraft", {
      path,
      key: key(),
      body: { schema_version: v, expected_revision: draft.revision, comment },
    });
    update({ ...draft, published: published.reference });
    preview(published);
    describe("");
    allow(false);
    set(
      "Опубликована версия " + published.reference.version + ". Привязка в Moodle не изменилась.",
    );
  }
  async function restore() {
    if (!version || dirty) return;
    const restored = await api("restoreDraft", {
      path: { id: version.reference.id },
      key: key(),
      body: { schema_version: v, expected_revision: draft.revision },
    });
    resolve(restored, false);
    set(
      "В черновик r" + restored.revision + " загружена версия " + version.reference.version + ".",
    );
  }
  function locate(diagnostic: Schema["Diagnostic"]) {
    const area = editor.current;
    if (!area) return;
    const lines = area.value.split("\n");
    const line = lines[diagnostic.line - 1] ?? "";
    const offset = [...line].slice(0, diagnostic.column - 1).join("").length;
    const pos = lines.slice(0, diagnostic.line - 1).reduce((a, l) => a + l.length + 1, 0) + offset;
    const token = line.slice(offset).match(/^[\w.-]+/)?.[0];
    area.focus();
    area.setSelectionRange(pos, pos + (token?.length ?? 1));
    area.scrollTop = Math.max(0, diagnostic.line - 4) * 22;
  }
  return (
    <>
      <div className="heading">
        <div>
          <h1>Сценарий</h1>
          <p>
            {draft.name} · Черновик r{draft.revision}
            {dirty && " · Не сохранён"}
          </p>
        </div>
        <button disabled={blocked || !valid || dirty} onClick={() => run(publish)}>
          Опубликовать версию
        </button>
      </div>
      <div className="actions">
        <button aria-pressed={!visual} onClick={() => mode(false)}>YAML</button>
        <button aria-pressed={visual} disabled={blocked} onClick={() => mode(true)}>Блоки</button>
        {visual && <button onClick={() => download(text)}>Экспорт YAML</button>}
      </div>
      {visual && !blocked ? (
        <Suspense fallback={<p>Загружаем редактор…</p>}>
          <VisualEditor source={text} edit={edit} jump={line => {
            mode(false);
            requestAnimationFrame(() => {
              const area = editor.current;
              if (!area) return;
              const lines = area.value.split("\n");
              const start = lines.slice(0, line - 1).reduce((n, s) => n + s.length + 1, 0);
              area.focus();
              area.setSelectionRange(start, start + (lines[line - 1]?.length ?? 0));
              area.scrollTop = Math.max(0, line - 4) * 22;
            });
          }} />
        </Suspense>
      ) : <div className="split">
        <section className="card code">
          <div className="between">
            <b>{filename}</b>
            <span>{draft.published ? "v" + draft.published.version : "Черновик"}</span>
          </div>
          <textarea
            ref={editor}
            aria-label="Сценарий YAML"
            spellCheck={false}
            value={text}
            readOnly={busy}
            onChange={(e) => edit(text.includes("\r\n") ? e.target.value.replace(/\n/g, "\r\n") : e.target.value)}
          />
          <div className="actions">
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
                  edit(yaml);
                  set("Файл загружен в редактор. Сохраните его для проверки.");
                });
              }}
            />
            <button disabled={busy} onClick={() => file.current?.click()}>
              Импорт YAML
            </button>
            <button onClick={() => download(text)}>Экспорт YAML</button>
            <button disabled={busy} onClick={() => edit(demo.sample)}>
              Вернуть образец
            </button>
          </div>
        </section>
        <aside className="card box">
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
              <button onClick={() => locate(d)}>К месту ошибки</button>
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
                  onClick={() => run(async () => compare(await api("getDraft", { path })))}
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
                onChange={(e) => describe(e.target.value)}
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
                if (!id) return preview(undefined);
                void run(async () => preview(await api("getVersion", { path: { id } })));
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
                set("Вторая вкладка сохранила изменения.");
              }}
            >
              Изменить в другой вкладке
            </button>
            <button
              disabled={busy || stale}
              onClick={() => {
                demo.setEditable(forbidden);
                if (forbidden) deny(false);
                set(forbidden ? "Доступ восстановлен." : "Доступ изменён. Попробуйте сохранить.");
              }}
            >
              {forbidden ? "Вернуть доступ" : "Отозвать доступ к записи"}
            </button>
          </div>
        </aside>
      </div>}
    </>
  );
}
