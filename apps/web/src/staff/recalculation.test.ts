import { afterEach, describe, expect, it, vi } from "vitest";
import { createStaffClient } from "./client";
import {
  choices, difference, failure, outdated, readInputs, recalculationClient, remember, restore,
  type Context, type Inputs, type Job, type Preview, type Row, type Rubric,
} from "./recalculation";

const signal = new AbortController().signal;
const uuid = () => crypto.randomUUID();
const check = { id: uuid(), sha256: "a".repeat(64), version: 2 };
const scope: Context = {
  actor: uuid(),
  lab: {
    schema_version: "1.0", id: uuid(), name: "Lab", roles: ["teacher"],
    permissions: ["grade", "read_attempts"], revision: 1,
  },
  card: {
    schema_version: "1.0", id: uuid(), name: "Lab 1", course: "42", report_mode: "minimal",
    revision: 1, check,
  },
};
const rubric: Rubric = {
  schema_version: "1.0", name: "Points", kind: "rubric", visibility: "LABORATORY", item_id: uuid(),
  published: { ...check, id: uuid() }, revision: 1, updated_at: "2026-12-01T00:00:00Z", editable: false,
};
const grade = (value: string, maximum = "100") => ({ value, scale: { maximum } });
const row: Row = {
  schema_version: "1.0", id: uuid(), assignment_id: scope.card.id, grade: { revision: 2, ...grade("80") },
  student: "42", group: "group", attempt_number: 1, submitted_at: rubric.updated_at,
  check_version_id: check.id, status: "COMPLETED",
};
const second = { ...row, id: uuid(), attempt_number: 2 };
const inputs: Inputs = { attempts: [row, second], rubrics: [rubric] };
const job: Job = { id: uuid(), rubric: rubric.published.id, stage: "preview" };
const eligible = uuid();
const data: Preview = {
  operation_id: job.id, schema_version: "1.0",
  rows: [
    { attempt_id: row.id, previous: grade("80"), proposed: grade("90"), excluded: null,
      evaluation_id: eligible, expected_revision: 2 },
    { attempt_id: second.id, previous: grade("80"), proposed: null, excluded: "manual_override",
      evaluation_id: null, expected_revision: 2 },
  ],
};
const base = "/api/v1/staff/recalculations";

async function client(send: typeof fetch) {
  const api = createStaffClient(async (url, init) => {
    if (String(url).endsWith("/session")) return Response.json({ csrf_token: "csrf" });
    if (init?.method === "POST") expect(new Headers(init.headers).get("X-CSRF-Token")).toBe("csrf");
    return send(url, init);
  });
  await api("getSession", {});
  return recalculationClient(api, scope);
}

afterEach(() => vi.unstubAllGlobals());

