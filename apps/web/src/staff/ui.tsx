import { useEffect, useState } from "react";
import type { Schema, StaffClient } from "./client";

import pulse from "../../../../media/icons/pulse.svg";
import list from "../../../../media/icons/list.svg";
import chart from "../../../../media/icons/chart.svg";
import file from "../../../../media/icons/file.svg";
import code from "../../../../media/icons/code.svg";
import chip from "../../../../media/icons/chip.svg";
import lab from "../../../../media/icons/lab.svg";
import arrow from "../../../../media/icons/arrow.svg";
import right from "../../../../media/icons/right.svg";
import down from "../../../../media/icons/down.svg";
import up from "../../../../media/icons/up.svg";
import eye from "../../../../media/icons/eye.svg";
import search from "../../../../media/icons/search.svg";
import moon from "../../../../media/icons/moon.svg";
import clock from "../../../../media/icons/clock.svg";
import check from "../../../../media/icons/check.svg";
import cross from "../../../../media/icons/cross.svg";
import warn from "../../../../media/icons/warn.svg";
import exit from "../../../../media/icons/exit.svg";
import sync from "../../../../media/icons/sync.svg";
import cap from "../../../../media/icons/cap.svg";
import sun from "../../../../media/icons/sun.svg";

const icons = {
  pulse, list, chart, file, code, chip, lab, arrow, right, down, up,
  eye, search, moon, clock, check, cross, warn, exit, sync, cap, sun,
};
export type IconName = keyof typeof icons;

export function Icon({ name, size = 18 }: { name: IconName; size?: number }) {
  return (
    <span
      aria-hidden="true"
      className="ui-icon"
      style={{ width: size, height: size, maskImage: `url("${icons[name]}")` }}
    />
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
