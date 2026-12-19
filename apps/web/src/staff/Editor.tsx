import f411Example from "../../../../examples/scenarios/uart_gpio_control_f411.yaml?raw";
import { lazy, Suspense } from "react";
import { useEffect, useRef, useState } from "react";
import { StaffError, type Schema } from "./client";
import type { createStaffMock } from "./mock";
import { readPages } from "./session";
import { mayListInMoodle } from "./materials";
import { createDraftCommands, normalizeYaml, readDraft, readVersion, readYaml } from "./draftCommands";
import { Notice, useData, v, type ScreenProps } from "./ui";

type Props = ScreenProps & {
  demo: Pick<ReturnType<typeof createStaffMock>, "sample" | "concurrentEdit" | "setEditable">;
};
type Draft = Schema["ContentDraft"];

const VersionComparison = lazy(() => import("./VersionComparison"));
const RubricEditor = lazy(() => import("./RubricEditor"));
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
  return <DraftEditor api={api} demo={demo} initial={value} />;
}

function download(text: string, filename: string) {
  const link = document.createElement("a");
  link.href = URL.createObjectURL(new Blob([normalizeYaml(text)], { type: "application/yaml;charset=utf-8" }));
  link.download = filename;
  link.click();
  setTimeout(() => URL.revokeObjectURL(link.href), 1000);
}

type DraftProps = { api: Props["api"]; initial: Draft; lab?: Props["lab"] } & (
  | { demo: Props["demo"]; back?: never }
  | { demo?: never; back: () => void }
);

