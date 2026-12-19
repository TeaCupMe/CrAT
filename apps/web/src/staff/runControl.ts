import { StaffError, type Schema, type StaffClient } from "./client";
import { localDemo, mayManage, readOperation, type Bench } from "./benchControl";
import type { Lab, Row } from "./ui";

type Budget = Schema["RunBudget"];
type Counter = Schema["BenchHealth"];
const count = (n: number) => Number.isSafeInteger(n) && n >= 0;

export async function readHealth(api: StaffClient, lab: Lab, bench: Bench, signal: AbortSignal) {
  if (!mayManage(lab)) throw Error("Недостаточно прав");
  const data = await api("getBenchHealth", { path: { id: bench.id }, signal });
  signal.throwIfAborted();
  const names = data.instruments.map((item) => item.instrument);
  if (data.bench_id !== bench.id || !count(data.failure_limit) || !data.failure_limit ||
      new Set(names).size !== names.length || ![data, ...data.instruments].every((item) =>
        count(item.failures) && typeof item.quarantined === "boolean" &&
        (item.last_failure === null || (item.last_failure.code.trim() && Number.isFinite(Date.parse(item.last_failure.at))))))
    throw Error("Ответ не соответствует стенду");
  return data;
}

export function instrumentRows(bench: Bench, health?: Counter) {
  // Keep the last heartbeat and the persistent failure counters independent.
  // A missing channel can disappear from the latest heartbeat altogether.
  const devices = new Map(bench.instruments.map((device) => [device.instrument, device]));
  const counters = new Map(health?.instruments.map((counter) => [counter.instrument, counter]));
  return [...new Set([...devices.keys(), ...counters.keys()])].map((name) =>
    ({ name, device: devices.get(name), counter: counters.get(name) }));
}

export function mayReadBudget(lab: Lab) {
  return lab.permissions.includes("grade") && lab.permissions.includes("read_attempts");
}

export async function readBudget(api: StaffClient, lab: Lab, id: string, signal: AbortSignal) {
  if (!mayReadBudget(lab)) throw Error("Недостаточно прав");
  const data = await api("getRunBudget", { path: { id }, signal });
  signal.throwIfAborted();
  if (data.attempt_id !== id || ![data.automatic_limit, data.assignment_limit, data.flash_count,
    data.assignment_losses, data.extra_assignment_losses ?? 0].every(count) || !data.automatic_limit ||
    !data.assignment_limit || (data.extra_consumed && !data.extra_granted) ||
    (data.can_request_extra && (data.reason_code !== null || data.extra_granted)))
    throw Error("Лимиты не соответствуют сдаче");
  return data;
}

export function mayGrant(lab: Lab, row: Row, budget: Budget) {
  return mayReadBudget(lab) && lab.id !== localDemo && !row.grade &&
    (row.status === "TECHNICAL_ERROR" || row.status === "INCONCLUSIVE") &&
    budget.attempt_id === row.id && budget.can_request_extra && budget.reason_code === null &&
    !budget.extra_granted && !budget.extra_consumed;
}

export function validReason(reason: string) {
  return !!reason.trim() && reason.trim().length <= 1024 && !reason.includes("\0");
}

export class BudgetChanged extends Error {}

export function budgetFailure(error: unknown) {
  if (error instanceof BudgetChanged || (error instanceof StaffError && error.status === 409))
    return "Лимит или состояние сдачи изменились. Обновите журнал.";
  if (error instanceof StaffError) {
    if (error.status === 401) return "Сеанс завершён. Войдите заново.";
    if (error.status === 403 || error.status === 404)
      return "Доступ к сдаче изменился. Подтвердите права в задании Moodle и обновите журнал.";
    if (error.status === 422) return "Проверьте основание дополнительного испытания.";
  }
  return "Не удалось подтвердить лимит. Перечитайте его перед повторной отправкой.";
}

export function requestExtra(api: StaffClient) {
  let pending: { fingerprint: string; key: string } | undefined;
  return async (lab: Lab, row: Row, shown: Budget, reason: string, signal: AbortSignal) => {
    if (!validReason(reason) || !mayGrant(lab, row, shown)) throw new BudgetChanged();
    const current = await readBudget(api, lab, row.id, signal);
    if (!mayGrant(lab, row, current) || current.flash_count !== shown.flash_count ||
        current.assignment_losses !== shown.assignment_losses || current.automatic_limit !== shown.automatic_limit ||
        current.assignment_limit !== shown.assignment_limit) throw new BudgetChanged();
    const body = { schema_version: "1.0" as const, reason: reason.trim() };
    const fingerprint = JSON.stringify([lab.id, row.id, body]);
    if (pending?.fingerprint !== fingerprint) pending = { fingerprint, key: crypto.randomUUID() };
    signal.throwIfAborted();
    const grant = await api("requestExtraRun", { path: { id: row.id }, body, key: pending.key, signal });
    signal.throwIfAborted();
    const operation = await readOperation(api, grant.id, signal);
    if (operation.status !== "SUCCEEDED") throw new BudgetChanged();
    const updated = await readBudget(api, lab, row.id, signal);
    if (!updated.extra_granted) throw new BudgetChanged();
    pending = undefined;
    return updated;
  };
}
