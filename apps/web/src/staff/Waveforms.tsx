import { useMemo, useState } from "react";
import type { Fragment, Page, WindowNs } from "./measurements";
import { edgeTimes, searchBytes, serialText, type Display, type Uart } from "./traceMath";

type Props = {
  part: Fragment; page: Page; overlay?: Page; zoom: (bounds: WindowNs) => void;
};

function UartList({ events, select, start }: { events: Uart; select: (time: number) => void; start: number }) {
  const [format, display] = useState<Display>("HEX");
  const [query, filter] = useState("");
  const [direction, choose] = useState("");
  const [expected, expect] = useState("");
  const [limit, more] = useState(50);
  const matching = useMemo(() => searchBytes(events, query)
    ?.filter((e) => !direction || e.direction === direction), [events, direction, query]);
  const answer = useMemo(() => events.filter((e) => e.direction === "rx").map((e) => e.hex).join(""), [events]);
  const clean = expected.replace(/\s+/g, "").toLowerCase();
  return <div className="uart-inspector">
    <h3>Обмен по UART</h3>
    <div className="actions">
      {(["HEX", "ASCII", "Binary"] as const).map((name) => <button key={name}
        aria-pressed={format === name} onClick={() => display(name)}>{name}</button>)}
    </div>
    <div className="scope-fields">
      <label>Направление<select value={direction} onChange={(e) => choose(e.target.value)}>
        <option value="">Оба направления</option>
        <option value="tx">TX · К плате</option>
        <option value="rx">RX · От платы</option>
      </select></label>
      <label>Поиск HEX<input value={query} maxLength={512} placeholder="4F 4B" onChange={(e) => filter(e.target.value)} /></label>
      <label>Ожидаемый RX в окне, HEX<input value={expected} maxLength={1024} placeholder="4F 4B 0D 0A"
        onChange={(e) => expect(e.target.value)} /></label>
    </div>
    {clean && <p role="status">{!/^([0-9a-f]{2})+$/.test(clean) ? "Введите пары HEX."
      : clean === answer ? "Ответ совпадает." : "Ответ отличается."}</p>}
    {!matching ? <p role="alert">Для поиска введите пары HEX.</p> :
      !matching.length ? <p>Совпадений нет.</p> : <>
        <small>Выберите время события, чтобы установить курсор. Интервал отсчитывается от предыдущей строки.</small>
        <div className="scope-scroll">
          <table>
            <thead><tr><th>Время, нс</th><th>Δ, нс</th><th>Линия</th><th>{format}</th></tr></thead>
            <tbody>{matching.slice(0, limit).map((event, i) => <tr key={i}>
              <td><button onClick={() => select(event.at_ns)}>{event.at_ns - start}</button></td>
              <td>{i ? event.at_ns - matching[i - 1]!.at_ns : "—"}</td>
              <td>{event.direction.toUpperCase()}</td><td><code>{serialText(event.hex, format)}</code></td>
            </tr>)}</tbody>
          </table>
        </div>
        {limit < matching.length && <button onClick={() => more(limit + 50)}>Ещё события</button>}
      </>}
  </div>;
}

const limits: Record<string, string> = {
  stable_window: "Окно устойчивости", elapsed_ns: "Ожидание", up_to: "Порог ступени",
  full_at: "Полный балл", zero_at: "Ноль баллов",
};

function plot(channel: Page["channels"][number], x: (time: number) => number, y: number, end: number) {
  const level = (value: boolean) => value ? y : y + 34;
  let path = "M0 " + level(channel.initial);
  for (const edge of channel.edges) path += " H" + x(edge.at_ns) + " V" + level(edge.value);
  return path + " H" + x(end);
}

