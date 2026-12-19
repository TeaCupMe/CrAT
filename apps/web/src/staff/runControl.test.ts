import { describe, expect, it, vi } from "vitest";
import { createStaffClient, type Schema } from "./client";
import { localDemo } from "./benchControl";
import {
  budgetFailure, instrumentRows, mayGrant, readBudget, readHealth, requestExtra, validReason,
} from "./runControl";

const engineer: Schema["Laboratory"] = {
  schema_version: "1.0", id: "lab", name: "Lab", roles: ["engineer"],
  permissions: ["test_run", "manage_benches"], revision: 1,
};
const teacher: typeof engineer = {
  ...engineer, roles: ["teacher"], permissions: ["test_run", "read_attempts", "grade"],
};
const bench: Schema["Bench"] = {
  schema_version: "1.0", id: "bench", name: "virtual", state: "READY",
  profile: { id: "profile", version: 1, sha256: "a".repeat(64) }, last_seen: null, revision: 2,
  instruments: [{ instrument: "gpio", status: "AVAILABLE", driver: "virtual", driver_version: "1", channels: ["PA5"] }],
};
const health: Schema["BenchHealth"] = {
  schema_version: "1.0", bench_id: bench.id, failure_limit: 3, failures: 1, quarantined: false,
  last_failure: null, instruments: [{
    instrument: "uart", failures: 3, quarantined: true,
    last_failure: { code: "DEVICE_UNAVAILABLE", at: "2026-12-20T10:10:00Z" },
  }],
};
const row: Schema["AttemptRow"] = {
  schema_version: "1.0", id: "attempt", assignment_id: "assignment", status: "TECHNICAL_ERROR",
  student: "42", group: "1", attempt_number: 2, submitted_at: "2026-12-20T10:10:00Z",
  check_version_id: "check", grade: null,
};
const budget: Schema["RunBudget"] = {
  schema_version: "1.0", attempt_id: row.id, flash_count: 3, automatic_limit: 3,
  assignment_losses: 0, assignment_limit: 5, extra_granted: false, extra_consumed: false,
  extra_assignment_losses: null, can_request_extra: true, reason_code: null,
};
const granted = {
  ...budget, extra_granted: true, extra_assignment_losses: 0,
  can_request_extra: false, reason_code: "already_granted" as const,
};
const signal = new AbortController().signal;

describe("Q3 engineering diagnosis", () => {
  it("keeps quarantined devices absent in a heartbeat and limits access to engineers", async () => {
    const send = vi.fn(async (url: RequestInfo | URL) => {
      expect(String(url)).toBe("/api/v1/staff/benches/bench/health");
      return Response.json(health);
    });
    const api = createStaffClient(send);
    await expect(readHealth(api, teacher, bench, signal)).rejects.toThrow();
    await expect(readHealth(api, { ...engineer, id: localDemo }, bench, signal)).rejects.toThrow();
    expect(send).not.toHaveBeenCalled();
    const result = await readHealth(api, engineer, bench, signal);
    expect(instrumentRows(bench, result)).toEqual([
      { name: "gpio", device: bench.instruments[0], counter: undefined },
      { name: "uart", device: undefined, counter: health.instruments[0] },
    ]);
  });

  it("rejects a stale bench, duplicate counters, negative values and unreadable timestamps", async () => {
    for (const change of [
      { bench_id: "other" }, { instruments: [...health.instruments, ...health.instruments] },
      { failures: -1 }, { last_failure: { at: "?", code: "failed" } },
    ]) {
      const api = createStaffClient(async () => Response.json({ ...health, ...change }));
      await expect(readHealth(api, engineer, bench, signal)).rejects.toThrow();
    }
  });
});

describe("Q3 single extra test for an ungraded submission", () => {
  it("never requests the budget without staff rights, or grants for an ineligible submission", async () => {
    const send = vi.fn();
    const api = createStaffClient(send);
    await expect(readBudget(api, engineer, row.id, signal)).rejects.toThrow();
    expect(mayGrant(teacher, row, budget)).toBe(true);
    expect(mayGrant(teacher, { ...row, status: "INCONCLUSIVE" }, budget)).toBe(true);
    expect(mayGrant({ ...teacher, id: localDemo }, row, budget)).toBe(false);
    expect(mayGrant(teacher, row, granted)).toBe(false);
    expect(mayGrant(teacher, { ...row, status: "RUNNING" }, budget)).toBe(false);
    expect(mayGrant(teacher, { ...row, grade: {
      revision: 1, value: "0", scale: { maximum: "100" },
    } }, budget)).toBe(false);
    expect(mayGrant(teacher, row, { ...budget, reason_code: "not_virtual" })).toBe(false);
    for (const reason of ["", " \t ", "x\0", "a".repeat(1025)]) {
      expect(validReason(reason)).toBe(false);
      await expect(requestExtra(api)(teacher, row, budget, reason, signal)).rejects.toThrow();
    }
    expect(send).not.toHaveBeenCalled();
  });

  it("rechecks Moodle access and both loss counters immediately before granting", async () => {
    for (const updated of [
      null, { ...budget, attempt_id: "other" }, granted,
      { ...budget, assignment_losses: 1 }, { ...budget, flash_count: 4 },
    ]) {
      const send = vi.fn(async () => updated ? Response.json(updated) : Response.json({ code: "not_found" }, { status: 404 }));
      const api = createStaffClient(send);
      const result = await requestExtra(api)(teacher, row, budget, "проверено", signal).catch(budgetFailure);
      expect(typeof result).toBe("string");
      if (!updated) expect(result).toContain("Moodle");
      expect(send).toHaveBeenCalledTimes(1);
    }
  });

  it("confirms the grant operation and new budget, reusing a key only for explicit uncertain retries", async () => {
    const keys: string[] = [];
    const calls: string[] = [];
    const api = createStaffClient(async (url, init) => {
      if (String(url).endsWith("/session")) return Response.json({ csrf_token: "csrf" });
      calls.push(String(url).split("/").pop()!);
      if (String(url).endsWith("/run-budget")) return Response.json(keys.length < 2 ? budget : granted);
      if (String(url).endsWith("/operations/grant")) return Response.json({ id: "grant", status: "SUCCEEDED" });
      expect(String(url)).toBe("/api/v1/staff/attempts/attempt/extra-runs");
      expect(init?.method).toBe("POST");
      const headers = new Headers(init?.headers);
      expect(headers.get("X-CSRF-Token")).toBe("csrf");
      keys.push(headers.get("Idempotency-Key")!);
      expect(JSON.parse(String(init?.body))).toEqual({ schema_version: "1.0", reason: "проверено" });
      if (keys.length === 1) throw Error("lost");
      return Response.json({ id: "grant", status: "SUCCEEDED" }, { status: 202 });
    });
    await api("getSession", {});
    const send = requestExtra(api);
    await expect(send(teacher, row, budget, " проверено ", signal)).rejects.toThrow("lost");
    expect(keys.length).toBe(1);
    expect(await send(teacher, row, budget, "проверено", signal)).toEqual(granted);
    expect(keys[1]).toBe(keys[0]);
    expect(calls).toEqual(["run-budget", "extra-runs", "run-budget", "extra-runs", "grant", "run-budget"]);
    await expect(send(teacher, row, budget, "проверено", signal)).rejects.toThrow();
    expect(keys.length).toBe(2);
  });
});
