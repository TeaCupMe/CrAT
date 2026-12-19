import { expect, it } from "vitest";
import { createStaffClient, type Schema } from "./client";
import { readTestScore } from "./TestScore";

const id = crypto.randomUUID();
const score: Schema["TestScore"] = {
  schema_version: "1.0", test_id: id, status: "COMPLETED", engine_version: "1.2.0",
  rubric: { id: crypto.randomUUID(), version: 3, sha256: "1".repeat(64) },
  grade: { value: "85.00", scale: { maximum: "100" } },
  criteria: [{ id: "led", name: "Диод", earned: "85", maximum: "100", visible: false, explanation: "checks_failed" }],
};

function read(data: Schema["TestScore"]) {
  const api = createStaffClient(async (path, options) => {
    expect(path).toBe("/api/v1/staff/test-runs/" + id + "/score");
    expect(options?.method).toBe("GET");
    expect(options?.cache).toBe("no-store");
    return Response.json(data);
  });
  return readTestScore(api, id, new AbortController().signal);
}

it("reads a private trial score without updating Moodle", async () => {
  expect(await read(score)).toEqual(score);
  const empty = { ...score, grade: null, criteria: [] };
  expect((await read({ ...empty, status: "NO_RUBRIC", rubric: null })).grade).toBeNull();
  expect((await read({ ...empty, status: "INCONCLUSIVE" })).grade).toBeNull();
});

it("rejects another run, a public criterion or an ambiguous grade", async () => {
  await expect(read({ ...score, test_id: crypto.randomUUID() })).rejects.toThrow(/расчёту/);
  await expect(read({ ...score, criteria: score.criteria.map(c => ({ ...c, visible: true })) })).rejects.toThrow(/расчёту/);
  await expect(read({ ...score, status: "INCONCLUSIVE" })).rejects.toThrow(/расчёту/);
});
