import { describe, expect, it, vi } from "vitest";
import { createStaffClient, type Schema } from "./client";
import { localDemo, type Bench } from "./benchControl";
import { canDrain, prepareDrain, validReason, type ActiveRun } from "./benchDrain";

const lab: Schema["Laboratory"] = {
  schema_version: "1.0", id: "lab", name: "Lab", roles: ["admin"],
  permissions: ["manage_benches"], revision: 1,
};
const bench: Bench = {
  schema_version: "1.0", id: "bench", name: "Test", state: "BUSY",
  profile: { id: "p", version: 1, sha256: "a".repeat(64) }, last_seen: null, instruments: [], revision: 5,
};
const run: ActiveRun = {
  id: "active", bench_id: bench.id, origin: "TEST", state: "ACTIVE", run_status: "EXECUTING",
  work_id: "test", binding_id: null, reason: null, since: "2026-12-19T12:03:00Z",
  compatible: null, available: null,
};
const signal = new AbortController().signal;

describe("maintenance after a specific run", () => {
  it("only lets a lab administrator schedule maintenance on the same busy bench", async () => {
    const send = vi.fn();
    const drain = prepareDrain(createStaffClient(send));
    const denied: typeof lab[] = [
      { ...lab, id: localDemo }, { ...lab, roles: ["engineer"] }, { ...lab, permissions: [] },
    ];
    for (const actor of denied) await expect(drain(actor, bench, run, "Причина", signal)).rejects.toThrow();
    expect(canDrain(lab, { ...bench, state: "READY" }, run)).toBe(false);
    for (const entry of [{ ...run, bench_id: "other" }, { ...run, state: "HISTORY" as const }])
      await expect(drain(lab, bench, entry, "Причина", signal)).rejects.toThrow();
    for (const value of ["  ", "a\0b", "x".repeat(1025)])
      await expect(drain(lab, bench, run, value, signal)).rejects.toThrow();
    expect(validReason("𠮷".repeat(1024))).toBe(true);
    expect(send).not.toHaveBeenCalled();
  });

  it("sends the run ID, bench revision and reason once and reuses a key only for an explicit identical retry", async () => {
    const keys: string[] = [];
    const api = createStaffClient(async (path, options) => {
      if (String(path).endsWith("/session")) return Response.json({ csrf_token: "token" });
      expect(String(path)).toBe("/api/v1/staff/benches/bench/drain");
      expect(options?.method).toBe("POST");
      const headers = new Headers(options?.headers);
      expect(headers.get("X-CSRF-Token")).toBe("token");
      keys.push(headers.get("Idempotency-Key")!);
      expect(JSON.parse(String(options?.body))).toEqual({
        schema_version: "1.0", expected_revision: 5, run_id: "active",
        reason: keys.length < 3 ? "Проверка" : "Замена",
      });
      if (keys.length < 3) throw Error("lost");
      return Response.json({ id: "op", status: "PENDING" }, { status: 202 });
    });
    await api("getSession", {});
    const drain = prepareDrain(api);
    await expect(drain(lab, bench, run, "Проверка ", signal)).rejects.toThrow("lost");
    expect(keys.length).toBe(1);
    await expect(drain(lab, bench, run, "Проверка", signal)).rejects.toThrow("lost");
    expect((await drain(lab, bench, run, "Замена", signal)).id).toBe("op");
    expect(keys[1]).toBe(keys[0]);
    expect(keys[2]).not.toBe(keys[1]);
  });
});
