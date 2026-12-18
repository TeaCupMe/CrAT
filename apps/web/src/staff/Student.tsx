import { useState } from "react";
import type { Schema } from "./client";
import { Badge, Icon, Score, title, v } from "./ui";

// Public Moodle projection only. No staff report, logs or hidden criterion names.
const result: Schema["LmsAttempt"] = {
  schema_version: v,
  id: "b0000000-0000-4000-8000-000000000020",
  address: {
    assignment_id: "42",
    course_id: "7",
    student_id: "19",
    external_attempt_id: "106",
    attempt_number: 1,
  },
  check_version_id: "b0000000-0000-4000-8000-000000000012",
  status: "COMPLETED",
  grade: { value: "85.00", scale: { maximum: "100" }, revision: 1 },
  feedback: "Проверьте обработку неизвестных команд UART.",
};
const publicReport: Schema["StudentReport"] = {
  schema_version: v,
  attempt_id: result.id,
  revision: 1,
  mode: "educational",
  criteria: [
    "Инициализация",
    "Переключение PA5",
    "Подтверждение команд",
    "Повторные команды",
    "Состояние выхода",
  ].map((name, i) => {
    const maximum = String([10, 30, 15, 15, 15][i]);
    return { name, earned: maximum, maximum };
  }),
};
const stages = [
  "Сдача",
  "Очередь",
  "Испытание",
  "Результат",
  "Сбой стенда",
  "Ограниченный отчёт",
] as const;
export function Student({ exit, limited }: { exit: () => void; limited: boolean }) {
  const [step, set] = useState<number>(3);
  const [file, choose] = useState("main.bin");
  return (
    <main className="student">
      <div className="between">
        <span className="brand">
          <Icon name="cap" size={26} /> Moodle
        </span>
        <button onClick={exit}>
          В панель CrAT <Icon name="arrow" />
        </button>
      </div>
      <div className="heading">
        <div>
          <small>Микроконтроллеры / Лабораторная №1</small>
          <h1>{title}</h1>
        </div>
      </div>
      <div className="card box">
        <div className="between">
          <h2>Попытка №{result.address.attempt_number + 1}</h2>
          {step !== 0 && (
            <Badge
              state={
                step === 1
                  ? "QUEUED"
                  : step === 2
                    ? "RUNNING"
                    : step === 4
                      ? "TECHNICAL_ERROR"
                      : "COMPLETED"
              }
            />
          )}
        </div>
        {step === 0 ? (
          <>
            <p>
              Выберите прошивку в формате .bin. В макете используется только имя файла, содержимое
              остаётся на устройстве.
            </p>
            <input
              aria-label="Прошивка"
              type="file"
              accept=".bin"
              onChange={(e) => choose(e.target.files?.[0]?.name ?? "main.bin")}
            />
            <p>Выбрано · {file}</p>
            <button
              disabled={!file.toLowerCase().endsWith(".bin")}
              className="primary"
              onClick={() => set(1)}
            >
              Сдать работу
            </button>
          </>
        ) : step === 1 ? (
          <>
            <p>
              {file} · Работа принята. Проверка начнётся, когда освободится стенд. Повторно
              отправлять файл не нужно.
            </p>
            <button onClick={() => set(2)}>
              Показать испытание <Icon name="arrow" />
            </button>
          </>
        ) : step === 2 ? (
          <>
            <p>Тест 2 из 5 · Переключение PA5</p>
            <progress max="5" value="2" />
            <div className="actions">
              <button className="primary" onClick={() => set(3)}>
                Показать результат
              </button>
              <button onClick={() => set(4)}>Показать сбой</button>
            </div>
          </>
        ) : step === 4 ? (
          <>
            <p className="note error">
              Испытание прервано из-за неисправности стенда. Балл не выставлен. Преподаватель может
              назначить повторную проверку.
            </p>
            <button onClick={() => set(1)}>Показать повторную проверку</button>
          </>
        ) : (
          <>
            {result.grade && (
              <div className="summary">
                <Score grade={result.grade} />
                <div>
                  <b>Комментарий преподавателя</b>
                  <p>{result.feedback}</p>
                </div>
              </div>
            )}
            {step === 5 || limited ? (
              <p className="note">По настройкам задания доступны только оценка и комментарий.</p>
            ) : (
              <>
                <h3>Открытые критерии</h3>
                {publicReport.criteria?.map((c) => (
                  <div className="choice" key={c.name}>
                    <b>{c.name}</b>
                    <strong>
                      {c.earned} / {c.maximum}
                    </strong>
                  </div>
                ))}
                <small>Здесь показаны только разрешённые преподавателем критерии.</small>
              </>
            )}
          </>
        )}
      </div>
      <h3>Состояния макета</h3>
      <div className="actions">
        {stages.map((label, i) => (
          <button key={label} aria-pressed={step === i} onClick={() => set(i)}>
            {label}
          </button>
        ))}
      </div>
    </main>
  );
}
