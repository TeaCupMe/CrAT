import type { Schema } from "./client";

type Record = Schema["AttemptEvidence"];
export type Evidence = Schema["EvidenceRun"];

export const modes = {
  physical: "Физический стенд",
  virtual: "Виртуальный стенд",
  demo: "Демонстрация · симуляция",
} as const;

const uuid = (s: string) => typeof s === "string" && /^[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}$/i.test(s);
const digest = (s: string | null) => typeof s === "string" && /^[a-f0-9]{64}$/.test(s);

function check(ok: unknown): asserts ok {
  if (!ok) throw Error("Сведения о запуске не соответствуют сдаче.");
}

export function selectEvidence(id: string, data: Record) {
  check(data.schema_version === "1.0" && data.attempt_id === id);
  check(new Set(data.runs.map((run) => run.run_id)).size === data.runs.length);
  for (const run of data.runs) {
    check(uuid(run.run_id) && Object.hasOwn(modes, run.mode));
    check(run.runner_version === null || typeof run.runner_version === "string");
    if (run.mode === "demo") {
      check(run.profile === null && run.accepted_at === null && run.manifest_sha256 === null &&
        run.runner_version === null && data.run_id === run.run_id);
    } else {
      check(run.profile && uuid(run.profile.id) && digest(run.profile.sha256) &&
        Number.isSafeInteger(run.profile.version) && run.profile.version > 0);
      check(run.accepted_at === null ? run.manifest_sha256 === null :
        typeof run.accepted_at === "string" && Number.isFinite(Date.parse(run.accepted_at)) && digest(run.manifest_sha256));
    }
  }
  if (data.run_id === null) {
    check(data.evaluation_id === null);
    return;
  }
  const active = data.runs.find((run) => run.run_id === data.run_id);
  check(active && (active.mode === "demo" || active.accepted_at));
  check(data.evaluation_id === null ? active.mode === "physical" : uuid(data.evaluation_id));
  return active;
}

export function matchEvidence(
  detail: Schema["StaffAttempt"], data: Record, report?: Schema["StaffReport"],
) {
  const selected = selectEvidence(detail.attempt.id, data);
  const assigned = data.runs.filter((run) => run.mode !== "demo");
  check(assigned.length === detail.runs.length);
  for (const run of detail.runs) {
    const match = assigned.find((item) => item.run_id === run.id);
    check(match && run.origin.type === "STUDENT" && run.origin.attempt_id === detail.attempt.id);
    check((run.status === "COMPLETED") === !!match.accepted_at);
  }
  check((report?.evaluation_id ?? null) === data.evaluation_id);
  if (report) check(report.run_id === selected?.run_id);
  return selected;
}
