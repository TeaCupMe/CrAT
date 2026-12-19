import { describe, expect, it } from "vitest";
import { createStaffClient, type Schema } from "./client";
import {
  canEditPolicy, denied, policyClient, project, sameSelection, type Card, type Policy, type Settings,
} from "./reportPolicies";

const lab: Schema["Laboratory"] = {
  schema_version: "1.0", id: crypto.randomUUID(), name: "Lab", roles: ["teacher"],
  permissions: ["grade", "read_attempts"], revision: 1,
};
const card: Card = {
  schema_version: "1.0", id: crypto.randomUUID(), name: "Task", course: "42", revision: 2,
  report_mode: "minimal", check: { id: crypto.randomUUID(), version: 3, sha256: "a".repeat(64) },
};
const settings: Settings = {
  schema_version: "1.0", effective_from: "2026-12-19T09:00:01Z",
  policy: { schema_version: "1.0", expected_revision: 2, mode: "minimal", visible_criteria: [], visible_details: [] },
  criteria: [{ id: "init", name: "Init" }, { id: "cmd", name: "Command" }],
  details: [
    { id: "ok", name: "OK", criterion_ids: ["init", "cmd"] },
    { id: "echo", name: "Echo", criterion_ids: ["cmd"] },
  ],
};
const expanded: Policy = {
  ...settings.policy, mode: "extended", visible_criteria: ["init", "cmd"], visible_details: ["ok", "echo"],
};
const signal = new AbortController().signal;
const path = "/api/v1/staff/assignments/" + card.id + "/report-policy";
const list = "/api/v1/staff/laboratories/" + lab.id + "/assignments";

async function connected(send: typeof fetch) {
  const api = createStaffClient(async (url, init) => {
    if (String(url).endsWith("/session")) return Response.json({ csrf_token: "csrf" });
    if (url === list) return Response.json({ items: [card], next_cursor: null });
    expect(url).toBe(path);
    return send(url, init);
  });
  await api("getSession", {});
  const client = policyClient(api, lab);
  await client.list(signal);
  return client;
}

describe("D4 assignment disclosure", () => {
  it("requires a grading teacher and an assignment from the most recent Moodle access list", async () => {
    const seen: string[] = [];
    const api = createStaffClient(async (url) => {
      seen.push(String(url));
      if (url === path) return Response.json(settings);
      return Response.json({
        items: seen.length === 2 ? [card] : [],
        next_cursor: seen.length === 1 ? "next" : null,
      });
    });
    const engineer: typeof lab = { ...lab, roles: ["engineer"] };
    expect(canEditPolicy({ ...lab, permissions: [] })).toBe(false);
    expect(await policyClient(api, engineer).list(signal)).toEqual([]);
    const client = policyClient(api, lab);
    await expect(client.read(card, signal)).rejects.toThrow();
    expect(await client.list(signal)).toEqual([card]);
    expect(await client.read(card, signal)).toEqual(settings);
    await expect(client.read({ ...card, id: crypto.randomUUID() }, signal)).rejects.toThrow();
    expect(await client.list(signal)).toEqual([]);
    await expect(client.read(card, signal)).rejects.toThrow();
    await expect(client.save(card, settings, expanded, signal)).rejects.toThrow();
    expect(seen).toEqual([list, list + "?cursor=next", path, list]);
  });

  it("drops unlisted IDs, keeps shared timings, and clears hidden fields on mode changes", () => {
    const selection = project(settings, {
      ...expanded, visible_criteria: ["init", "foreign"], visible_details: ["ok", "echo", "raw", "ok"],
    });
    expect(selection.visible_criteria).toEqual(["init"]);
    expect(selection.visible_details).toEqual(["ok"]);
    expect(project(settings, { ...selection, mode: "educational" }).visible_details).toEqual([]);
    expect(project(settings, { ...expanded, mode: "minimal" })).toEqual(settings.policy);
    expect(sameSelection(expanded, { ...expanded, visible_criteria: ["cmd", "init"] })).toBe(true);
  });

  it("reuses a write key only after an explicit retry and checks the confirmed binding", async () => {
    const keys: string[] = [];
    const client = await connected(async (_, init) => {
      expect(init?.method).toBe("PUT");
      const headers = new Headers(init?.headers);
      expect(headers.get("X-CSRF-Token")).toBe("csrf");
      expect(JSON.parse(String(init?.body))).toEqual(expanded);
      keys.push(headers.get("Idempotency-Key")!);
      if (keys.length === 1) throw Error("lost");
      return Response.json({ ...card, id: crypto.randomUUID(), report_mode: expanded.mode, revision: 3 });
    });
    await expect(client.save(card, settings, { ...expanded, visible_details: ["raw"] }, signal)).rejects.toThrow();
    await expect(client.save(card, settings, expanded, signal)).rejects.toThrow("lost");
    expect(keys).toHaveLength(1);
    await expect(client.save(card, settings, expanded, signal)).rejects.toThrow(/заданию/);
    expect(keys[0]).toBeTruthy();
    expect(keys[0]).toBe(keys[1]);
  });

  it("reads the current revision on conflict and waits for explicit rebase and confirmation", async () => {
    const revisions: number[] = [];
    const latest = { ...settings, policy: { ...settings.policy, expected_revision: 3 } };
    const client = await connected(async (_, init) => {
      if (init?.method === "GET") return Response.json(latest);
      revisions.push(JSON.parse(String(init?.body)).expected_revision);
      if (revisions.length === 1) return Response.json({ code: "revision_conflict" }, { status: 409 });
      return Response.json({ ...card, report_mode: expanded.mode, revision: 4 });
    });
    expect(await client.save(card, settings, expanded, signal)).toEqual({ conflict: true, latest });
    await expect(client.save(card, latest, expanded, signal)).rejects.toThrow();
    expect(revisions).toEqual([2]);
    const result = await client.save(card, latest, project(latest, expanded), signal);
    expect(result.conflict).toBe(false);
    expect(revisions).toEqual([2, 3]);
  });

  it.each([403, 404])("treats a revoked or expired grant (%i) as loss of access", async (status) => {
    const client = await connected(async () => Response.json({ code: "forbidden" }, { status }));
    expect(await client.read(card, signal).catch(denied)).toBe(true);
    expect(await client.save(card, settings, expanded, signal).catch(denied)).toBe(true);
  });
});
