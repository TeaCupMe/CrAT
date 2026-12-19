import { modes } from "./evidence";
import type { RecordView } from "./journalData";
import type { Schema } from "./client";

const phase: Record<Schema["Run"]["status"], string> = {
  ASSIGNED: "Назначено", PREPARING: "Подготовка", FLASHING: "Прошивка",
  EXECUTING: "Испытание", UPLOADING: "Передача данных", FAILED: "Ошибка",
  EXPIRED: "Время истекло", CANCELLED: "Отменено", COMPLETED: "Данные приняты",
};

function Stamp({ value }: { value: string }) {
  return <time dateTime={value}>{new Date(value).toLocaleString("ru", { timeZoneName: "short" })}</time>;
}

export default function RunEvidence({ record, open }: { record: RecordView; open: () => void }) {
  const { evidence, detail, selected } = record;
  if (!evidence.runs.length) return <p>Запусков пока нет.</p>;
  return <section aria-label="Источники данных" className="run-evidence">
    {evidence.runs.map((item) => {
      const run = detail.runs.find((r) => r.id === item.run_id);
      const active = item === selected;
      return <div key={item.run_id} className={active ? "selected-run" : ""}>
        <strong>{modes[item.mode]}{run && <> · Запуск №{run.number} · {phase[run.status]}</>}</strong>
        {run && <small>Назначен <Stamp value={run.assigned_at} /></small>}
        {item.accepted_at && <small>Квитанция получена <Stamp value={item.accepted_at} /></small>}
        {active && <p>{record.report ? "Измерения этого запуска использованы в отчёте."
          : "Последний принятый комплект. Оценки пока нет."}</p>}
        {active && item.mode === "physical" && <p>Время UART указано по часам Raspberry Pi.
          У каждого блока RX одна метка чтения. Точность времени на линии не подтверждена.</p>}
        <details>
          <summary>Реквизиты запуска</summary>
          <small>Запуск · {item.run_id}</small>
          {run && <small>Стенд · {run.bench_id}</small>}
          {item.runner_version && <small>Версия раннера · {item.runner_version}</small>}
          {item.profile && <><small>Профиль v{item.profile.version} · {item.profile.id}</small>
            <small>SHA-256 профиля · {item.profile.sha256}</small></>}
          {item.manifest_sha256 && <small>SHA-256 манифеста · {item.manifest_sha256}</small>}
        </details>
        {active && <button onClick={open}>Все измерения</button>}
      </div>;
    })}
  </section>;
}
