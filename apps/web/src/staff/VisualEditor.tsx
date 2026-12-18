import { isSeq } from "yaml";
import { useMemo, useState } from "react";
import { appendBlock, changeBlock, choices, parseSource, replaceField, type Block, type Group } from "./visualModel";
import { Icon } from "./ui";
import "./visual.css";

type Props = { source: string; edit: (s: string) => void; jump: (line: number) => void };
const labels: Record<string, string> = {
  "uart.flush": "Очистить буфер", "uart.send": "Передать данные",
  "uart.receive.start": "Начать приём", "uart.receive.wait": "Дождаться ответа",
  "gpio.capture.start": "Начать захват", "gpio.capture.stop": "Остановить захват",
  "gpio.read": "Прочитать уровень", "gpio.write": "Задать уровень",
  wait_until: "Ждать до события", delay: "Пауза", call: "Вызвать последовательность",
  repeat: "Повтор", if: "Условие", log: "Записать в журнал", reset: "Сброс",
};
function keyOf(b: Block | Group) { return JSON.stringify(b.path); }
function all(g: Group): Block[] {
  return g.blocks.flatMap(b => [b, ...b.children.flatMap(all)]);
}

function Flow({ group, active, select, add }: {
  group: Group; active?: Block; select: (b: Block) => void;
  add: (g: Group, k: keyof typeof choices) => void;
}) {
  return <div className="flow-list">
    {group.blocks.map((b, i) => <div className="flow-node" key={keyOf(b)}>
      <button aria-pressed={b === active} onClick={() => select(b)}>
        <span className="flow-number">{String(i + 1).padStart(2, "0")}</span>
        <span>
          <b>{labels[b.op] ?? b.op}</b>
          <code>{b.op}</code>
        </span>
        <small>{b.fields.filter(f => f.key !== "id").map(f => String(f.value)).join(" · ")}</small>
      </button>
      {b.children.map(child => <div key={keyOf(child)} className="flow-branch">
        <strong>{child.title}</strong>
        <Flow group={child} active={active} select={select} add={add} />
      </div>)}
    </div>)}
    <select aria-label={"Добавить шаг · " + group.title} value="" onChange={e => add(group, e.target.value as keyof typeof choices)}>
      <option value="" disabled>＋ Добавить шаг</option>
      {Object.keys(choices).map(k => <option key={k}>{k}</option>)}
    </select>
  </div>;
}

export default function VisualEditor({ source, edit, jump }: Props) {
  const result = useMemo(() => {
    try { return parseSource(source); }
    catch (e) { return { error: (e as Error).message }; }
  }, [source]);
  const [index, setIndex] = useState(0);
  const [selected, choose] = useState("");
  const [previous, remember] = useState<string[]>([]);
  const [redo, storeRedo] = useState<string[]>([]);
  const [notice, notify] = useState("");
  const [problem, fail] = useState("");
  if ("error" in result) return <div className="card box">
    <h2>Исправьте YAML для открытия блоков</h2>
    <pre role="alert" className="note error">{result.error}</pre>
    <button onClick={() => jump(1)}>Открыть YAML</button>
  </div>;
  const group = result.groups[index] ?? result.groups[0];
  if (!group) return <p>Добавьте шаги в YAML.</p>;
  const active = all(group).find(b => keyOf(b) === selected) ?? group.blocks[0];
  function select(b?: Block) {
    choose(b ? keyOf(b) : "");
    fail(""); notify("");
  }
  function commit(next: string) {
    if (next !== source) {
      remember([...previous.slice(-19), source]);
      storeRedo([]);
      edit(next);
    }
    notify("Черновик обновлён"); fail("");
  }
  const position = Number(active?.path.at(-1));
  const siblings = active ? result.doc.getIn(active.path.slice(0, -1)) : null;
  const count = isSeq(siblings) ? siblings.items.length : 0;
  function change(action: -1 | 1 | keyof typeof choices) {
    if (!active) return;
    try {
      commit(changeBlock(source, active, action));
      const next = position + (typeof action === "number" ? action : 0);
      choose(JSON.stringify([...active.path.slice(0, -1), next]));
    } catch (error) { fail((error as Error).message); }
  }
  return <div className="visual-editor">
    <section className="card flow-sections">
      <h2>Этапы</h2>
      {result.groups.map((g, i) => <button key={keyOf(g)} aria-pressed={g === group}
          onClick={() => { setIndex(i); select(); }}>
        <span>{g.title.split(" · ")[0]}<small>{g.title.split(" · ").at(-1)}</small></span>
        <b>{g.blocks.length}</b>
      </button>)}
    </section>
    <section className="card flow-canvas">
      <div className="between">
        <h2>{group.title}</h2>
        <div className="actions">
          <button disabled={!previous.length} onClick={() => {
            storeRedo([...redo, source]);
            edit(previous.at(-1)!); remember(previous.slice(0,-1)); select();
          }}>Отменить</button>
          <button disabled={!redo.length} onClick={() => {
            remember([...previous, source]);
            edit(redo.at(-1)!); storeRedo(redo.slice(0,-1)); select();
          }}>Вернуть</button>
        </div>
      </div>
      <Flow group={group} active={active} select={select} add={(g, k) => {
        try {
          commit(appendBlock(source, g, k));
          choose(JSON.stringify([...g.path, g.blocks.length]));
        } catch (e) { fail((e as Error).message); }
      }} />
    </section>
    <section className="card flow-settings">
      <h2>Параметры шага</h2>
      {active && <>
        <button onClick={() => jump(active.line)}><Icon name="code" /> YAML · строка {active.line}</button>
        <div className="actions">
          <button disabled={position === 0} onClick={() => change(-1)}>↑ Выше</button>
          <button disabled={position + 1 >= count} onClick={() => change(1)}>↓ Ниже</button>
          <select aria-label="Вставить перед шагом" value=""
            onChange={e => change(e.target.value as keyof typeof choices)}>
            <option value="" disabled>＋ Вставить перед</option>
            {Object.keys(choices).map(k => <option key={k}>{k}</option>)}
          </select>
        </div>
        <form key={keyOf(active) + JSON.stringify(active.fields)} onSubmit={e => {
          e.preventDefault();
          const data = new FormData(e.currentTarget);
          try {
            let next = source;
            for (const f of active.fields.slice().reverse()) {
              const raw = String(data.get(String(f.start)));
              const v = typeof f.value === "string" && !f.multilinePath ? JSON.parse('"' + raw + '"') : raw;
              next = replaceField(next, f, v);
            }
            commit(next);
          } catch (error) { fail((error as Error).message); }
        }}>
          {active.fields.map(f => <label key={f.start}>
            {f.key.startsWith(active.op + ".") ? f.key.slice(active.op.length + 1) : f.key}
            {f.multilinePath ? (
              <textarea name={String(f.start)} rows={5} defaultValue={String(f.value)} />
            ) : (
              <input name={String(f.start)} defaultValue={typeof f.value === "string" ? JSON.stringify(f.value).slice(1,-1) : String(f.value)} />
            )}
          </label>)}
          {active.fields.length > 0 && <button type="submit" className="primary">Применить</button>}
        </form>
      </>}
      <p role="status">{problem ? "" : notice}</p>
      {problem && <p role="alert" className="note error">{problem}</p>}
      <small>В однострочном поле перенос задаётся через \n, в многострочном — клавишей Enter. Состав этапов меняется в YAML. Здесь проверяется структура DSL 1.0.</small>
    </section>
  </div>;
}
