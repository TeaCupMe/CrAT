import { useState } from "react";
import type { Schema } from "./client";
import { Icon, key, Notice, useData, v, type ScreenProps } from "./ui";

export { Editor } from "./Editor";

export function Benches({ api, lab }: ScreenProps) {
  const [tick, update] = useState(0);
  const [message, set] = useState("");
  const { value, error } = useData(
    () => api("listBenches", { path: { lab: lab.id } }),
    [lab.id, tick],
  );
  async function command(b: Schema["Bench"], action: Schema["BenchCommand"]["action"]) {
    try {
      await api("commandBench", {
        path: { id: b.id },
        key: key(),
        body: {
          schema_version: v,
          expected_revision: b.revision,
          action,
          reason: "Проверка оборудования в макете",
        },
      });
      update(tick + 1);
      set(
        action === "self_test"
          ? "Диагностика завершена. RDC2 не подключён."
          : "Состояние стенда обновлено.",
      );
    } catch (e) {
      set((e as Error).message);
    }
  }
  return (
    <>
      <div className="heading">
        <div>
          <h1>Стенды</h1>
          <p>{lab.name} · BluePill Basic</p>
        </div>
      </div>
      {message && (
        <p className="note" role="status">
          {message}
        </p>
      )}
      {!value ? (
        <Notice error={error} />
      ) : (
        <div className="tiles">
          {value.items.map((b) => (
            <section className="card box" key={b.id}>
              <div className="between">
                <h2>{b.name}</h2>
                <span
                  className={
                    "badge " +
                    (b.state === "READY"
                      ? "COMPLETED"
                      : b.state === "FAULTED"
                        ? "TECHNICAL_ERROR"
                        : "QUEUED")
                  }
                >
                  {b.state === "READY"
                    ? "Готов"
                    : b.state === "FAULTED"
                      ? "Неисправен"
                      : "Обслуживание"}
                </span>
              </div>
              <p>STM32F103C8T6 · Профиль v{b.profile.version}</p>
              {b.instruments.map((i) => (
                <div className="choice" key={i.instrument}>
                  <Icon name="chip" />
                  <b>{i.driver}</b>
                  <span className={i.status === "AVAILABLE" ? "sync" : "miss"}>
                    {i.status === "AVAILABLE"
                      ? "Доступен"
                      : i.status === "MISSING"
                        ? "Не подключён"
                        : "Ошибка"}
                  </span>
                </div>
              ))}
              <p className="note">{b.problem}</p>
              {lab.permissions.includes("manage_benches") && (
                <div className="actions">
                  <button
                    onClick={() => command(b, b.state === "MAINTENANCE" ? "resume" : "maintenance")}
                  >
                    {b.state === "MAINTENANCE" ? "Возобновить" : "На обслуживание"}
                  </button>
                  <button
                    disabled={b.state === "MAINTENANCE"}
                    onClick={() => command(b, "self_test")}
                  >
                    Самодиагностика
                  </button>
                </div>
              )}
            </section>
          ))}
        </div>
      )}
    </>
  );
}

export function Assignment({ api, lab, open }: { open: () => void } & ScreenProps) {
  const { value, error } = useData(
    () => api("listAssignments", { path: { lab: lab.id } }),
    [lab.id],
  );
  const card = value?.items[0];
  const [message, set] = useState("");
  const [policy, update] = useState<Schema["AssignmentCard"]>();
  const active = policy ?? card;
  if (!active) return <Notice error={error} />;
  const save = async (mode: string) => {
    try {
      const result = await api("setReportPolicy", {
        path: { id: active.id },
        key: key(),
        body: {
          schema_version: v,
          expected_revision: active.revision,
          mode: mode as Schema["ReportMode"],
          visible_details: [],
          visible_criteria: mode === "minimal" ? [] : ["0", "1", "2", "3", "4"],
        },
      });
      update(result);
      set("Видимость отчёта обновлена в макете.");
    } catch (e) {
      set((e as Error).message);
    }
  };
  return (
    <>
      <div className="heading">
        <h1>Задания</h1>
      </div>
      <section className="card box">
        <h2>{active.name}</h2>
        <p>
          {active.course} · Moodle · Версия проверки {active.check.version}
        </p>
        <hr />
        <label>
          Отчёт студента
          <select value={active.report_mode} onChange={(e) => save(e.target.value)}>
            <option value="educational">Критерии и пояснения</option>
            <option value="minimal">Только балл и комментарий</option>
          </select>
        </label>
        <p role="status">{message}</p>
        <p>Привязка к новой версии выполняется отдельно в настройках задания Moodle.</p>
        <button className="primary" onClick={open}>
          Открыть попытки <Icon name="arrow" />
        </button>
      </section>
    </>
  );
}
