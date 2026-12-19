import { StaffError, type Schema, type StaffClient } from "./client";

export type Member = Schema["Member"];
export type Role = Schema["Role"];
const allRoles: Role[] = ["teacher", "engineer", "admin"];
export const uuid = /^[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}$/i;

export function sameRoles(before: Role[], after: Role[]) {
  return before.length === after.length && before.every((role) => after.includes(role));
}

export function roleIssue(error: unknown) {
  if (error instanceof StaffError) {
    if (error.problem.code === "last_lab_admin")
      return "В лаборатории должен остаться администратор. Сначала назначьте другого сотрудника.";
    if (error.problem.code === "revision_conflict")
      return "Состав лаборатории изменился. Обновите список и проверьте текущие роли.";
    if (error.status === 404) return "Сотрудник или лаборатория недоступны. Проверьте UUID.";
    if (error.status === 422) return "Проверьте UUID, роли и основание изменения.";
  }
  return "Сервер не подтвердил изменение. Обновите список или повторите ту же команду.";
}

export function roleCommand(api: StaffClient, lab: Schema["Laboratory"]) {
  let pending: { fingerprint: string; key: string } | undefined;
  return async (id: string, before: Member | undefined, roles: Role[], reason: string, signal: AbortSignal) => {
    if (!lab.permissions.includes("manage_members") || !uuid.test(id) || !reason.trim() ||
        (before ? before.staff_id !== id || sameRoles(before.roles, roles) : !roles.length) ||
        new Set(roles).size !== roles.length || roles.some((role) => !allRoles.includes(role)))
      throw Error("Недопустимое изменение ролей.");
    const path = { id, lab: lab.id };
    const body = {
      schema_version: "1.0" as const, expected_revision: before?.revision ?? 0, roles, reason: reason.trim(),
    };
    const fingerprint = JSON.stringify([path, body]);
    if (pending?.fingerprint !== fingerprint) pending = { fingerprint, key: crypto.randomUUID() };
    const saved = await api("setMemberRoles", { path, body, key: pending.key, signal });
    if (saved.staff_id !== id || saved.revision !== body.expected_revision + 1 || !sameRoles(saved.roles, roles))
      throw Error("Ответ сервера относится к другому изменению.");
    pending = undefined;
    return saved;
  };
}
