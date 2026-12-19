import { useEffect, useState } from "react";
import { readDiagram, type Route } from "./profileConnections";
import type { Schema } from "./client";
import type { Bench } from "./benchControl";
import type { ScreenProps } from "./ui";
import "./profileConnections.css";

type Diagram = Awaited<ReturnType<typeof readDiagram>>;
type Props = ScreenProps & {
  bench: Bench; selected: string; select: (name: string) => void;
  incidents?: (name: string) => void;
};

const direction = {
  input: "К целевой плате", output: "От целевой платы", both: "Двунаправленная линия",
};
const capabilities = {
  digital_input: "Цифровой вход", digital_output: "Цифровой выход", edge_detection: "Регистрация фронтов",
};
function Properties({ device }: { device: Schema["Device"] }) {
  return <>
    <p>{device.model} · <code>{device.driver}</code> · Приоритет {device.priority ?? 0}</p>
    {device.driver === "rpi_gpio" && <>
      <small>{device.capabilities.map((value) => capabilities[value]).join(" · ")}</small>
      <small>Простой · высокое сопротивление</small>
    </>}
    {device.driver === "usb_uart" && device.modes.map((mode, i) => (
      <small key={i}>{mode.baudrate} бод · {mode.data_bits} бит · {mode.parity} · стоп-биты {mode.stop_bits}</small>
    ))}
  </>;
}

function caption(line: Route) {
  return line.endpoint === line.pin ? line.pin : line.endpoint + " · " + line.pin;
}

export default function BenchDiagram({ api, lab, bench, selected, select, incidents }: Props) {
  const [diagram, show] = useState<Diagram>();
  const [failed, fail] = useState(false);
  const [pin, focus] = useState("");
  useEffect(() => {
    const controller = new AbortController();
    show(undefined);
    fail(false);
    const signal = AbortSignal.any([controller.signal, AbortSignal.timeout(15000)]);
    readDiagram(api, lab, bench, signal)
      .then((data) => { if (!controller.signal.aborted) show(data); })
      .catch(() => { if (!controller.signal.aborted) fail(true); });
    return () => controller.abort();
  }, [api, lab, bench]);

  if (failed) return <p role="alert">Схема недоступна. Проверьте права и обновите список стендов.</p>;
  if (!diagram) return <p role="status">Открываем версию профиля…</p>;
  const { profile, lines } = diagram;
  const device = Object.hasOwn(profile.instruments, selected) ? profile.instruments[selected] : undefined;
  const filter = (name: string) => { select(name); focus(""); };
  const visible = lines.filter((line) => selected ? line.name === selected : !pin || line.pin === pin);
  return <section className="connection-map" aria-label="Схема профиля">
    <h3>{profile.target.platform} · {profile.id} · v{bench.profile.version}</h3>
    <p>Логическая схема закреплённого профиля. Физическое подключение и готовность платы не проверены.</p>
    <label>Прибор в профиле
      <select value={device ? selected : ""} onChange={(e) => filter(e.target.value)}>
        <option value="">Все приборы</option>
        {Object.entries(profile.instruments).map(([name, item]) => (
          <option key={name} value={name}>{name} · {item.model}</option>
        ))}
      </select>
    </label>
    {(selected || pin) && <div className="actions">
      <button onClick={() => filter("")}>Все связи</button>
    </div>}
    <div className="wire-heading"><strong>Целевая плата</strong><strong>Прибор</strong></div>
    {visible.map((line, i) => (
      <div className="wire" key={i}>
        <button aria-pressed={pin === line.pin && !selected} onClick={() => {
          select("");
          focus(line.pin);
        }}>
          <code>{caption(line)}</code>
        </button>
        <div className={"wire-center " + line.direction}>
          <code>{line.signal}</code>
          <span aria-hidden="true" />
          <small>{direction[line.direction]}</small>
        </div>
        <button aria-pressed={selected === line.name} onClick={() => filter(line.name)}>
          <code>{line.name}</code>
          <code>{line.port}</code>
        </button>
      </div>
    ))}
    {!visible.length && <p>В этой версии профиля связи не описаны.</p>}
    {device && <>
      <h3>{selected}</h3>
      <Properties device={device} />
      {incidents && <button onClick={() => incidents(selected)}>Инциденты прибора</button>}
    </>}
    <small>Нажмите вывод или прибор для отбора его связей. Направления указаны относительно целевой платы.</small>
  </section>;
}
