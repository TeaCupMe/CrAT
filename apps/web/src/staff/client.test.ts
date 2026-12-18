import { describe, expect, it } from "vitest";
import { createStaffClient } from "./client";
import { createStaffMock, schema as schema_version } from "./mock";
import { staffRoutes } from "../generated/staffRoutes";

const key = () => crypto.randomUUID();
async function setup() {
  const mock = createStaffMock(),
    api = createStaffClient(mock.send);
  const session = await api("getSession", {});
  const { items: labs } = await api("listLaboratories", {});
  const path = { lab: labs[0]!.id };
  return { mock, api, labs, path, session };
}
describe("K5 client and U1 fixture", () => {
  it("keeps teacher explanations when the assignment hides student details", async () => {
    const { api, path } = await setup();
    const assignment = (await api("listAssignments", { path })).items[0]!;
    const id = (await api("listAttempts", { path })).items[0]!.id;
    await api("setReportPolicy", {
      path: { id: assignment.id },
      key: key(),
      body: {
        schema_version,
        expected_revision: assignment.revision,
        mode: "minimal",
        visible_criteria: [],
        visible_details: [],
      },
    });
    const report = await api("getStaffReport", { path: { id } });
    expect(report.criteria.length).toBeGreaterThan(0);
    expect(report.criteria.every((c) => !c.visible && c.explanation)).toBe(true);
  });
  it("checks firmware integrity before returning the file", async () => {
    const headers = {
      "X-Content-SHA256": "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad",
    };
    let bytes = "abc";
    const api = createStaffClient(async () => new Response(bytes, { headers }));
    const path = { id: key() };
    expect(await (await api("downloadFirmware", { path })).text()).toBe(bytes);
    bytes = "bad";
    await expect(api("downloadFirmware", { path })).rejects.toThrow(/сумма/);
  });
  it("rotates CSRF on logout and login, denies an anonymous session and old token", async () => {
    const { api, mock, session } = await setup();
    const anonymous = await api("logoutStaff", { key: key() });
    expect(anonymous.user).toBeNull();
    expect(anonymous.csrf_token).not.toEqual(session.csrf_token);
    const stale = await mock.send(staffRoutes.loginStaff.path, {
      method: "POST",
      headers: { "X-CSRF-Token": session.csrf_token, "Idempotency-Key": key() },
    });
    expect(stale.status).toBe(403);
    await expect(api("listLaboratories", {})).rejects.toMatchObject({ status: 401 });
    await api("getSession", {});
    const user = await api("loginStaff", {
      body: { schema_version, username: "demo", password: "demo" },
      key: key(),
    });
    expect(user.user).toEqual(session.user);
    expect(user.csrf_token).not.toEqual(anonymous.csrf_token);
  });
  it("denies grades outside teaching scope and commands on a teacher's bench", async () => {
    const { api, labs, path } = await setup();
    for (const l of labs.slice(1))
      await expect(api("listAttempts", { path: { lab: l.id } })).rejects.toMatchObject({
        status: 403,
        problem: { code: "forbidden" },
      });
    await expect(api("listAttempts", { path: { lab: key() } })).rejects.toMatchObject({
      status: 404,
    });
    const bench = (await api("listBenches", { path })).items[0]!;
    await expect(
      api("commandBench", {
        path: { id: bench.id },
        key: key(),
        body: {
          schema_version,
          expected_revision: bench.revision,
          action: "self_test",
          reason: "test",
        },
      }),
    ).rejects.toMatchObject({ status: 403 });
  });
  it("preserves the draft on a stale save and replays exactly one write", async () => {
    const { api, mock, path } = await setup();
    const card = (await api("listContent", { path })).items[0]!;
    const item = { id: card.item_id };
    const input = {
      path: item,
      body: { schema_version, expected_revision: card.revision, source_yaml: "demo" },
      key: key(),
    };
    const saved = await api("saveDraft", input);
    mock.concurrentEdit();
    expect(await api("saveDraft", input)).toEqual(saved);
    await expect(
      api("saveDraft", { ...input, body: { ...input.body, source_yaml: "overwrite" } }),
    ).rejects.toMatchObject({ status: 409, problem: { code: "idempotency_conflict" } });
    await expect(
      api("saveDraft", {
        ...input,
        key: key(),
        body: { ...input.body, expected_revision: saved.revision },
      }),
    ).rejects.toMatchObject({ status: 409, problem: { code: "revision_conflict" } });
    const current = await api("getDraft", { path: item });
    expect(current.revision).toBe(card.revision + 2);
    expect(current.source_yaml).toContain("#");
  });
  it("locates diagnostics and retains published source after editing", async () => {
    const { api, path } = await setup();
    const item = { id: (await api("listContent", { path })).items[0]!.item_id };
    const draft = await api("getDraft", { path: item });
    const version = await api("publishDraft", {
      path: item,
      key: key(),
      body: { schema_version, expected_revision: draft.revision, comment: "v" },
    });
    const source_yaml = draft.source_yaml.replace("pin: PA5", "pin: PA99");
    const saved = await api("saveDraft", {
      path: item,
      key: key(),
      body: { schema_version, expected_revision: draft.revision, source_yaml },
    });
    const body = { schema_version, expected_revision: saved.revision };
    const issue = (await api("validateDraft", { path: item, key: key(), body })).diagnostics[0]!;
    expect(source_yaml.split("\n")[issue.line - 1]?.slice(issue.column - 1, issue.column + 3)).toBe(
      "PA99",
    );
    await expect(
      api("publishDraft", { path: item, key: key(), body: { ...body, comment: "bad" } }),
    ).rejects.toMatchObject({ status: 422 });
    expect(await api("getVersion", { path: { id: version.reference.id } })).toEqual(version);
  });
  it("filters pages, confirms selected rows and rejects a concurrent preview", async () => {
    const { api, path } = await setup();
    const query = { limit: 1, status: "COMPLETED" as const };
    const first = await api("listAttempts", { path, query });
    const second = await api("listAttempts", {
      path,
      query: { ...query, cursor: first.next_cursor! },
    });
    const id = first.items[0]!.id,
      other = second.items[0]!.id;
    expect(id).not.toBe(other);
    async function preview() {
      const operation = await api("previewRecalculation", {
        key: key(),
        body: { schema_version, rubric_version_id: key(), attempt_ids: [id, other] },
      });
      const result = await api("getRecalculation", { path: { id: operation.id } });
      expect(result.rows).toHaveLength(2);
      return result;
    }
    const a = await preview(),
      b = await preview();
    await api("confirmRecalculation", {
      path: { id: a.operation_id },
      key: key(),
      body: { schema_version, evaluation_ids: [a.rows[0]!.evaluation_id!] },
    });
    await expect(
      api("confirmRecalculation", {
        path: { id: b.operation_id },
        key: key(),
        body: { schema_version, evaluation_ids: b.rows.map((r) => r.evaluation_id!) },
      }),
    ).rejects.toMatchObject({ status: 409 });
    expect((await api("getStaffReport", { path: { id } })).grade.revision).toBe(2);
    expect((await api("getStaffReport", { path: { id: other } })).grade.revision).toBe(1);
  });
  it("encodes test firmware and JSON metadata as separate multipart parts", async () => {
    const { mock, path, session } = await setup();
    const client = createStaffClient(async (url, init) => {
      if (url === staffRoutes.getSession.path) return mock.send(url, init);
      const headers = new Headers(init?.headers);
      expect(headers.get("X-CSRF-Token")).toBe(session.csrf_token);
      expect(headers.has("Content-Type")).toBe(false);
      expect(init?.credentials).toBe("same-origin");
      const form = init?.body as FormData;
      expect(await (form.get("firmware") as Blob).text()).toBe("abc");
      expect(JSON.parse(await (form.get("metadata") as Blob).text())).toEqual(metadata);
      return Response.json(
        { schema_version, id: key(), status: "PENDING", total: 1, processed: 0, errors: [] },
        { status: 202 },
      );
    });
    await client("getSession", {});
    const metadata = {
      schema_version,
      bench_id: key(),
      scenario_version_id: key(),
      firmware: {
        object_id: key(),
        sha256: "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad",
        size_bytes: 3,
      },
    };
    const queued = await client("launchTest", {
      path,
      key: key(),
      body: { metadata, firmware: new Blob(["abc"]) },
    });
    expect(queued.status).toBe("PENDING");
  });
});
