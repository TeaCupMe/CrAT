import { describe, expect, it } from "vitest";
import { createStaffClient, type Schema } from "./client";
import { readAttempt, resolveGrade } from "./journalData";

const grade = { revision: 1, value: "85.00", scale: { maximum: "100" } };
const row: Schema["AttemptRow"] = {
  schema_version: "1.0", id: "attempt", assignment_id: "binding", status: "COMPLETED",
  student: "42", group: "—", attempt_number: 1, submitted_at: new Date().toISOString(),
  check_version_id: "pin", grade,
};
const signal = new AbortController().signal;

describe("Live attempt journal", () => {
  it("reads only a matching completed report for the selected attempt", async () => {
    const api = createStaffClient(async (url) => {
      if (String(url).endsWith("/attempts/attempt/report"))
        return Response.json({ attempt_id: "attempt", grade, delivery: "blocked" });
      return Response.json({ attempt: row, check: { id: "pin" } });
    });
    expect((await readAttempt(api, row, signal)).report?.delivery).toBe("blocked");
    await expect(readAttempt(api, { ...row, id: "other" }, signal)).rejects.toThrow();
  });

  it("rejects mismatched reports and newer revisions rather than combining snapshots", async () => {
    for (const report of [
      { attempt_id: "other", grade },
      { attempt_id: "attempt", grade: { ...grade, revision: 2 } },
    ]) {
      const api = createStaffClient(async (url) => Response.json(
        String(url).endsWith("/report") ? report : { attempt: row, check: { id: "pin" } },
      ));
      await expect(readAttempt(api, row, signal)).rejects.toThrow();
    }
  });

  it("does not request reports for pending or failed attempts", async () => {
    const pending = { ...row, status: "TECHNICAL_ERROR" as const, grade: null };
    const api = createStaffClient(async (url) => {
      expect(String(url)).not.toContain("report");
      return Response.json({ attempt: pending, check: { id: "pin" } });
    });
    expect((await readAttempt(api, pending, signal)).report).toBeUndefined();
  });
});

it("sends the approved value once with the original scale, revision, reason and CSRF", async () => {
  const calls: string[] = [];
  const api = createStaffClient(async (url, request) => {
    if (String(url).endsWith("/session")) return Response.json({ csrf_token: "fresh" });
    calls.push(String(url));
    const headers = new Headers(request?.headers);
    expect(headers.get("X-CSRF-Token")).toBe("fresh");
    expect(headers.get("Idempotency-Key")).toBeTruthy();
    expect(JSON.parse(String(request?.body))).toEqual({
      schema_version: "1.0", expected_revision: 1, value: "72", scale: grade.scale, reason: "проверено",
    });
    return Response.json({ ...grade, revision: 2, value: "72" });
  });
  await api("getSession", {});
  await expect(resolveGrade(api, row, "72", "  ")).rejects.toThrow();
  await expect(resolveGrade(api, row, "72.123456", "проверено")).rejects.toThrow();
  await resolveGrade(api, row, "72", " проверено ");
  expect(calls).toEqual(["/api/v1/staff/attempts/attempt/manual-grades"]);
});
