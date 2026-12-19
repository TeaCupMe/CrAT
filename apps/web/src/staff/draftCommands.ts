import type { Schema, StaffClient } from "./client";
import { readPages } from "./session";

export const normalizeYaml = (source: string) => source.replace(/\r\n?/g, "\n");

export async function readScenarios(api: StaffClient, lab: string, signal: AbortSignal) {
  const cards = await readPages(signal, (cursor) =>
    api("listContent", { path: { lab }, query: { cursor }, signal }),
  );
  return cards.filter((card) => card.kind === "scenario");
}

export async function readScenario(api: StaffClient, id: string) {
  const draft = await api("getDraft", { path: { id }, signal: AbortSignal.timeout(15000) });
  if (draft.item_id !== id || draft.kind !== "scenario")
    throw Error("Ответ сервера не соответствует выбранному сценарию.");
  return draft;
}

export async function readVersion(api: StaffClient, item: string, id: string) {
  const version = await api("getVersion", { path: { id }, signal: AbortSignal.timeout(15000) });
  if (version.reference.id !== id || version.item_id !== item || version.kind !== "scenario")
    throw Error("Версия не принадлежит выбранному сценарию.");
  return version;
}

export async function readYaml(file: Blob) {
  const bytes = await file.arrayBuffer();
  try {
    return normalizeYaml(new TextDecoder("utf-8", { fatal: true }).decode(bytes));
  } catch {
    throw Error("Сохраните файл YAML в кодировке UTF-8.");
  }
}

export function scenarioBody(name: string, source: string, visibility: "PRIVATE" | "LABORATORY"): Schema["CreateContent"] {
  if (!name.trim()) throw Error("Введите название сценария.");
  return {
    schema_version: "1.0", kind: "scenario", name: name.trim(), visibility, source_yaml: normalizeYaml(source),
  };
}

type DraftAction = "createContent" | "saveDraft" | "validateDraft" | "publishDraft" | "restoreDraft";

// Retain the original command key when the outcome is unknown. Revalidation is
// a different operation and must not discard a pending publication receipt.
export function createDraftCommands(api: StaffClient) {
  const pending = new Map<DraftAction, { fingerprint: string; key: string }>();
  return async function command<K extends DraftAction>(
    action: K,
    input: Omit<Parameters<typeof api<K>>[1], "key">,
  ) {
    const fingerprint = JSON.stringify(input);
    const previous = pending.get(action);
    const key = previous?.fingerprint === fingerprint ? previous.key : crypto.randomUUID();
    pending.set(action, { fingerprint, key });
    // A later refusal cannot disprove a previous commit whose response was lost.
    const request = { ...input, key } as Parameters<typeof api<K>>[1];
    request.signal ??= AbortSignal.timeout(30000);
    const result = await api(action, request);
    pending.delete(action);
    return result;
  };
}
