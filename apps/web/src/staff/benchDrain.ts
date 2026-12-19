import type { Schema, StaffClient } from "./client";
import type { Lab } from "./ui";
import { mayManage, type Bench } from "./benchControl";

export type ActiveRun = Schema["QueueEntry"];

export function canDrain(lab: Lab, bench: Bench, run: ActiveRun) {
  return mayManage(lab) && lab.roles.includes("admin") && bench.state === "BUSY"
    && run.state === "ACTIVE" && run.bench_id === bench.id && !!run.id;
}

export function validReason(reason: string) {
  const value = reason.trim();
  return !!value && !value.includes("\0") && Array.from(value).length <= 1024;
}

export function prepareDrain(api: StaffClient) {
  let previous: { fingerprint: string; key: string } | undefined;
  return async (lab: Lab, bench: Bench, run: ActiveRun, reason: string, signal: AbortSignal) => {
    if (!canDrain(lab, bench, run) || !validReason(reason)) throw Error("Действие недоступно");
    const body: Schema["BenchDrain"] = {
      schema_version: "1.0", expected_revision: bench.revision, run_id: run.id, reason: reason.trim(),
    };
    const fingerprint = JSON.stringify([lab.id, bench.id, body]);
    const key = previous?.fingerprint === fingerprint ? previous.key : crypto.randomUUID();
    previous = { fingerprint, key };
    const operation = await api("scheduleMaintenance", { path: { id: bench.id }, body, key, signal });
    signal.throwIfAborted();
    if (!operation.id) throw Error("Операция не подтверждена");
    previous = undefined;
    return operation;
  };
}
