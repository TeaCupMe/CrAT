import { describe, expect, it } from "vitest";
import { createStaffClient, type Schema } from "./client";
import { approved, proposed, readConflict, resolveConflict, sameGrade, type Action, type Conflict } from "./gradeDecision";

const grade = (value: string, maximum = "10") => ({ value, scale: { maximum } });
const row: Schema["AttemptRow"] = {
  schema_version: "1.0", id: crypto.randomUUID(), assignment_id: "assignment", status: "COMPLETED",
  student: "42", group: "g", attempt_number: 0, submitted_at: new Date().toISOString(),
  check_version_id: "version", grade: { ...grade("85.00", "100"), revision: 2 },
};
const signal = new AbortController().signal;
const now = Date.now();
const data: Conflict = {
  schema_version: "1.0", conflict_id: crypto.randomUUID(), reason: "scale_changed",
  disputed_grade: { ...grade("90", "100"), revision: 1 }, current_grade: row.grade!,
  observed: grade("7.2"), current_scale: { maximum: "10" }, automatic_proposal: grade("8.5"),
  approved_action: "manual", approved_grade: grade("6.5000"),
  approval_expires_at: new Date(now + 60000).toISOString(),
};
const path = "/api/v1/staff/attempts/" + row.id;

describe("Moodle conflict decisions", () => {
  it("checks decimal equality, current scale bounds, action and the exact expiry second", () => {
    expect(sameGrade(grade("7.2"), grade("7.20000", "10.000"))).toBe(true);
    expect(sameGrade(grade("7.2"), grade("7.19999"))).toBe(false);
    expect(sameGrade(grade("7.2"), grade("7.2", "100"))).toBe(false);
    expect(approved(data, "manual", grade("6.5"), now + 59999)).toBe(true);
    expect(approved(data, "manual", grade("6.5"), now + 60000)).toBe(false);
    expect(approved(data, "accept_moodle", grade("6.5"), now)).toBe(false);
    expect(approved(data, "manual", grade("6.4"), now)).toBe(false);
    expect(proposed(data, "manual", "6,5")).toEqual(grade("6.5"));
    for (const value of ["-1", "1.123456", "10.00001", "", "1e1"])
      expect(proposed(data, "manual", value)).toBeUndefined();
    expect(proposed({ ...data, automatic_proposal: null }, "rescale_auto", "")).toBeUndefined();
    expect(proposed({ ...data, observed: grade("85", "100") }, "accept_moodle", "")).toBeUndefined();
    expect(proposed({ ...data, observed: null }, "accept_moodle", "")).toBeUndefined();
  });

  it.each(["rescale_auto", "accept_moodle", "manual"] as Action[])(
    "rereads K5 before submitting %s with the current revision and approved grade",
    async (action) => {
      const value = proposed(data, action, "6.5")!;
      const conflict = { ...data, approved_action: action, approved_grade: value };
      const seen: string[] = [];
      const api = createStaffClient(async (url, init) => {
        if (String(url).endsWith("/session")) return Response.json({ csrf_token: "csrf" });
        seen.push(String(url));
        if (init?.method === "GET") return Response.json(conflict);
        const headers = new Headers(init?.headers);
        expect(headers.get("X-CSRF-Token")).toBe("csrf");
        expect(headers.get("Idempotency-Key")).toBeTruthy();
        expect(JSON.parse(String(init?.body))).toEqual({
          schema_version: "1.0", conflict_id: conflict.conflict_id, expected_revision: 2,
          action, grade: value, reason: "checked",
        });
        return Response.json({ ...value, revision: 3 });
      });
      await api("getSession", {});
      await resolveConflict(api, row, conflict, action, "6.5", " checked ", signal);
      expect(seen).toEqual([path + "/grade-conflict", path + "/grade-resolutions"]);
    },
  );

  it("never posts after revoked consent, a different conflict or a stale grade", async () => {
    let writes = 0;
    for (const conflict of [
      { ...data, approved_grade: null }, { ...data, approved_action: "accept_moodle" },
      { ...data, conflict_id: crypto.randomUUID() }, { ...data, current_grade: { ...row.grade!, revision: 3 } },
    ]) {
      const api = createStaffClient(async (_, init) => {
        if (init?.method === "POST") writes++;
        return Response.json({ ...conflict, csrf_token: "csrf" });
      });
      await api("getSession", {});
      await expect(resolveConflict(api, row, data, "manual", "6.5", "a", signal)).rejects.toThrow();
      await expect(readConflict(api, { ...row, grade: null }, signal)).rejects.toThrow();
    }
    expect(writes).toBe(0);
  });
});