describe("U5 teacher recalculation", () => {
  it("only reads attempts of the binding and published public or laboratory rubrics", async () => {
    const api = createStaffClient(async (url) => {
      if (String(url).includes("/attempts")) {
        expect(String(url)).toContain("assignment_id=" + scope.card.id);
        return Response.json({ items: [row], next_cursor: null });
      }
      return Response.json({ items: [
        { ...rubric, visibility: "PRIVATE" }, { ...rubric, published: null },
        { ...rubric, kind: "scenario" }, rubric,
      ], next_cursor: null });
    });
    expect(await readInputs(api, scope, signal)).toEqual({ attempts: [row], rubrics: [rubric] });
    await expect(readInputs(api, { ...scope, lab: { ...scope.lab, roles: ["admin"] } }, signal)).rejects.toThrow();
    const wrong = createStaffClient(async () =>
      Response.json({ items: [{ ...row, assignment_id: uuid() }], next_cursor: null }));
    await expect(readInputs(wrong, scope, signal)).rejects.toThrow(/привязке/);
  });

  it("allows a single attempt or up to 100 unique rows and rejects foreign IDs before posting", async () => {
    const sizes: number[] = [];
    const session = await client(async (url, init) => {
      expect(url).toBe(base);
      const body = JSON.parse(String(init?.body));
      expect(body.rubric_version_id).toBe(job.rubric);
      sizes.push(body.attempt_ids.length);
      return Response.json({ id: job.id, status: "PENDING" }, { status: 202 });
    });
    const all = Array.from({ length: 101 }, () => ({ ...row, id: uuid() }));
    const ids = all.map((r) => r.id);
    const start = (attempts: string[], rubric = job.rubric) =>
      session.start({ ...inputs, attempts: all }, attempts, rubric, signal);
    for (const invalid of [ids, [], [ids[0]!, ids[0]!], [uuid()]]) await expect(start(invalid)).rejects.toThrow();
    await expect(start(ids.slice(0, 1), uuid())).rejects.toThrow();
    expect(await start(ids.slice(0, 1))).toEqual(job);
    expect(await start(ids.slice(0, 100))).toEqual(job);
    expect(sizes).toEqual([1, 100]);
  });

  it("restores only opaque pointers scoped to actor, lab and assignment, then performs GETs only", async () => {
    const store = new Map<string, string>();
    vi.stubGlobal("sessionStorage", {
      getItem: store.get.bind(store), setItem: store.set.bind(store), removeItem: store.delete.bind(store),
    });
    expect(remember(scope, job)).toBe(true);
    expect(JSON.parse([...store.values()][0]!)).toEqual(job);
    expect(restore({ ...scope, actor: uuid() })).toBeUndefined();
    expect(restore({ ...scope, card: { ...scope.card, id: uuid() } })).toBeUndefined();
    expect(restore({ ...scope, lab: { ...scope.lab, id: uuid() } })).toBeUndefined();
    const resumed = restore(scope)!;
    const session = await client(async (url, init) => {
      expect(init?.method).toBe("GET");
      if (String(url).endsWith("/operations/" + job.id))
        return Response.json({ status: "SUCCEEDED", total: 2, id: job.id });
      expect(url).toBe(base + "/" + job.id);
      return Response.json(data);
    });
    const state = await session.status(resumed, signal);
    expect(await session.preview(resumed, inputs, state.total, signal)).toEqual(data);
    await expect(session.preview(resumed, { ...inputs, attempts: [row] }, state.total, signal)).rejects.toThrow();
    remember(scope);
    expect(restore(scope)).toBeUndefined();
    remember(scope, { ...job, id: "../invalid" });
    expect(restore(scope)).toBeUndefined();
  });

  it("shows exclusions and compares different scales without rounding", () => {
    const first = data.rows[0]!;
    expect(difference(first)).toBe("Повышение");
    expect(difference({ ...first, proposed: grade("4", "5") })).toBe("Без изменений");
    expect(difference({ ...first, proposed: grade("3.99999999999999999", "5") })).toBe("Снижение");
    expect(difference(data.rows[1]!)).toContain("Ручная");
    expect(difference({ ...data.rows[1]!, excluded: "insufficient_data" })).toContain("Недостаточно");
    expect(choices(data)).toEqual([eligible]);
  });

  it("sends only confirmed evaluations and never repeats a POST automatically on conflict", async () => {
    const keys: string[] = [];
    const session = await client(async (url, init) => {
      expect(url).toBe(base + "/" + job.id + "/confirm");
      expect(JSON.parse(String(init?.body))).toEqual({ schema_version: "1.0", evaluation_ids: [eligible] });
      keys.push(new Headers(init?.headers).get("Idempotency-Key")!);
      if (keys.length === 1) throw Error("lost");
      return Response.json({ code: "revision_conflict" }, { status: 409 });
    });
    for (const ids of [[], [eligible, eligible], [second.id], [uuid()]])
      await expect(session.confirm(job, data, ids, signal)).rejects.toThrow();
    await expect(session.confirm(job, data, [eligible], signal)).rejects.toThrow("lost");
    expect(keys).toHaveLength(1);
    expect(await session.confirm(job, data, [eligible], signal).catch(failure)).toBe(outdated);
    expect(keys[0]).toBeTruthy();
    expect(keys[1]).toBe(keys[0]);
  });
});
