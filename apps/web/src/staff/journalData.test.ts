import { describe, expect, it } from "vitest";
import { createStaffClient, type Schema } from "./client";
import { journalReader, readAttempt, resolveGrade } from "./journalData";

const grade = { revision: 1, value: "85.00", scale: { maximum: "100" } };
const row: Schema["AttemptRow"] = {
  schema_version: "1.0", id: "attempt", assignment_id: "binding", status: "COMPLETED",
  student: "42", group: "—", attempt_number: 1, submitted_at: new Date().toISOString(),
  check_version_id: "pin", grade,
};
const signal = new AbortController().signal;
const run_id = crypto.randomUUID(), evaluation_id = crypto.randomUUID();
const demo = { schema_version: "1.0", attempt_id: row.id, run_id, evaluation_id,
  runs: [{ run_id, mode: "demo", profile: null, runner_version: null, accepted_at: null, manifest_sha256: null }] };
const none = { ...demo, runs: [], run_id: null, evaluation_id: null };

describe("Live attempt journal", () => {
  it("reads only a matching completed report for the selected attempt", async () => {
    const api = createStaffClient(async (url) => {
      if (String(url).endsWith("/attempts/attempt/report"))
        return Response.json({ attempt_id: "attempt", grade, delivery: "blocked", run_id, evaluation_id });
      if (String(url).endsWith("/evidence")) return Response.json(demo);
      return Response.json({ attempt: row, check: { id: "pin" }, runs: [] });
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
      if (String(url).endsWith("/evidence")) return Response.json(none);
      return Response.json({ attempt: pending, check: { id: "pin" }, runs: [] });
    });
    expect((await readAttempt(api, pending, signal)).report).toBeUndefined();
  });
});

it("shows hardware only with a matching receipt, attempt, run and current authority", async () => {
  const failed = { ...row, status: "TECHNICAL_ERROR" as const, grade: null };
  const run = { id: run_id, status: "COMPLETED", origin: { type: "STUDENT", attempt_id: row.id } };
  const detail = { attempt: failed, check: { id: "pin" }, runs: [run] };
  const proof = { run_id, mode: "physical", profile: { id: crypto.randomUUID(), version: 1, sha256: "a".repeat(64) },
    runner_version: "1.0", accepted_at: new Date().toISOString(), manifest_sha256: "b".repeat(64) };
  const live = { ...none, run_id, runs: [proof] };
  const load = async (data: unknown, status = 200) => readAttempt(createStaffClient(async (url) =>
    String(url).endsWith("/evidence") ? Response.json(data, { status }) : Response.json(detail)), failed, signal);
  const view = await load(live);
  expect(view.selected?.mode).toBe("physical");
  expect(view.report).toBeUndefined();
  for (const invalid of [
    { ...live, attempt_id: "other" }, { ...live, run_id: crypto.randomUUID() },
    { ...live, evaluation_id }, { ...live, runs: [proof, proof] },
    ...[{ mode: "virtual" }, { mode: "unknown" }, { accepted_at: null }, { manifest_sha256: "bad" }]
      .map((change) => ({ ...live, runs: [{ ...proof, ...change }] })),
  ]) await expect(load(invalid)).rejects.toThrow();
  await expect(load({ message: "Отозвано" }, 404)).rejects.toThrow("Отозвано");
});

it("clears the open journal when a fragment request loses Moodle access", async () => {
  let cleared = false;
  const read = journalReader(createStaffClient(async () => Response.json({ code: "not_found" }, { status: 404 })),
    () => { cleared = true; });
  await expect(read("getMeasurementFragment", { path: { id: row.id, fragment: "x" }, signal })).rejects.toThrow();
  expect(cleared).toBe(true);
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
