import { useEffect, useState } from "react";
import type { Schema, StaffClient } from "./client";

const paths = {
  pulse: "M2 16h5V7h9v9h6",
  list: "M9 6h12M9 12h12M9 18h12M3 6h.5M3 12h.5M3 18h.5",
  chart: "M4 20V10m7 10V4m7 16v-7",
  file: "M6 3h8l5 5v13H6z M14 3v6h5M9 13h7M9 17h4",
  code: "M7 7l-5 5 5 5m10-10 5 5-5 5M14 3l-4 18",
  chip: "M5 5h14v14H5zM9 9h6v6H9zM9 2v3m6-3v3M9 19v3m6-3v3M2 9h3m-3 6h3m14-6h3m-3 6h3",
  lab: "M9 3h6m-5 0v6l-6 10q-1 2 2 2h12q3 0 2-2L14 9V3M7 14h10",
  arrow: "M5 12h14m-6-6 6 6-6 6",
  right: "M9 6l6 6-6 6",
  down: "M6 9l6 6 6-6",
  up: "M6 15l6-6 6 6",
  eye: "M2 12Q12-4 22 12Q12 28 2 12ZM15 12A3 3 0 1 1 9 12a3 3 0 1 1 6 0",
  search: "M17 10a7 7 0 1 1-14 0 7 7 0 0 1 14 0Zm-2 5 6 6",
  moon: "M21 13A9 9 0 0 1 11 3a9 9 0 1 0 10 10Z",
  clock: "M21 12a9 9 0 1 1-18 0 9 9 0 0 1 18 0ZM12 7v5l3 2",
  check: "M5 12l4 4L19 6",
  cross: "M6 6l12 12M6 18 18 6",
  warn: "M12 3 2 20h20ZM12 9v4m0 3v.5",
  exit: "M10 4H4v16h6m-1-8h12m-5-5 5 5-5 5",
  sync: "M20 10a8 8 0 0 0-14-3l-2 3m0-6v6h6m-6 4a8 8 0 0 0 14 3l2-3m0 6v-6h-6",
  cap: "M2 9l10-5 10 5-10 5zM6 12v5q6 5 12 0v-5m3-2v6",
  sun: "M17 12a5 5 0 1 1-10 0 5 5 0 0 1 10 0ZM12 2v2m0 16v2M2 12h2m16 0h2M5 5l1 1m12 12 1 1M5 19l1-1M18 6l1-1",
};
export type IconName = keyof typeof paths;
export function Icon({ name, size = 18 }: { name: IconName; size?: number }) {
  return (
    <svg
      aria-hidden="true"
      width={size}
      height={size}
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth="1.8"
      strokeLinecap="round"
      strokeLinejoin="round"
    >
      <path d={paths[name]} />
    </svg>
  );
}
export type Row = Schema["AttemptRow"];
export type Lab = Schema["Laboratory"];
export type ScreenProps = { api: StaffClient; lab: Lab };
export const status: Record<Row["status"], string> = {
  QUEUED: "В очереди",
  RUNNING: "На стенде",
  COMPLETED: "Проверено",
  TECHNICAL_ERROR: "Сбой стенда",
  RECEIVED: "Принято",
  VALIDATING: "Проверка файла",
  EVALUATING: "Оценивание",
  CONFIGURATION_ERROR: "Ошибка настройки",
  REJECTED: "Отклонено",
  INCONCLUSIVE: "Нужно решение",
};
export const title = "Управление GPIO через UART";
export const roles = { teacher: "Преподаватель", engineer: "Инженер", admin: "Администратор" };
export const key = () => crypto.randomUUID();
export const v = "1.0" as const;
export function initials(name: string) {
  return name
    .split(" ")
    .map((n) => n[0])
    .join("")
    .slice(0, 2);
}
export function Badge({ state }: { state: Row["status"] }) {
  return <span className={"badge " + state}>{status[state]}</span>;
}
export function useData<T>(load: () => Promise<T>, deps: unknown[]) {
  const [value, set] = useState<T>();
  const [error, fail] = useState("");
  useEffect(() => {
    let active = true;
    set(undefined);
    fail("");
    void load()
      .then((v) => {
        if (active) set(v);
      })
      .catch((e) => {
        if (active) fail(e.message);
      });
    return () => {
      active = false;
    };
  }, deps);
  return { value, error };
}
export function Notice({ error }: { error?: string }) {
  return (
    <p className="note" role="status">
      {error || "Загрузка…"}
    </p>
  );
}
export function Score({ grade }: { grade: Schema["GradeRevision"] }) {
  const value = Number(grade.value),
    max = Number(grade.scale.maximum);
  return (
    <div className="score">
      <svg width="102" height="102" viewBox="0 0 110 110" aria-hidden="true">
        <circle cx="55" cy="55" r="48" stroke="var(--line)" fill="none" strokeWidth="8" />
        <circle
          cx="55"
          cy="55"
          r="48"
          pathLength="100"
          stroke="currentColor"
          fill="none"
          strokeLinecap="round"
          strokeWidth="8"
          strokeDasharray={(value / max) * 100 + " 100"}
          transform="rotate(-90 55 55)"
        />
      </svg>
      <div>
        <b>{value}</b>
        <small>из {max}</small>
      </div>
    </div>
  );
}
