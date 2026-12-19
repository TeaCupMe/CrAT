import { describe, expect, it, vi } from "vitest";
import { createStaffClient, type Schema } from "./client";
import { canTest, localDemo } from "./benchControl";
import { createTrial, explainTrial, readChoices, readTrial, testChoices, trialHistory } from "./testLaunch";

const lab: Schema["Laboratory"] = {
  schema_version: "1.0", id: crypto.randomUUID(), name: "Lab", roles: ["teacher"], permissions: ["test_run"], revision: 1,
};
const version = { id: crypto.randomUUID(), version: 3, sha256: "1".repeat(64) };
const scenario: Schema["ContentCard"] = {
  schema_version: "1.0", name: "F411", kind: "scenario", visibility: "LABORATORY", item_id: crypto.randomUUID(),
  published: version, revision: 8, updated_at: "2026-12-01T00:00:00Z", editable: true,
};
const rubric = { ...scenario, kind: "rubric" as const, published: { ...version, id: crypto.randomUUID() } };
const bench: Schema["Bench"] = {
  schema_version: "1.0", id: crypto.randomUUID(), name: "virtual", state: "READY",
  profile: { ...version, id: crypto.randomUUID() }, last_seen: null, instruments: [], revision: 7,
};
const choices = testChoices([bench], [scenario, rubric]);
const signal = new AbortController().signal;
const id = crypto.randomUUID();
const image = new Blob([new Uint8Array(8), "CrAT SIMULATION ONLY v1 stm32f411ceu6 reference"]);
function form() {
  const data = new FormData();
  data.set("firmware", image);
  data.set("target", bench.id);
  data.set("scenario", "draft-" + scenario.item_id);
  data.set("rubric", rubric.published.id);
  return data;
}

