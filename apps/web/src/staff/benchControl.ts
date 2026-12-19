import { StaffError, type Schema, type StaffClient } from "./client";
import { readPages } from "./session";

export type Bench = Schema["Bench"];
export type Command = Schema["BenchCommand"]["action"];
type Lab = Schema["Laboratory"];
type Card = Schema["ContentCard"];
export type Profile = Card & { published: Schema["VersionRef"] };

export const states: Record<Bench["state"], string> = {
  UNREGISTERED: "Ждёт регистрации", INITIALIZING: "Инициализация",
  SELF_TEST: "Самодиагностика", READY: "Готов", BUSY: "Занят",
  RECOVERING: "Восстановление", OFFLINE: "Нет связи",
  MAINTENANCE: "Обслуживание", FAULTED: "Неисправен",
};

export const health: Record<Schema["InstrumentHealth"]["status"], string> = {
  AVAILABLE: "Доступен", AMBIGUOUS: "Нужно уточнить устройство",
  MISSING: "Не подключён", FAILED: "Ошибка",
};

export const commands: Record<Command, string> = {
  maintenance: "На обслуживание", resume: "Возобновить работу",
  recover: "Восстановить", self_test: "Самодиагностика",
};

export const localDemo = "15aee64c-147f-4bef-894b-fcfc58f9e3fa";

export function canTest(lab: Lab) {
  return lab.id !== localDemo && lab.permissions.includes("test_run");
}

export function mayManage(lab: Lab) {
  return lab.id !== localDemo && lab.permissions.includes("manage_benches");
}

export function usableProfile(card: Card): card is Profile {
  return card.kind === "hardware_profile" && card.visibility !== "PRIVATE" && !!card.published;
}

export async function readBenches(api: StaffClient, lab: Lab, signal: AbortSignal) {
  const path = { lab: lab.id };
  const items = await readPages(signal, (cursor) => api("listBenches", { path, query: { cursor }, signal }));
  const profiles = mayManage(lab) ? await readPages(signal, (cursor) =>
    api("listContent", { path, query: { cursor }, signal }),
  ) : [];
  return { items, profiles: profiles.filter(usableProfile) };
}

export function canConfigure(bench: Bench) {
  return canInvite(bench) || bench.state === "MAINTENANCE";
}

export function canInvite(bench: Bench) {
  return bench.state === "UNREGISTERED" && !bench.problem;
}

export function allowedCommands(state: Bench["state"]): Command[] {
  switch (state) {
    case "MAINTENANCE": return ["resume"];
    case "RECOVERING":
    case "SELF_TEST": return ["maintenance"];
    case "UNREGISTERED":
    case "BUSY": return [];
    default: return ["self_test", "recover", "maintenance"];
  }
}

export function inviteDeadline(expires: string, now = Date.now()) {
  const expiry = Date.parse(expires);
  return Number.isFinite(expiry) ? Math.min(expiry, now + 60000) : now;
}

export function benchFailure(error: unknown) {
  if (error instanceof StaffError) {
    if (error.status === 401) return "Сеанс завершён. Войдите заново.";
    if (error.status === 403 || error.status === 404) return "Доступ к стенду изменился. Проверьте права в лаборатории.";
    if (error.status === 409) return "Состояние изменилось или действие сейчас недоступно. Обновите список стендов.";
    if (error.status === 422) return "Проверьте название, версию профиля и основание действия.";
  }
  return "Ответ сервера не получен. Обновите список, прежде чем повторять действие.";
}

export function configureBenches(api: StaffClient) {
  // Only an uncertain retry of the same configuration may reuse its key.
  let previous: { fingerprint: string; key: string } | undefined;
  return async (lab: Lab, name: string, profile: string, profiles: Profile[], bench?: Bench) => {
    if (!mayManage(lab) || !name.trim() || (bench && !canConfigure(bench)) ||
        (!profiles.some((card) => usableProfile(card) && card.published.id === profile)
          && bench?.profile.id !== profile)) throw Error("Недоступная конфигурация");
    const body = { schema_version: "1.0" as const, name: name.trim(), profile_version_id: profile };
    const fingerprint = JSON.stringify([lab.id, bench?.id, bench?.revision, body]);
    const key = fingerprint === previous?.fingerprint ? previous.key : crypto.randomUUID();
    previous = { fingerprint, key };
    const signal = AbortSignal.timeout(15000);
    const saved = bench
      ? await api("updateBench", { path: { id: bench.id }, body: { ...body, expected_revision: bench.revision }, key, signal })
      : await api("createBench", { path: { lab: lab.id }, body, key, signal });
    previous = undefined;
    if ((bench && saved.id !== bench.id) || saved.profile.id !== profile) throw Error("Получен другой стенд");
    return saved;
  };
}

export async function invite(api: StaffClient, lab: Lab, bench: Bench, signal: AbortSignal) {
  if (!mayManage(lab) || !canInvite(bench)) throw Error("Недоступно");
  const result = await api("issueRegistrationToken", {
    path: { id: bench.id }, key: crypto.randomUUID(), signal,
    body: { schema_version: "1.0", expected_revision: bench.revision },
  });
  signal.throwIfAborted();
  return openInvitation(result);
}

export function openInvitation(result: Schema["RegistrationToken"]) {
  const deadline = inviteDeadline(result.expires_at);
  if (!result.token.trim() || deadline <= Date.now()) throw Error("Недействительное приглашение");
  return { token: result.token, expires: result.expires_at, deadline };
}

export async function requestCommand(
  api: StaffClient, lab: Lab, bench: Bench, action: Command, reason: string, signal: AbortSignal,
) {
  if (!mayManage(lab) || !allowedCommands(bench.state).includes(action) || !reason.trim())
    throw Error("Действие недоступно или не указана причина.");
  return api("commandBench", {
    path: { id: bench.id }, key: crypto.randomUUID(), signal,
    body: { schema_version: "1.0", expected_revision: bench.revision, action, reason: reason.trim() },
  });
}

export async function readOperation(api: StaffClient, id: string, signal: AbortSignal) {
  const operation = await api("getOperation", { path: { id }, signal });
  if (operation.id !== id) throw Error("Получено состояние другой операции.");
  return operation;
}
