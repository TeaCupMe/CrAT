import type { Schema, StaffClient } from "./client";

export type RecordView = {
  detail: Schema["StaffAttempt"];
  report?: Schema["StaffReport"];
};

function matches(a: Schema["GradeRevision"] | null | undefined, b: typeof a) {
  return a?.revision === b?.revision && a?.value === b?.value && a?.scale.maximum === b?.scale.maximum;
}

export async function readAttempt(
  api: StaffClient, row: Schema["AttemptRow"], signal: AbortSignal,
): Promise<RecordView> {
  const options = { path: { id: row.id }, signal };
  const detail = await api("getStaffAttempt", options);
  if (detail.attempt.id !== row.id || detail.check.id !== row.check_version_id ||
      detail.attempt.status !== row.status || !matches(detail.attempt.grade, row.grade))
    throw Error("Запись изменилась");
  if (!row.grade) return { detail };
  const report = await api("getStaffReport", options);
  if (report.attempt_id !== row.id || !matches(report.grade, row.grade))
    throw Error("Отчёт не соответствует редакции оценки");
  return { detail, report };
}
