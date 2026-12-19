import { describe, expect, it, vi } from "vitest";
import { createStaffClient, type Schema, StaffError } from "./client";
import { localDemo } from "./benchControl";
import { protectFiles, readRetention, retentionError, validReason, type View } from "./retention";

const signal = new AbortController().signal;
const lab: Schema["Laboratory"] = {
  schema_version: "1.0", id: "lab", name: "Lab", roles: ["teacher"],
  permissions: ["grade", "read_attempts", "test_run"], revision: 1,
};
const attempt = { kind: "attempt", id: "a" } as const;
const trial = { kind: "test", id: "t" } as const;
const active: View = {
  schema_version: "1.0", lab_id: "lab", attempt_id: "a", test_id: null, enabled: true,
  revision: 2, protected: false, can_protect: true, can_recalculate: true,
  artifacts: [
    { kind: "firmware", run_id: null, reason_code: "no_course_end", expires_at: null, deleted_at: null },
    { kind: "measurements", run_id: "run", reason_code: null,
      expires_at: "2026-10-20T12:00:00Z", deleted_at: "2026-10-21T12:00:00Z" },
  ],
};
const testData = { ...active, attempt_id: null, test_id: "t", can_recalculate: false, artifacts: [] };

describe("server file retention", () => {
  it("keeps deleted sources separate from rubric eligibility and validates ownership and timestamps", async () => {
    const send = vi.fn(async () => Response.json(active));
    const api = createStaffClient(send);
    expect(await readRetention(api, lab, attempt, signal)).toEqual(active);
    expect(send).toHaveBeenCalledWith("/api/v1/staff/attempts/a/retention", expect.anything());
    await expect(readRetention(api, lab, trial, signal)).rejects.toThrow();
    expect(send).toHaveBeenCalledWith("/api/v1/staff/test-runs/t/retention", expect.anything());
    for (const data of [
      { lab_id: "other" }, { attempt_id: "other" }, { test_id: "other" }, { revision: 0 },
      { artifacts: [{ ...active.artifacts[0], deleted_at: "bad" }] },
      { artifacts: [{ ...active.artifacts[0], reason_code: "unknown" }] },
    ]) {
      send.mockImplementationOnce(async () => Response.json({ ...active, ...data }));
      await expect(readRetention(api, lab, attempt, signal)).rejects.toThrow();
    }
    send.mockImplementationOnce(async () => Response.json({ ...testData, artifacts: active.artifacts }));
    await expect(readRetention(api, lab, trial, signal)).rejects.toThrow();
  });

  it("refuses unrelated roles, a read-only snapshot, a stale lab and invalid reasons before writing", async () => {
    const send = vi.fn();
    const api = createStaffClient(send);
    const change = protectFiles(api);
    const denied = { ...lab, permissions: [] };
    await expect(readRetention(api, denied, trial, signal)).rejects.toThrow();
    await expect(readRetention(api, { ...lab, id: localDemo }, trial, signal)).rejects.toThrow();
    await expect(readRetention(api, { ...lab, permissions: ["read_attempts"] }, attempt, signal)).rejects.toThrow();
    await expect(change(denied, attempt, active, "abc", signal)).rejects.toThrow();
    await expect(change(lab, attempt, { ...active, can_protect: false }, "abc", signal)).rejects.toThrow();
    await expect(change(lab, attempt, { ...active, lab_id: "different" }, "abc", signal)).rejects.toThrow();
    for (const reason of [" ", "a\0b", "a".repeat(1025)])
      await expect(change(lab, attempt, active, reason, signal)).rejects.toThrow();
    expect(validReason("𠮷".repeat(1024))).toBe(true);
    expect(send).not.toHaveBeenCalled();
  });

  it("uses separate guarded PUT routes, retains the key on lost responses and verifies the revision", async () => {
    const keys: string[] = [];
    const api = createStaffClient(async (url, init) => {
      if (String(url).endsWith("/session")) return Response.json({ csrf_token: "csrf" });
      const test = String(url).includes("/test-runs/");
      expect(String(url)).toBe(test ? "/api/v1/staff/test-runs/t/retention" : "/api/v1/staff/attempts/a/retention");
      expect(init?.method).toBe("PUT");
      const headers = new Headers(init?.headers);
      expect(headers.get("X-CSRF-Token")).toBe("csrf");
      keys.push(headers.get("Idempotency-Key")!);
      expect(JSON.parse(String(init?.body))).toEqual({
        schema_version: "1.0", expected_revision: 2, protected: !test, reason: "проверка",
      });
      if (keys.length === 1) throw Error("lost");
      if (keys.length === 2) return Response.json({ ...active, protected: true });
      return Response.json({ ...(test ? testData : active), protected: !test, revision: 3 });
    });
    await api("getSession", {});
    const change = protectFiles(api);
    await expect(change(lab, attempt, active, " проверка ", signal)).rejects.toThrow("lost");
    expect(keys.length).toBe(1);
    await expect(change(lab, attempt, active, "проверка", signal)).rejects.toThrow();
    expect((await change(lab, attempt, active, "проверка", signal)).protected).toBe(true);
    expect((await change(lab, trial, { ...testData, protected: true }, "проверка", signal)).protected).toBe(false);
    expect(new Set(keys.slice(0, 3)).size).toBe(1);
    expect(keys[3]).not.toBe(keys[0]);
  });

  it("makes conflicts and loss of Moodle access actionable without an automatic retry", async () => {
    for (const status of [409, 404]) {
      const send = vi.fn(async () => Response.json({ code: "changed", message: "test" }, { status }));
      try {
        await readRetention(createStaffClient(send), lab, attempt, signal);
        throw Error("Unexpected success");
      } catch (e) {
        expect(e).toBeInstanceOf(StaffError);
        expect(retentionError(e, "attempt")).toContain(status === 409 ? "Перечитайте" : "Moodle");
      }
    }
  });
});