describe("staff TEST launch", () => {
  it("filters targets, deduplicates profiles and never exposes a peer draft or an unpublished rubric", async () => {
    const send = vi.fn(async (url: RequestInfo | URL) => {
      const first = String(url).endsWith("benches");
      const items = first ? [bench, { ...bench, state: "MAINTENANCE" }]
        : String(url).includes("benches?") ? [{ ...bench, id, state: "BUSY" }, { ...bench, state: "UNREGISTERED" }]
        : [{ ...scenario, editable: false }, { ...rubric, published: null }];
      return Response.json({ items, next_cursor: first ? "page2" : null });
    });
    const api = createStaffClient(send);
    expect(canTest({ ...lab, id: localDemo })).toBe(false);
    await expect(readChoices(api, { ...lab, permissions: [] }, signal)).rejects.toThrow();
    expect(send).not.toHaveBeenCalled();
    const result = await readChoices(api, lab, signal);
    expect(send).toHaveBeenCalledTimes(3);
    expect(result.targets.map((t) => t.options)).toEqual([
      { bench_id: bench.id }, { bench_id: id }, { profile_version_id: bench.profile.id },
    ]);
    expect(result.scenarios.map((s) => s.options)).toEqual([{ scenario_version_id: version.id }]);
    expect(result.rubrics).toEqual([]);
  });

  it("pins revision, rubric, bytes and both UUIDs across explicit retries, then supports profile and version", async () => {
    const sent: { key: string; metadata: Schema["TestLaunch"] }[] = [];
    const api = createStaffClient(async (url, init) => {
      if (String(url).endsWith("/session")) return Response.json({ csrf_token: "token" });
      const body = init!.body as FormData;
      const headers = new Headers(init!.headers);
      expect(headers.get("X-CSRF-Token")).toBe("token");
      const file = body.get("firmware") as Blob;
      expect(file.type).toBe("application/octet-stream");
      expect(await file.arrayBuffer()).toEqual(await image.arrayBuffer());
      const metadata = JSON.parse(await (body.get("metadata") as Blob).text());
      sent.push({ key: headers.get("Idempotency-Key")!, metadata });
      if (sent.length === 1) throw Error("lost");
      return Response.json({ id, status: "PENDING" }, { status: 202 });
    });
    await api("getSession", {});
    const launch = createTrial(api);
    await expect(launch(lab, choices, form())).rejects.toThrow("lost");
    expect(sent.length).toBe(1);
    expect((await launch(lab, choices, form())).id).toBe(id);
    expect(sent[1]).toEqual(sent[0]);
    const { key, metadata } = sent[0]!;
    expect(metadata).toMatchObject({
      bench_id: bench.id, draft_item_id: scenario.item_id, draft_revision: 8, rubric_version_id: rubric.published.id,
      firmware: { size_bytes: image.size, sha256: expect.stringMatching(/^[a-f0-9]{64}$/) },
    });
    expect(metadata.firmware.object_id).not.toBe(key);
    expect(metadata.scenario_version_id).toBeUndefined();
    const published = form();
    published.set("target", "profile-" + bench.profile.id);
    published.set("scenario", version.id);
    published.delete("rubric");
    await launch(lab, choices, published);
    expect(sent[2]!.key).not.toBe(key);
    expect(sent[2]!.metadata).toEqual({
      schema_version: "1.0", profile_version_id: bench.profile.id, scenario_version_id: version.id,
      firmware: expect.anything(),
    });
  });

  it("rejects missing inputs, non-simulator files and oversized files before transmission", async () => {
    const send = vi.fn();
    const launch = createTrial(createStaffClient(send));
    for (const file of [new Blob(), new Blob(["elf"]), new Blob([new Uint8Array(65537)])]) {
      const data = form();
      data.set("firmware", file);
      await expect(launch(lab, choices, data)).rejects.toThrow();
    }
    await expect(launch(lab, { ...choices, rubrics: [] }, form())).rejects.toThrow();
    await expect(launch({ ...lab, id: localDemo }, choices, form())).rejects.toThrow();
    expect(send).not.toHaveBeenCalled();
  });

  it("scopes the last operation to the actor and lab, handles disabled storage", () => {
    const bag = new Map();
    try {
      vi.stubGlobal("sessionStorage", {
        getItem: bag.get.bind(bag), setItem: bag.set.bind(bag), removeItem: bag.delete.bind(bag),
      });
      const history = trialHistory("one", lab.id);
      expect(history.save(id)).toBe(true);
      expect(trialHistory("two", lab.id).read()).toBe("");
      expect(trialHistory("one", "other").read()).toBe("");
      expect(trialHistory("one", lab.id).read()).toBe(id);
      expect([...bag.values()]).toEqual([id]);
      history.save("");
      expect(history.read()).toBe("");
      vi.stubGlobal("sessionStorage", undefined);
      expect(history.save(id)).toBe(false);
      expect(history.read()).toBe("");
    } finally { vi.unstubAllGlobals(); }
  });

  it("rechecks only GET status and rejects foreign or student operations", async () => {
    let status = "PENDING";
    let origin = { type: "TEST", request_id: id };
    const send = vi.fn(async (url: RequestInfo | URL, init?: RequestInit) => {
      expect(init?.method).toBe("GET");
      return String(url).includes("operations") ? Response.json({ status, id })
        : status === "FAILED" ? Response.json({ code: "not_found", message: "" }, { status: 404 })
        : Response.json({ id, origin });
    });
    const api = createStaffClient(send);
    expect((await readTrial(api, id, signal)).run).toBeUndefined();
    expect(send).toHaveBeenCalledTimes(1);
    await expect(readTrial(api, "foreign", signal)).rejects.toThrow();
    status = "FAILED";
    expect((await readTrial(api, id, signal)).run).toBeUndefined();
    status = "SUCCEEDED";
    expect((await readTrial(api, id, signal)).run?.id).toBe(id);
    origin = { ...origin, type: "STUDENT" };
    await expect(readTrial(api, id, signal)).rejects.toThrow();
    origin = { type: "TEST", request_id: crypto.randomUUID() };
    await expect(readTrial(api, id, signal)).rejects.toThrow();
    const stale = createStaffClient(async () => Response.json({ code: "revision_conflict" }, { status: 409 }));
    expect(await readTrial(stale, id, signal).catch(explainTrial)).toContain("Черновик изменился");
  });
});
