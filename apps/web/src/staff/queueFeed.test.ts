import { describe, expect, it, vi } from "vitest";
import { createStaffClient, type Schema } from "./client";
import { localDemo } from "./benchControl";
import { createReadReceipt, elapsed, readIncidents, readNotices, readQueue } from "./queueFeed";

const lab: Schema["Laboratory"] = {
  schema_version: "1.0", id: "lab", name: "Lab", roles: ["engineer"],
  permissions: ["test_run", "manage_benches"], revision: 1,
};
const signal = new AbortController().signal;
const stamp = "2026-12-20T10:40:00Z";
const entry: Schema["QueueEntry"] = {
  id: "item", state: "QUEUED", origin: "STUDENT", reason: "UNAVAILABLE", run_status: null,
  work_id: "work", compatible: 2, available: 0, since: stamp, bench_id: null, binding_id: "binding",
};
const notice: Schema["StaffNotification"] = {
  schema_version: "1.0", id: "event", severity: "WARNING", code: "LONG_WAIT", created_at: stamp,
  resolved_at: null, read_at: null, bench_id: null, instrument: null, work_id: "work",
};
const queue = { items: [entry], observed_at: stamp, binding_ids: ["binding"], next_cursor: "next" };
const alerts = { items: [notice], unread_count: 4, next_cursor: null };

describe("staff queue and technical notifications", () => {
  it("excludes the local demo and roles without bench management from every request", async () => {
    const send = vi.fn();
    const api = createStaffClient(send);
    const teacher: typeof lab = { ...lab, roles: ["teacher"], permissions: ["test_run", "grade"] };
    for (const denied of [teacher, { ...lab, id: localDemo }]) {
      await expect(readQueue(api, denied, {}, signal)).rejects.toThrow();
      await expect(readNotices(api, denied, {}, signal)).rejects.toThrow();
      await expect(createReadReceipt(api)(denied, notice, signal)).rejects.toThrow();
    }
    expect(send).not.toHaveBeenCalled();
  });

  it("binds queue pages to all filters while allowing compatible but unassigned benches", async () => {
    const calls: URL[] = [];
    const api = createStaffClient(async (url) => {
      calls.push(new URL(String(url), "https://test.invalid"));
      return Response.json(queue);
    });
    const filter = { binding_id: "binding", work_id: "work", bench_id: "bench", state: "QUEUED" as const, cursor: "page" };
    expect(await readQueue(api, lab, filter, signal)).toEqual(queue);
    expect(calls[0]!.pathname).toBe("/api/v1/staff/laboratories/lab/queue");
    expect(Object.fromEntries(calls[0]!.searchParams)).toEqual({ ...filter, limit: "15" });
    await expect(readQueue(api, lab, { work_id: "other" }, signal)).rejects.toThrow();
    await expect(readQueue(api, lab, { state: "ACTIVE" }, signal)).rejects.toThrow();
    await expect(readQueue(api, lab, { cursor: "next" }, signal)).rejects.toThrow();
    expect(elapsed(stamp, "2026-12-20T12:00:00Z")).toBe("1 ч 20 мин");
    expect(elapsed(stamp, "2026-12-20T10:39:59Z")).toBe("0 с");
  });

  it("preserves history and TEST feedback but rejects impossible capacity", async () => {
    const record = { ...entry, state: "HISTORY", origin: "TEST", bench_id: "bench", binding_id: null,
      run_status: "COMPLETED", reason: null, compatible: null, available: null };
    const history = createStaffClient(async () => Response.json({ ...queue, items: [record] }));
    expect((await readQueue(history, lab, { work_id: "work" }, signal)).items[0]).toEqual(record);
    await expect(readQueue(history, lab, { bench_id: "other" }, signal)).rejects.toThrow();
    const invalid = createStaffClient(async () => Response.json({ ...queue, items: [{ ...entry, available: 3 }] }));
    await expect(readQueue(invalid, lab, {}, signal)).rejects.toThrow();
  });

  it("keeps the total independent of severity and never drops an explicit false filter", async () => {
    const api = createStaffClient(async (url) => {
      const params = new URL(String(url), "https://test.invalid").searchParams;
      expect(params.get("severity")).toBe("WARNING");
      expect(params.get("unread")).toBe("false");
      return Response.json({ ...alerts, items: [{ ...notice, read_at: stamp }] });
    });
    expect((await readNotices(api, lab, { severity: "WARNING", unread: false }, signal)).unread_count).toBe(4);
    const foreign = createStaffClient(async () => Response.json(alerts));
    await expect(readNotices(foreign, lab, { unread: false }, signal)).rejects.toThrow();
    await expect(readNotices(foreign, lab, { severity: "CRITICAL" }, signal)).rejects.toThrow();
  });

  it("loads older incidents matching both the bench and instrument, retaining the global unread count", async () => {
    const device = { bench: "bench", instrument: "serial" };
    const fault = { ...notice, code: "INSTRUMENT_FAULT", instrument: "serial", bench_id: "bench", work_id: null };
    const api = createStaffClient(async (url) => {
      const cursor = new URL(String(url), "https://test.invalid").searchParams.get("cursor");
      return Response.json(cursor === "p2" ? { ...alerts, items: [fault], next_cursor: "p3" } : {
        ...alerts, items: [{ ...fault, bench_id: "other" }, { ...fault, instrument: "probe" }], next_cursor: "p2",
      });
    });
    const page = await readIncidents(api, lab, {}, device, signal);
    expect(page).toEqual({ ...alerts, items: [fault], next_cursor: "p3" });
    await expect(readIncidents(api, lab, { cursor: "p3" }, { ...device, instrument: "absent" }, signal)).rejects.toThrow();
  });

  it("uses CSRF and stable idempotency for explicit retries and checks the receipt target", async () => {
    const keys: string[] = [];
    const api = createStaffClient(async (url, options) => {
      if (String(url).endsWith("/session")) return Response.json({ csrf_token: "csrf" });
      expect(String(url)).toBe("/api/v1/staff/laboratories/lab/notifications/event/read");
      expect(options?.method).toBe("POST");
      expect(options?.body).toBeUndefined();
      const headers = new Headers(options?.headers);
      expect(headers.get("X-CSRF-Token")).toBe("csrf");
      keys.push(headers.get("Idempotency-Key")!);
      if (keys.length === 1) throw Error("lost");
      if (keys.length === 2) return Response.json({ ...notice, read_at: stamp, work_id: "foreign" });
      return Response.json({ ...notice, read_at: stamp });
    });
    await api("getSession", {});
    const mark = createReadReceipt(api);
    await expect(mark(lab, notice, signal)).rejects.toThrow("lost");
    expect(keys.length).toBe(1);
    await expect(mark(lab, notice, signal)).rejects.toThrow();
    const saved = await mark(lab, notice, signal);
    await expect(mark(lab, saved, signal)).rejects.toThrow();
    expect(keys).toEqual([keys[0], keys[0], keys[0]]);
  });
});
