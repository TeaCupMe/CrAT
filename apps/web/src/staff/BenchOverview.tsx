import { Fragment, useState, type ReactNode } from "react";
import { health, states, type Bench, type Profile } from "./benchControl";
import { available, defaults, labels, overview, preference, profileLabel, type Filter, type Order, type View } from "./benchFilters";
import { Icon } from "./ui";

type Props = {
  initial?: string; items: Bench[]; profiles: Profile[]; actor: string; lab: string; locked: boolean;
  children: (bench: Bench) => ReactNode;
};

export function BenchState({ bench }: { bench: Bench }) {
  const color = bench.state === "READY" ? "COMPLETED"
    : ["OFFLINE", "FAULTED"].includes(bench.state) ? "TECHNICAL_ERROR"
    : bench.state === "BUSY" ? "RUNNING" : "QUEUED";
  return <span className={"badge " + color}>{states[bench.state]}</span>;
}

export function Instruments({ bench }: { bench: Bench }) {
  return <div className="instrument-tags">
    {bench.instruments.map((device) => (
      <span key={device.instrument} className={device.status === "AVAILABLE" ? "seen" : "absent"}>
        {device.instrument} · {health[device.status]}
      </span>
    ))}
    {!bench.instruments.length && <small>Нет сведений о приборах</small>}
  </div>;
}

const columns = Object.keys(labels) as Order[];

export default function BenchOverview({ initial, items, profiles, actor, lab, locked, children }: Props) {
  const [choice] = useState(() => preference(actor, lab));
  const [mode, select] = useState(choice.read);
  const [filter, update] = useState({ ...defaults, search: initial ?? "" });
  const [opened, expand] = useState(initial ?? "");
  const visible = overview(items, profiles, filter);

  function change(next: Partial<Filter>) {
    update({ ...filter, ...next });
  }
  function switchMode(view: View) {
    choice.save(view);
    select(view);
  }

  return <>
    <div className="bench-filters card box">
      <div className="heading">
        <span role="status">Показано · {visible.length} из {items.length}</span>
        <div className="actions">
          <button disabled={locked} aria-pressed={mode === "cards"} onClick={() => switchMode("cards")}>
            <Icon name="chip" />Карточки
          </button>
          <button disabled={locked} aria-pressed={mode === "table"} onClick={() => switchMode("table")}>
            <Icon name="list" />Таблица
          </button>
        </div>
      </div>
      <fieldset disabled={locked}>
        <label>Поиск оборудования
          <input value={filter.search} type="search" maxLength={200} placeholder="Стенд, профиль, прибор, драйвер или канал"
            onChange={(e) => change({ search: e.target.value })} />
        </label>
        <label>Состояние стенда
          <select value={filter.state} onChange={(e) => change({ state: e.target.value as Filter["state"] })}>
            <option value="">Все состояния</option>
            {Object.entries(states).map(([key, value]) => <option key={key} value={key}>{value}</option>)}
          </select>
        </label>
        <label>Состояние прибора
          <select value={filter.equipment} onChange={(e) => change({ equipment: e.target.value as Filter["equipment"] })}>
            <option value="">Все приборы</option>
            {Object.entries(health).map(([key, value]) => <option key={key} value={key}>{value}</option>)}
            <option value="unknown">Нет данных</option>
          </select>
        </label>
        <label>Сортировка
          <select value={filter.sort} onChange={(e) => change({ sort: e.target.value as Order })}>
            {columns.map((column) => <option key={column} value={column}>{labels[column]}</option>)}
          </select>
        </label>
        <button onClick={() => change({ desc: !filter.desc })}>
          <Icon name={filter.desc ? "down" : "up"} />{filter.desc ? "По убыванию" : "По возрастанию"}
        </button>
        <button onClick={() => update(defaults)}>Сбросить</button>
      </fieldset>
    </div>
    {!visible.length ? <p>{items.length ? "Стенды не найдены. Измените фильтры." : "Стендов пока нет."}</p>
      : mode === "cards" ? <div className="tiles">{visible.map(children)}</div>
      : <div className="bench-list card">
        <table aria-label="Стенды">
          <thead><tr>{columns.map((column) => <th key={column} scope="col"
            aria-sort={filter.sort === column ? (filter.desc ? "descending" : "ascending") : undefined}>
            <button disabled={locked} onClick={() => change({
              sort: column, desc: filter.sort === column ? !filter.desc : false,
            })}>
              {labels[column]}{filter.sort === column && <Icon name={filter.desc ? "down" : "up"} />}
            </button>
          </th>)}</tr></thead>
          <tbody>{visible.map((bench) => <Fragment key={bench.id}>
            <tr className="summary-row">
              <th scope="row"><button disabled={locked} aria-expanded={opened === bench.id} onClick={() =>
                expand(bench.id === opened ? "" : bench.id)}>
                <Icon name={opened === bench.id ? "up" : "down"} />{bench.name}
              </button></th>
              <td><BenchState bench={bench} /></td>
              <td>{profileLabel(bench, profiles)}</td>
              <td>{bench.instruments.length ? available(bench) + " / " + bench.instruments.length : "Нет данных"}</td>
              <td>{bench.last_seen ? new Date(bench.last_seen).toLocaleString("ru") : "Нет связи"}</td>
            </tr>
            {opened === bench.id && <tr><td colSpan={columns.length}>{children(bench)}</td></tr>}
          </Fragment>)}</tbody>
        </table>
      </div>}
  </>;
}