const width = 680;
export default function Waveforms({ part, page, overlay, zoom }: Props) {
  const [channels, reorder] = useState(() => page.channels.map((c) => c.name));
  const [hidden, hide] = useState<string[]>([]);
  const visible = channels.filter((name) => !hidden.includes(name));
  const [cursor, choose] = useState<"A" | "B">("A");
  const [positions, move] = useState({ A: page.start_ns, B: page.end_ns });
  const times = useMemo(() => edgeTimes(page, channels.filter((name) => !hidden.includes(name))), [channels, hidden, page]);
  const next = times.find((t) => t > positions[cursor]);
  const prior = times.filter((t) => t < positions[cursor]).at(-1);
  const place = (time: number, key = cursor) => {
    if (Number.isSafeInteger(time) && time >= page.start_ns && time <= page.end_ns) move({ ...positions, [key]: time });
  };
  const heading = page.channels.length ? "GPIO" : "UART";
  const lanes = page.channels.length ? visible : ["TX", "RX"];
  const height = 38 + lanes.length * 68;
  const span = page.end_ns - page.start_ns;
  const x = (time: number) => width * ((time - page.start_ns) / Math.max(span, 1));
  const relative = (time: number) => time - part.start_ns;
  const marks = useMemo(() => {
    // Dense UART samples share a pixel. Render at most one tick per pixel per lane.
    function sequence(data: Page) {
      const tx = new Set<number>(), rx = new Set<number>();
      for (const event of data.uart) {
        const px = Math.round(width * ((event.at_ns - data.start_ns) / Math.max(span, 1)));
        (event.direction === "tx" ? tx : rx).add(px);
      }
      return { TX: [...tx], RX: [...rx] };
    }
    return { first: sequence(page), second: overlay && sequence(overlay) };
  }, [page, span, overlay]);
  const both = positions.A !== positions.B;

  return <section className="traces">
    <h3>{heading} · время от начала фрагмента, нс</h3>
    {channels.length > 1 && channels.map((name, i) => <div className="actions" key={name}>
      <button aria-pressed={!hidden.includes(name)} onClick={() => hide(hidden.includes(name)
        ? hidden.filter((v) => v !== name) : [...hidden, name])}>{name}</button>
      <button disabled={!i} onClick={() => reorder([...channels.slice(0, i - 1), name, channels[i - 1]!, ...channels.slice(i + 1)])}>Выше</button>
      <button disabled={i + 1 === channels.length}
        onClick={() => reorder([...channels.slice(0, i), channels[i + 1]!, name, ...channels.slice(i + 2)])}>Ниже</button>
    </div>)}
    <div className="scope-scroll">
      <svg viewBox={`-70 0 ${width + 90} ${height}`} className="scope-plot" role="img"
        aria-label={heading + ", " + lanes.join(", ") + ", нс от " + relative(page.start_ns) + " до " + relative(page.end_ns)}
        onClick={(event) => {
          const matrix = event.currentTarget.getScreenCTM();
          if (matrix) {
            const point = new DOMPoint(event.clientX, event.clientY).matrixTransform(matrix.inverse());
            place(page.start_ns + Math.round(point.x / width * span));
          }
        }}>
        {part.limits.map((bound, i) => {
          const a = x(bound.origin_ns + (bound.min_ns ?? 0));
          const b = bound.max_ns === null ? width : x(bound.origin_ns + bound.max_ns);
          if (a > width || b < 0) return null;
          return <g key={i}>
            <rect className="scope-band" x={Math.max(0, a)} width={Math.min(width, b) - Math.max(0, a)} y={28} height={height - 28} />
            {[a, b].map((value, j) => value >= 0 && value <= width &&
              <line key={j} x1={value} x2={value} y1={28} y2={height} className="scope-limit" />)}
          </g>;
        })}
        {[0, 1, 2, 3, 4].map((i) => <g key={i}>
          <line x1={width * i / 4} x2={width * i / 4} y1={28} y2={height} className="scope-grid" />
          <text x={width * i / 4} y={17} textAnchor={i === 0 ? "start" : i === 4 ? "end" : "middle"}>
            {relative(page.start_ns) + Math.round(span * (i / 4))}
          </text>
        </g>)}
        {lanes.map((name, i) => {
          const y = 44 + i * 68;
          const channel = page.channels.find((c) => c.name === name);
          const other = overlay?.channels.find((c) => c.name === name);
          return <g key={name}>
            <text x={-8} y={y + 22} textAnchor="end">{name}</text>
            <path className="scope-grid" d={`M0 ${y} H${width} M0 ${y+34} H${width}`} />
            {channel ? <>
              <path className="signal" d={plot(channel, x, y, page.end_ns)} />
              {overlay && other && <path className="second" d={plot(other,
                (t) => x(page.start_ns + (t - overlay.start_ns)), y + 4, overlay.end_ns)} />}
            </> : <>
              {marks.first[name as "TX" | "RX"].map((p) => <line key={p} x1={p} x2={p} y1={y} y2={y + 30} className="signal" />)}
              {marks.second?.[name as "TX" | "RX"].map((p) => <line key={p} x1={p} x2={p} y1={y + 5} y2={y + 35} className="second" />)}
            </>}
          </g>;
        })}
        {(["A", "B"] as const).map((key) => <line key={key} x1={x(positions[key])} x2={x(positions[key])}
          y1={23} y2={height} className={"cursor-" + key} />)}
      </svg>
    </div>
    {overlay && <p>Пунктир показывает второй фрагмент. Начала записей совмещены.</p>}
    <small>Выберите курсор и точку на диаграмме. Вертикальные зелёные линии отмечают границы.</small>
    <div className="scope-fields">
      {(["A", "B"] as const).map((key) => <div className="scope-cursor" key={key}>
        <button className={"mark-" + key} aria-pressed={cursor === key} onClick={() => choose(key)}>Курсор {key}</button>
        <input type="number" aria-label={"Время " + key + ", нс"} min={relative(page.start_ns)} max={relative(page.end_ns)}
          value={relative(positions[key])} onChange={(e) => place(part.start_ns + e.target.valueAsNumber, key)} />
      </div>)}
    </div>
    <div className="actions">
      <strong>Δ {Math.abs(positions.B - positions.A)} нс</strong>
      <button disabled={prior === undefined} onClick={() => place(prior!)}>Назад</button>
      <button disabled={next === undefined} onClick={() => place(next!)}>{page.channels.length ? "Следующий фронт" : "Следующее событие"}</button>
      <button disabled={!both} onClick={() => zoom({ from_ns: Math.min(positions.A, positions.B), to_ns: Math.max(positions.A, positions.B) })}>Между курсорами</button>
    </div>
    {part.limits.map((bound, i) => <small key={i}>{limits[bound.quantity] ?? bound.quantity} · {bound.criterion_id || bound.metric_id} ·{" "}
      {bound.min_inclusive ? "[" : "("}{bound.min_ns ?? "−∞"} … {bound.max_ns ?? "+∞"}{bound.max_inclusive ? "]" : ")"}
      {" "}нс от {relative(bound.origin_ns)} нс</small>)}
    {!!page.uart.length && <UartList events={page.uart} start={part.start_ns} select={place} />}
  </section>;
}
