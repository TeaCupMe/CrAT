import { StaffError, type Schema, type StaffClient } from "./client";
import type { Source } from "./measurements";
import type { Lab } from "./ui";
import { canTest } from "./benchControl";

export type View = Schema["RetentionView"];
export const kinds: Record<Schema["RetentionKind"], string> = {
  firmware: "Файл прошивки", measurements: "Исходные измерения", diagnostics: "Диагностика",
};
export const holds: Record<Schema["RetentionReason"], string> = {
  protected: "Действует защита от очистки", in_progress: "Обработка ещё идёт",
  manual: "Оценка изменена вручную", dispute: "Есть нерешённый конфликт",
  delivery_pending: "Ожидается подтверждение Moodle", recalculating: "Выполняется перерасчёт",
  no_course_end: "Дата окончания курса не задана", not_final: "Результат пока не окончательный",
  unverified: "Данные не прошли проверку",
};

function authorize(lab: Lab, source: Source) {
  if (!(source.kind === "test" ? canTest(lab)
    : lab.permissions.includes("grade") && lab.permissions.includes("read_attempts")))
    throw Error("Нет доступа");
}

const timestamp = (value: string | null) => value === null || Number.isFinite(Date.parse(value));
function checked(lab: Lab, source: Source, value: View) {
  const trial = source.kind === "test";
  if (value.lab_id !== lab.id || value.schema_version !== "1.0" || value.test_id !== (trial ? source.id : null)
      || value.attempt_id !== (trial ? null : source.id) || !Number.isSafeInteger(value.revision) || value.revision < 1
      || ![value.protected, value.can_protect, value.enabled, value.can_recalculate].every((v) => typeof v === "boolean")
      || !value.artifacts.every((entry) => Object.hasOwn(kinds, entry.kind)
        && (entry.reason_code === null || Object.hasOwn(holds, entry.reason_code))
        && (!trial || entry.run_id === null || entry.run_id === source.id)
        && timestamp(entry.expires_at) && timestamp(entry.deleted_at))) throw Error("Некорректные сведения о хранении");
  return value;
}

export async function readRetention(api: StaffClient, lab: Lab, source: Source, signal: AbortSignal) {
  authorize(lab, source);
  const action = source.kind === "attempt" ? "getAttemptRetention" : "getTestRetention";
  const data = await api(action, { path: { id: source.id }, signal });
  signal.throwIfAborted();
  return checked(lab, source, data);
}

export function validReason(reason: string) {
  const text = reason.trim();
  return !!text && !text.includes("\0") && Array.from(text).length <= 1024;
}

export function protectFiles(api: StaffClient) {
  let previous: { fingerprint: string; key: string } | undefined;
  return async (lab: Lab, source: Source, current: View, reason: string, signal: AbortSignal) => {
    authorize(lab, source);
    if (!checked(lab, source, current).can_protect || !validReason(reason)) throw Error("Действие недоступно");
    const body: Schema["RetentionChange"] = {
      schema_version: "1.0", expected_revision: current.revision, protected: !current.protected, reason: reason.trim(),
    };
    const fingerprint = JSON.stringify([lab.id, source.kind, source.id, body]);
    const key = previous?.fingerprint === fingerprint ? previous.key : crypto.randomUUID();
    previous = { fingerprint, key };
    const action = source.kind === "attempt" ? "setAttemptRetention" : "setTestRetention";
    const data = await api(action, { path: { id: source.id }, key, body, signal });
    signal.throwIfAborted();
    checked(lab, source, data);
    if (data.protected !== body.protected || data.revision !== current.revision + 1) throw Error("Изменение не подтверждено");
    previous = undefined;
    return data;
  };
}

export function retentionError(error: unknown, kind: Source["kind"]) {
  if (error instanceof StaffError) {
    if (error.status === 401) return "Сеанс завершён. Войдите заново.";
    if (error.status === 403 || error.status === 404) return kind === "test"
      ? "Проверьте доступ к лаборатории и авторство запуска."
      : "Проверьте права преподавателя и обновите доступ через настройки задания Moodle.";
    if (error.status === 409) return "Условия хранения изменились. Перечитайте данные перед новым решением.";
    if (error.status === 422) return "Проверьте причину изменения защиты.";
  }
  return "Состояние защиты не подтверждено. Перечитайте данные о хранении.";
}
