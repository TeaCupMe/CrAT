import { useEffect, useState } from "react";
import { DraftEditor } from "./Editor";
import { createDraftCommands, readDraft, readMaterials, readYaml, draftBody } from "./draftCommands";
import { Icon, Notice, type ScreenProps } from "./ui";
import { assembleCheck, canUse, dependencies, editRight, examples, inputs, names, type Kind } from "./materials";
import type { Schema } from "./client";
import "./scenarios.css";

const labels = { PRIVATE: "Личный", LABORATORY: "Лаборатория", GLOBAL: "Общий" };
const kinds = Object.keys(names) as Kind[];
const defaults = (kind: Kind) => kind === "check" ? "assemble" : Object.keys(examples[kind])[0]!;

export default function Scenarios({ api, lab, exit }: ScreenProps & { exit: () => void }) {
  const [draft, open] = useState<Schema["ContentDraft"]>();
  const [cards, setCards] = useState<Schema["ContentCard"][]>();
  const [loadingError, failed] = useState("");
  const [error, fail] = useState("");
  const [busy, setBusy] = useState(false);
  const [reload, refresh] = useState(0);
  const [kind, setKind] = useState<Kind>("scenario");
  const [personal, setPersonal] = useState(false);
  const [template, choose] = useState(defaults("scenario"));
  const [command] = useState(() => createDraftCommands(api));
  const scope = personal ? "PRIVATE" : "LABORATORY";
  const visible = cards?.filter((card) => card.kind === kind);
  const editable = lab.permissions.includes(editRight[kind]);

  useEffect(() => {
    if (draft) return;
    const controller = new AbortController();
    const signal = AbortSignal.any([controller.signal, AbortSignal.timeout(15000)]);
    setCards(undefined);
    failed("");
    readMaterials(api, lab.id, signal).then((items) => {
      if (!controller.signal.aborted) setCards(items);
    }).catch(() => {
      if (!controller.signal.aborted) failed("Список недоступен. Проверьте сеанс и права в лаборатории.");
    });
    return () => controller.abort();
  }, [api, lab.id, draft, reload]);

  async function show(request: () => Promise<Schema["ContentDraft"]>) {
    setBusy(true);
    fail("");
    try {
      const next = await request();
      if (next.kind !== kind) throw Error("Получен другой тип материала.");
      open(next);
      setCards(undefined);
    } catch (e) {
      fail((e as Error).message);
    } finally {
      setBusy(false);
    }
  }

  async function create(data: FormData) {
    const file = data.get("file");
    const source = template === "assemble" ? await assembleCheck(api, cards ?? [], data, scope)
      : template === "file" && file instanceof File ? await readYaml(file)
      : template === "empty" ? "" : examples[kind][template];
    if (source === undefined) throw Error("Выберите основу материала.");
    const body = draftBody(kind, String(data.get("name")), source, scope);
    return command("createContent", { path: { lab: lab.id }, body });
  }

  if (draft) return <DraftEditor initial={draft} api={api} lab={lab} back={() => open(undefined)} />;
  return (
    <>
      <div className="heading">
        <div>
          <h1>Материалы</h1>
          <p>{lab.name}</p>
        </div>
        <button disabled={busy} onClick={exit}>К лабораториям</button>
      </div>
      <div className="actions draft-controls">
        {kinds.map((key) => (
          <button key={key} aria-pressed={kind === key} disabled={busy} onClick={() => {
            if (kind === key) return;
            setKind(key);
            choose(defaults(key));
            fail("");
          }}>{names[key]}</button>
        ))}
      </div>
      {error && <p role="alert" className="note error">{error}</p>}
      <div className="split">
        <section className="card box library">
          <div className="between">
            <h2>{names[kind]}</h2>
            <button disabled={busy} onClick={() => refresh(reload + 1)}><Icon name="sync" />Обновить</button>
          </div>
          {!visible ? <Notice error={loadingError} /> : !visible.length && <p>В этом разделе пока нет материалов.</p>}
          {visible?.map((card) => (
            <button key={card.item_id} disabled={busy} onClick={() => show(() => readDraft(api, card.item_id, card.kind))}>
              <Icon name="file" />
              <span>
                <strong>{card.name}</strong>
                <small>{labels[card.visibility]} · r{card.revision} · {new Date(card.updated_at).toLocaleString("ru")}</small>
                <small>{card.published ? "Опубликована v" + card.published.version : "Черновик"}{!card.editable && " · Только чтение"}</small>
              </span>
              <Icon name="right" />
            </button>
          ))}
        </section>
        {editable && <form className="card box creator" key={kind} onSubmit={(event) => {
          event.preventDefault();
          const data = new FormData(event.currentTarget);
          void show(() => create(data));
        }}>
          <h2>Новый черновик</h2>
          <label>Название
            <input required name="name" placeholder="Например, проверка USART1" disabled={busy} />
          </label>
          <label>Основа
            <select value={template} onChange={(event) => choose(event.target.value)} disabled={busy}>
              {kind === "check" && <option value="assemble">Из опубликованных материалов</option>}
              {Object.keys(examples[kind]).map((name) => <option key={name}>{name}</option>)}
              <option value="file">Импорт YAML из файла</option>
              <option value="empty">Пустой черновик</option>
            </select>
          </label>
          {template === "file" && <label>Файл YAML
            <input type="file" accept=".yaml,.yml" required name="file" disabled={busy} />
          </label>}
          <label className="choice">
            <input type="checkbox" checked={personal} onChange={(event) => setPersonal(event.target.checked)} disabled={busy} />Виден только мне
          </label>
          {template === "assemble" && <>
            <p>Выберите опубликованные версии. В общую проверку нельзя включить личные материалы.</p>
            {dependencies.map((input) => (
              <label key={input + scope}>{inputs[input]}
                <select name={input} required disabled={busy}>
                  <option value="">Выберите версию</option>
                  {cards?.filter((card) => card.kind === input && canUse(card, scope)).map((card) =>
                    <option key={card.item_id} value={card.published!.id}>
                      {card.name} · v{card.published!.version} · {labels[card.visibility]}
                    </option>
                  )}
                </select>
              </label>
            ))}
          </>}
          <p>{personal ? "Черновик и публикации доступны только вам." : "Материал увидят участники лаборатории."}
            {" "}Публикация выполняется отдельно.</p>
          <button className="primary" type="submit" disabled={busy}>Создать черновик</button>
        </form>}
      </div>
    </>
  );
}