export function DraftEditor({ api, demo, initial, back, lab }: DraftProps) {
  const [draft, setDraft] = useState(initial);
  const [command] = useState(() => createDraftCommands(api));
  const [draftText, setText] = useState(initial.source_yaml);
  // Keep virtual F411 edits independent of the K5 draft and its revision.
  const [blackPill, showBlackPill] = useState(false);
  const [exampleText, setExampleText] = useState(() => normalizeYaml(f411Example));
  const text = blackPill ? exampleText : draftText;
  const filename = !demo ? draft.kind + "-" + draft.item_id + ".yaml"
    : blackPill ? "uart_gpio_control_f411.yaml" : "uart_gpio_control.yaml";
  const [message, setMessage] = useState("");
  const [stale, setStale] = useState(false);
  const [remote, setRemote] = useState<Draft>();
  const [forbidden, setForbidden] = useState(!initial.editable);
  const [valid, setValid] = useState(false);
  const [comment, setComment] = useState("");
  const [diagnostics, setDiagnostics] = useState<Schema["Diagnostic"][]>([]);
  const [busy, setBusy] = useState(false);
  const [version, setVersion] = useState<Schema["PublishedContent"]>();
  const [listed, setListed] = useState("");
  const eligible = lab && mayListInMoodle(draft, lab);
  const { value: linked } = useData(async () => {
    if (!lab || !eligible) return false;
    const page = await api("listIntegrations", { path: { lab: lab.id }, signal: AbortSignal.timeout(15000) });
    return page.items.some((item) => item.linked);
  }, [lab?.id, eligible]);
  const [visual, setVisual] = useState(false);
  const editor = useRef<HTMLTextAreaElement>(null);
  const file = useRef<HTMLInputElement>(null);
  const path = { id: draft.item_id };
  const locked = !blackPill && (stale || forbidden);
  const blocked = busy || locked;
  const dirty = draftText !== draft.source_yaml;
  const { value: versions, error } = useData(async () => {
    const signal = AbortSignal.timeout(15000);
    return readPages(signal, (cursor) => api("listVersions", { path, query: { cursor }, signal }));
  }, [draft.item_id, draft.published?.id]);

  useEffect(() => {
    if (demo || (!busy && !dirty)) return;
    const warn = (event: BeforeUnloadEvent) => {
      event.preventDefault();
      event.returnValue = true;
    };
    window.addEventListener("beforeunload", warn);
    return () => window.removeEventListener("beforeunload", warn);
  }, [demo, busy, dirty]);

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
      if (e instanceof StaffError && [401, 403, 404].includes(e.status) && e.problem.code !== "csrf_failed")
        setForbidden(true);
      if (e instanceof StaffError && e.problem.code === "revision_conflict") {
        setStale(true);
        setRemote(undefined);
        try {
          setRemote(await readDraft(api, draft.item_id, draft.kind));
        } catch (readError) {
          setMessage((readError as Error).message);
        }
      }
    } finally {
      setBusy(false);
    }
  }
  async function save() {
    const saved = dirty
      ? await command("saveDraft", {
          path,
          body: { schema_version: v, expected_revision: draft.revision, source_yaml: text },
        })
      : draft;
    if (saved.item_id !== draft.item_id || saved.source_yaml !== text)
      throw Error("Получен другой черновик. Проверьте историю правок.");
    setDraft(saved);
    setMessage("Сохранён черновик r" + saved.revision + ".");
    return saved;
  }
  async function check() {
    const saved = await save();
    const result = await command("validateDraft", {
      path,
      body: { schema_version: v, expected_revision: saved.revision },
    });
    if (result.revision !== saved.revision) throw new Error("Проверена другая ревизия черновика.");
    setDiagnostics(result.diagnostics);
    const ok = !result.diagnostics.some((item) => item.severity === "error");
    setValid(ok);
    if (ok) setMessage(draft.kind === "rubric"
      ? "Структура рубрики проверена. Совместимость со сценарием проверяется отдельно."
      : draft.kind === "hardware_profile" ? "Ошибок нет."
      : "Ошибок нет. Совместимых стендов — " + result.compatible_benches.length + ".");
  }
  async function publish() {
    const published = await command("publishDraft", {
      path,
      body: { schema_version: v, expected_revision: draft.revision, comment },
    });
    if (published.item_id !== draft.item_id || published.source_yaml !== draft.source_yaml)
      throw Error("Публикация не совпадает с проверенным черновиком.");
    setDraft({ ...draft, published: published.reference });
    setVersion(published);
    setComment("");
    setValid(false);
    setMessage(
      "Опубликована версия " + published.reference.version + ". Привязка в Moodle не изменилась.",
    );
  }
  async function publishMoodle() {
    if (!eligible || !version || !linked || blocked || dirty) return;
    try {
      const result = await command("publishMoodleCheck", { path: { id: version.reference.id } });
      if (result.item_id !== draft.item_id || result.reference.id !== version.reference.id || result.kind !== "check")
        throw Error("Каталог подтвердил другую версию. Проверьте запись в Moodle.");
      setListed(result.reference.id);
      setMessage("Версия " + result.reference.version + " доступна в каталоге Moodle. Привязка задания не изменилась.");
    } catch (e) {
      if (e instanceof StaffError && e.status === 403) {
        setMessage("Проверьте связь с Moodle и права преподавателя в лаборатории этой проверки.");
        return;
      }
      throw e;
    }
  }
  async function restore() {
    if (!version || dirty) return;
    const restored = await command("restoreDraft", {
      path: { id: version.reference.id },
      body: { schema_version: v, expected_revision: draft.revision },
    });
    if (restored.item_id !== draft.item_id || restored.source_yaml !== version.source_yaml)
      throw Error("Загружен другой материал. Проверьте версию.");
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
          <h1>{demo ? "Сценарий" : draft.name}</h1>
          {blackPill ? (
            <p>BlackPill STM32F411CEU6 · Виртуальный пример · Только локальный экспорт</p>
          ) : (
            <p>{demo ? draft.name : draft.visibility === "PRIVATE" ? "Личный" : "Материал"} · Черновик r{draft.revision}{dirty && " · Не сохранён"}</p>
          )}
        </div>
        <div className="actions">
          {demo ? <button disabled={busy} onClick={() => {
            setVisual(false);
            showBlackPill(!blackPill);
          }}>
            {blackPill ? "К черновику BluePill" : "Пример BlackPill"}
          </button> : <button disabled={busy} onClick={() => {
            if (!dirty || window.confirm("Уйти без сохранения изменений?")) back();
          }}>{draft.kind === "scenario" ? "К сценариям" : "К материалам"}</button>}
          {!blackPill && (
            <button disabled={blocked || !valid || dirty} onClick={() => run(publish)}>
              Опубликовать версию
            </button>
          )}
        </div>
      </div>
      <div className="actions draft-controls">
        <button aria-pressed={!visual} onClick={() => setVisual(false)}>YAML</button>
        {draft.kind === "rubric" && lab && (
          <button aria-pressed={visual} disabled={blocked} onClick={() => setVisual(true)}>Конструктор</button>
        )}
        {draft.kind === "scenario" && <button aria-pressed={visual} disabled={blocked} onClick={() => setVisual(true)}>Блоки</button>}
        {!demo && <>
          <button disabled={blocked || !dirty} onClick={() => run(async () => { await save(); })}>
            Сохранить черновик
          </button>
          <button className="primary" disabled={blocked} onClick={() => run(check)}>
            {dirty ? "Сохранить и проверить" : "Проверить"}
          </button>
        </>}
        {visual && <button onClick={() => download(text, filename)}>Экспорт YAML</button>}
      </div>
      {visual && !locked && <div inert={busy}>
        {message && <p role="status">{message}</p>}
        <Suspense fallback={<p>Загружаем редактор…</p>}>
          {draft.kind === "rubric" && lab
            ? <RubricEditor source={text} edit={edit} api={api} lab={lab} visibility={draft.visibility} />
            : <VisualEditor source={text} edit={edit} jump={line => {
              setVisual(false);
              requestAnimationFrame(() => locate(line));
            }} />}
        </Suspense>
      </div>}
      <div className={visual && !locked ? "visual-history" : "split"}>
        {(!visual || locked) && <section className="card code">
          <div className="between">
            <b>{filename}</b>
            <span>{blackPill ? "Демо" : draft.published ? "v" + draft.published.version : "Черновик"}</span>
          </div>
          <textarea
            ref={editor}
            aria-label={draft.kind === "scenario" ? "Сценарий YAML" : "Материал YAML"}
            spellCheck={false}
            value={text}
            readOnly={busy || (forbidden && !demo)}
            onChange={(e) => edit(e.target.value)}
          />
          <div className="actions">
            {!blackPill && <>
              {demo && <button className="primary" disabled={blocked} onClick={() => run(check)}>
                Сохранить и проверить
              </button>}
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
                    edit(await readYaml(source));
                    setMessage("Файл загружен в редактор. Сохраните его для проверки.");
                  });
                }}
              />
              <button disabled={blocked} onClick={() => file.current?.click()}>
                Импорт YAML
              </button>
            </>}
            <button onClick={() => download(text, filename)}>Экспорт YAML</button>
            {demo && <button disabled={busy} onClick={() => edit(blackPill ? normalizeYaml(f411Example) : demo.sample)}>
              Вернуть образец
            </button>}
          </div>
        </section>}
        {blackPill && visual && !locked ? null : blackPill ? (
          <aside className="card box">
            <h2>Управление PA1 через USART1</h2>
            <p>Откройте «Блоки», чтобы изменить шаги. Редактор проверяет структуру DSL 1.0.
              Для проверки совместимости в C4 используйте профиль blackpill_basic.yaml (PA1).</p>
            <p className="note">Физический стенд требует допуска инженера. Пример не отправляется
              на оборудование и не влияет на публикации в Moodle.</p>
            <p>Правки черновика BluePill сохраняются при переключении. До выхода из раздела
              выгрузите свои изменения через «Экспорт YAML».</p>
          </aside>
        ) : <aside className="card box">
          <h2>Проверка черновика</h2>
          {message && (!visual || locked) && (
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
              <button onClick={() => {
                setVisual(false);
                requestAnimationFrame(() => locate(d.line, d.column));
              }}>К месту ошибки</button>
            </div>
          ))}
          {forbidden && (
            <p role="alert">
              Запись недоступна. Можно сохранить локальный текст через «Экспорт YAML».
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
                  onClick={() => run(async () => setRemote(await readDraft(api, draft.item_id, draft.kind)))}
                >
                  Повторить загрузку
                </button>
              )}
            </>
          )}
          {valid && !blocked && (
            <label>
              {demo ? "Успешного тестового запуска нет. Публикация доступна без запуска."
                : "Публикация сохраняет неизменяемую версию материала. Стенд не запускается."}
              <input
                aria-label="Комментарий к публикации"
                placeholder="Комментарий к публикации"
                value={comment}
                onChange={(e) => setComment(e.target.value)}
              />
            </label>
          )}
          {demo && <><p>В деморежиме проверяется только образец первой лабораторной.</p>
          <button
            disabled={busy}
            onClick={() => edit(demo.sample.replace("pin: PA5", "pin: PA99"))}
          >
            Подставить неверный вывод
          </button></>}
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
                void run(async () => setVersion(await readVersion(api, draft.item_id, id, draft.kind)));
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
              <p>v{version.reference.version} · {new Date(version.published_at).toLocaleString("ru")}</p>
              <small>SHA-256 · {version.reference.sha256}</small>
              <p className="note">{version.comment || "Без комментария"}</p>
              <pre className="revision" tabIndex={0}>
                {version.source_yaml}
              </pre>
              {versions && (
                <Suspense fallback={<p>Готовим сравнение…</p>}>
                  <VersionComparison api={api} base={version} versions={versions}
                    draft={text} key={version.reference.id} />
                </Suspense>
              )}
              {eligible && (
                <div className="note">
                  <p>Доступ получат преподаватели исходной лаборатории проверки. Назначьте проверку заданию отдельно в Moodle.</p>
                  {linked ? (
                    <button disabled={blocked || dirty || listed === version.reference.id} onClick={() => run(publishMoodle)}>
                      {listed === version.reference.id ? "Добавлено в каталог" : "Показать в каталоге Moodle"}
                    </button>
                  ) : <p>Для доступа к каталогу подтвердите связь преподавателя с Moodle.</p>}
                </div>
              )}
              <button disabled={blocked || dirty} onClick={() => run(restore)}>
                Восстановить в черновик
              </button>
              {dirty && <p>Сохраните изменения перед восстановлением.</p>}
            </>
          )}
          {demo && <><hr />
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
          </div></>}
        </aside>}
      </div>
    </>
  );
}
