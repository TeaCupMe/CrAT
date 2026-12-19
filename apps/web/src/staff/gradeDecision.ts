import { StaffError, type Schema, type StaffClient } from "./client";

export type Conflict = Schema["GradeConflictView"];
export type Action = Schema["GradeResolution"]["action"];
type Grade = Schema["Grade"];
type Row = Schema["AttemptRow"];

const decimal = /^(0|[1-9][0-9]*)(?:\.([0-9]{1,5}))?$/;

function units(value: string) {
  const match = decimal.exec(value);
  if (!match) return;
  return BigInt(match[1]! + (match[2] ?? "").padEnd(5, "0"));
}

function equal(a: string, b: string) {
  return units(a) !== undefined && units(a) === units(b);
}

export function sameGrade(a?: Grade | null, b?: Grade | null) {
  return !!a && !!b && equal(a.value, b.value) && equal(a.scale.maximum, b.scale.maximum);
}

export function proposed(conflict: Conflict, action: Action, manual: string): Grade | undefined {
  const grade = action === "rescale_auto" ? conflict.automatic_proposal
    : action === "accept_moodle" ? conflict.observed
    : { scale: conflict.current_scale, value: manual.trim().replace(",", ".") };
  if (!grade || !equal(grade.scale.maximum, conflict.current_scale.maximum)) return;
  const amount = units(grade.value);
  if (amount === undefined || amount > units(conflict.current_scale.maximum)!) return;
  return grade;
}

export function approved(conflict: Conflict, action: Action, grade?: Grade, now = Date.now()) {
  return !!conflict.approval_expires_at && Date.parse(conflict.approval_expires_at) > now &&
    conflict.approved_action === action && sameGrade(conflict.approved_grade, grade);
}

export async function readConflict(api: StaffClient, row: Row, signal: AbortSignal) {
  if (!row.grade) throw Error("Нет оценки.");
  const data = await api("getGradeConflict", { path: { id: row.id }, signal });
  if (!sameGrade(data.current_grade, row.grade) || data.current_grade.revision !== row.grade.revision)
    throw Error("Редакция изменилась.");
  return data;
}

export async function resolveConflict(
  api: StaffClient, row: Row, original: Conflict, action: Action,
  manual: string, reason: string, signal: AbortSignal,
) {
  const grade = proposed(original, action, manual);
  const basis = reason.trim();
  if (!grade || !basis || basis.length > 1000 || basis.includes("\0") || !approved(original, action, grade))
    throw Error("Требуется подтверждение.");
  const fresh = await readConflict(api, row, signal);
  if (fresh.conflict_id !== original.conflict_id || !sameGrade(grade, proposed(fresh, action, manual)) ||
      !approved(fresh, action, grade)) throw Error("Одобрение изменилось.");
  signal.throwIfAborted();
  const resolved = await api("resolveGradeConflict", {
    path: { id: row.id }, signal, key: crypto.randomUUID(),
    body: {
      schema_version: "1.0", conflict_id: fresh.conflict_id, expected_revision: fresh.current_grade.revision,
      action, grade, reason: basis,
    },
  });
  if (!sameGrade(resolved, grade) || resolved.revision <= fresh.current_grade.revision)
    throw Error("Неожиданный результат.");
  return resolved;
}

export function explain(error: unknown) {
  if (error instanceof StaffError) {
    if (error.status === 409) return "Оценка или конфликт изменились. Обновите журнал.";
    if (error.status === 422) return "Проверьте основание, шкалу и значение оценки.";
    if (error.status === 403) return "Подтвердите действие и балл в Moodle заново.";
    if (error.status === 401 || error.status === 404)
      return "Конфликт недоступен. Обновите журнал и проверьте права в Moodle.";
  }
  return "Решение не подтверждено. Обновите журнал и проверьте историю оценок.";
}
