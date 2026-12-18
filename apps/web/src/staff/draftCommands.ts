import type { StaffClient } from "./client";

export const normalizeYaml = (source: string) => source.replace(/\r\n?/g, "\n");

type DraftAction = "saveDraft" | "validateDraft" | "publishDraft" | "restoreDraft";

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
    const result = await api(action, { ...input, key } as Parameters<typeof api<K>>[1]);
    pending.delete(action);
    return result;
  };
}
