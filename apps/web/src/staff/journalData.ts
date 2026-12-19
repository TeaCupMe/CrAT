import { StaffError, type Schema, type StaffClient } from "./client";
import { matchEvidence, type Evidence } from "./evidence";

export type RecordView = {
  detail: Schema["StaffAttempt"];
  report?: Schema["StaffReport"];
  evidence: Schema["AttemptEvidence"];
  selected?: Evidence;
};

export function journalReader(api: StaffClient, denied: () => void): StaffClient {
  return async (action, input) => {
    try {
      return await api(action, input);
    } catch (error) {
      if (!input.signal?.aborted && error instanceof StaffError &&
          [401, 403, 404].includes(error.status) &&
          ["getStaffAttempt", "getStaffReport", "getAttemptEvidence", "getAttemptMeasurements",
            "getMeasurementFragment", "getAttemptRetention", "getRunBudget"].includes(action))
        denied();
      throw error;
    }
  };
}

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
  const report = row.grade ? await api("getStaffReport", options) : undefined;
  if (row.grade && (report?.attempt_id !== row.id || !matches(report.grade, row.grade)))
    throw Error("Отчёт не соответствует редакции оценки");
  const evidence = await api("getAttemptEvidence", options);
  signal.throwIfAborted();
  return { detail, report, evidence, selected: matchEvidence(detail, evidence, report) };
}

export async function resolveGrade(api: StaffClient, row: Schema["AttemptRow"], value: string, reason: string) {
  if (!row.grade || !reason.trim() || !/^(0|[1-9][0-9]*)(\.[0-9]{1,5})?$/.test(value))
    throw Error("Укажите балл и причину решения");
  return api("setManualGrade", {
    key: crypto.randomUUID(), signal: AbortSignal.timeout(15000), path: { id: row.id },
    body: {
      schema_version: "1.0", expected_revision: row.grade.revision,
      value, scale: row.grade.scale, reason: reason.trim(),
    },
  });
}
