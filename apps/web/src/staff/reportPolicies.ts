import { StaffError, type Schema, type StaffClient } from "./client";
import { readPages } from "./session";

export type Card = Schema["AssignmentCard"];
export type Policy = Schema["ReportPolicy"];
export type Settings = Schema["AssignmentReportPolicy"];

export const modes = {
  minimal: "Балл и комментарий",
  educational: "Балл и выбранные критерии",
  extended: "Критерии и время ответа",
} satisfies Record<Policy["mode"], string>;

export const help = "Откройте «Настроить CrAT» в нужном задании Moodle и обновите список. Доступ подтверждается на пять минут.";

export function canEditPolicy(lab: Schema["Laboratory"]) {
  return lab.permissions.includes("grade") && lab.roles.includes("teacher");
}

export function allowedDetails(settings: Settings, criteria: string[]) {
  return settings.details.filter((detail) =>
    detail.criterion_ids.some((criterion) => criteria.includes(criterion)));
}

// Rebuild the allowlist from the assignment's pinned check. Removing a criterion or
// reducing the mode must immediately forget details that are no longer permitted.
export function project(settings: Settings, selection: Policy): Policy {
  const criteria = selection.mode === "minimal" ? [] : settings.criteria
    .filter((c) => selection.visible_criteria.includes(c.id)).map((c) => c.id);
  const details = selection.mode === "extended" ? allowedDetails(settings, criteria)
    .filter((d) => selection.visible_details.includes(d.id)).map((d) => d.id) : [];
  return {
    schema_version: "1.0", mode: selection.mode, expected_revision: settings.policy.expected_revision,
    visible_criteria: criteria, visible_details: details,
  };
}

export function sameSelection(a: Policy, b: Policy) {
  return a.mode === b.mode && a.visible_criteria.length === b.visible_criteria.length
    && a.visible_details.length === b.visible_details.length
    && a.visible_criteria.every((id) => b.visible_criteria.includes(id))
    && a.visible_details.every((id) => b.visible_details.includes(id));
}

export function denied(error: unknown) {
  return error instanceof StaffError && [401, 403, 404].includes(error.status);
}

export function policyError(error: unknown) {
  if (denied(error)) return "Задание недоступно. " + help;
  if (error instanceof StaffError && error.status === 422)
    return "Проверьте список критериев и связь каждого измерения с выбранными критериями.";
  return "Нет подтверждения от сервера. Повторите запрос или обновите список.";
}

export function policyClient(api: StaffClient, lab: Schema["Laboratory"]) {
  const ids = new Set<string>();
  let pending: { fingerprint: string; key: string } | undefined;
  async function list(signal: AbortSignal) {
    if (!canEditPolicy(lab)) return [];
    const cards = await readPages(signal, (cursor) =>
      api("listAssignments", { path: { lab: lab.id }, signal, query: { cursor } }));
    signal.throwIfAborted();
    ids.clear();
    for (const card of cards) ids.add(card.id);
    return cards;
  }

  function path(card: Card) {
    if (!canEditPolicy(lab) || !ids.has(card.id)) throw Error("Нет доступа к заданию.");
    return { id: card.id };
  }

  async function read(card: Card, signal: AbortSignal) {
    const settings = await api("getReportPolicy", { path: path(card), signal });
    if (settings.policy.expected_revision < card.revision ||
      !sameSelection(project(settings, settings.policy), settings.policy))
      throw Error("Ответ не соответствует доступной версии проверки.");
    return settings;
  }

  async function save(card: Card, settings: Settings, selection: Policy, signal: AbortSignal) {
    const body = project(settings, selection);
    if (selection.expected_revision !== body.expected_revision || !sameSelection(body, selection))
      throw Error("Параметры устарели. Сверьте изменения.");
    const fingerprint = JSON.stringify([card.id, body]);
    const key = pending?.fingerprint === fingerprint ? pending.key : crypto.randomUUID();
    pending = { fingerprint, key };
    try {
      const result = await api("setReportPolicy", { path: path(card), key, body, signal });
      if (result.id !== card.id || result.check.id !== card.check.id ||
          result.revision <= body.expected_revision || result.report_mode !== body.mode)
        throw Error("Ответ сервера не соответствует заданию.");
      pending = undefined;
      return { conflict: false as const, result };
    } catch (error) {
      if (!(error instanceof StaffError) || error.problem.code !== "revision_conflict") throw error;
      pending = undefined;
      // A rebase changes the expected revision. Only the user can authorize the new write.
      return { conflict: true as const, latest: await read(card, signal) };
    }
  }

  return { list, read, save };
}
