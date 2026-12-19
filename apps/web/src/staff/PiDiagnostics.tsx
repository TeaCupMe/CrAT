import { useRef, useState } from "react";
import { readPiReport } from "./piReport";

type Projection = Awaited<ReturnType<typeof readPiReport>>;

export default function PiDiagnostics() {
  const [report, show] = useState<Projection>();
  const [error, fail] = useState(false);
  const [loading, wait] = useState(false);
  const picker = useRef<HTMLInputElement>(null);
  const sequence = useRef(0);
  function clear() {
    sequence.current++;
    wait(false);
    show(undefined);
    fail(false);
  }
  async function open(file: File) {
    clear();
    const current = sequence.current;
    wait(true);
    try {
      const value = await readPiReport(file);
      if (current === sequence.current) show(value);
    } catch {
      if (current === sequence.current) fail(true);
    } finally {
      if (current === sequence.current) wait(false);
    }
  }
  return <details className="pi-report card box" onToggle={(e) => { if (!e.currentTarget.open) clear(); }}>
    <summary>Локальная диагностика Raspberry Pi</summary>
    <p>Источник — файл с вашего компьютера. Браузер читает его локально и не отправляет на сервер.
      Отчёт не меняет состояние стенда. Целевая плата не проверена. Для допуска нужен инженер.</p>
    <p>Выберите вывод <code>crat-runner diagnose-pi</code> в формате <code>crat.runner.pi-diagnostics/1</code> до 1 МиБ.</p>
    <input type="file" aria-label="Файл диагностики Raspberry Pi" hidden ref={picker} accept="application/json,.json"
      onChange={(event) => {
        const file = event.currentTarget.files?.[0];
        event.currentTarget.value = "";
        if (file) void open(file);
      }} />
    <div className="actions">
      <button onClick={() => picker.current?.click()}>Выбрать JSON</button>
      {(report || error || loading) && <button onClick={clear}>Очистить</button>}
    </div>
    {loading && <p role="status">Читаем отчёт на этом устройстве…</p>}
    {error && <p role="alert">Не удалось разобрать отчёт. Проверьте формат, размер и кодировку UTF-8.</p>}
    {report && <>
      <h3 role="status">{report.ok ? "По данным файла выбранные проверки пройдены" : "Проверки выявили проблемы"}</h3>
      {report.host.length > 0 && <p>{report.host.join(" · ")}</p>}
      {report.matched !== undefined && <p>{report.matched
        ? "Снимок соответствует карте и профилю." : "Снимок не соответствует карте или профилю."}</p>}
      <p>{report.verification}</p>
      {report.problems.length > 0 && <ul>{report.problems.map((item) => <li key={item}>{item}</li>)}</ul>}
      {report.warnings.length > 0 && <p>Предупреждения · {report.warnings.join(" ")}</p>}
      <div className="pi-instruments">
        {report.instruments.map((device) => <div key={device.name}>
          <strong>{device.name} · {device.candidate ? "Кандидат" : "Исключён"}</strong>
          <small>{device.channels.join(" · ")}</small>
          {device.issues.length > 0 && <p>{device.issues.join(" ")}</p>}
        </div>)}
      </div>
      {report.libraries.length > 0 && <>
        <h3>Зависимости</h3>
        {report.libraries.map((item) => <div key={item.name}><code>{item.name}</code> · {item.status}</div>)}
      </>}
    </>}
  </details>;
}
