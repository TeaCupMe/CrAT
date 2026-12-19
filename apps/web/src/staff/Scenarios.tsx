import { useEffect, useState } from "react";
import { DraftEditor } from "./Editor";
import { createDraftCommands, readScenario, readScenarios, readYaml, scenarioBody } from "./draftCommands";
import { Icon, Notice, type ScreenProps } from "./ui";
import type { Schema } from "./client";
import bluePill from "../../../../examples/scenarios/uart_gpio_control.yaml?raw";
import blackPill from "../../../../examples/scenarios/uart_gpio_control_f411.yaml?raw";
import baseline from "../../../../examples/scenarios/gpio_baseline.yaml?raw";
import events from "../../../../examples/scenarios/gpio_events.yaml?raw";
import loops from "../../../../examples/scenarios/loop_control.yaml?raw";
import "./scenarios.css";

export const templates = {
  "BluePill · UART и GPIO": bluePill,
  "BlackPill · UART и GPIO": blackPill,
  "Начальные уровни GPIO": baseline,
  "События GPIO": events,
  "Циклы и условия": loops,
  "Пустой черновик": "",
};
const labels = { PRIVATE: "Личный", LABORATORY: "Лаборатория", GLOBAL: "Общий" };

export default function Scenarios({ api, lab, exit }: ScreenProps & { exit: () => void }) {
  const [draft, open] = useState<Schema["ContentDraft"]>();
  const [cards, setCards] = useState<Schema["ContentCard"][]>();
  const [loadingError, failed] = useState("");
  const [error, fail] = useState("");
  const [busy, setBusy] = useState(false);
  const [reload, refresh] = useState(0);
  const [template, choose] = useState("BluePill · UART и GPIO");
  const [command] = useState(() => createDraftCommands(api));
  useEffect(() => {
    if (draft) return;
    const controller = new AbortController();
    const signal = AbortSignal.any([controller.signal, AbortSignal.timeout(15000)]);
    setCards(undefined);
    failed("");
    readScenarios(api, lab.id, signal).then((items) => {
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
      if (next.kind !== "scenario") throw Error("Получен другой тип материала.");
      open(next);
      setCards(undefined);
    } catch (e) {
      fail((e as Error).message);
    } finally {
      setBusy(false);
    }
  }

  if (draft) return (
    <DraftEditor initial={draft} api={api} back={() => open(undefined)} />
  );
  return (
    <>
      <div className="heading">
        <div>
          <h1>Сценарии</h1>
          <p>{lab.name}</p>
        </div>
        <button disabled={busy} onClick={exit}>К лабораториям</button>
      </div>
      {error && <p role="alert" className="note error">{error}</p>}
      <div className="split">
        <section className="card box library">
          <div className="between">
            <h2>Доступные сценарии</h2>
            <button disabled={busy} onClick={() => refresh(reload + 1)}><Icon name="sync" />Обновить</button>
          </div>
          {!cards ? <Notice error={loadingError} /> : !cards.length && <p>Создайте первый черновик из примера или файла.</p>}
          {cards?.map((card) => (
            <button key={card.item_id} disabled={busy} onClick={() => show(() => readScenario(api, card.item_id))}>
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
        <form className="card box creator" onSubmit={(event) => {
          event.preventDefault();
          const data = new FormData(event.currentTarget);
          void show(async () => {
            const file = data.get("file");
            const source = template === "file" && file instanceof File
              ? await readYaml(file) : templates[template as keyof typeof templates];
            const body = scenarioBody(String(data.get("name")), source,
              data.get("private") ? "PRIVATE" : "LABORATORY");
            return command("createContent", { path: { lab: lab.id }, body });
          });
        }}>
          <h2>Новый сценарий</h2>
          <label>Название
            <input required name="name" placeholder="Например, проверка USART1" disabled={busy} />
          </label>
          <label>Основа
            <select value={template} onChange={(event) => choose(event.target.value)} disabled={busy}>
              {Object.keys(templates).map((name) => <option key={name}>{name}</option>)}
              <option value="file">Импорт YAML из файла</option>
            </select>
          </label>
          {template === "file" && <label>Файл YAML
            <input type="file" accept=".yaml,.yml" required name="file" disabled={busy} />
          </label>}
          <label className="choice">
            <input type="checkbox" name="private" disabled={busy} />Виден только мне
          </label>
          <p>По умолчанию сценарий видят участники лаборатории. Публикация выполняется отдельно.</p>
          <button className="primary" type="submit" disabled={busy}>Создать черновик</button>
        </form>
      </div>
    </>
  );
}
