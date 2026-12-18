import { describe, expect, it } from "vitest";
import { createDraftCommands, normalizeYaml } from "./draftCommands";
import { createStaffClient } from "./client";
import { createStaffMock, schema as schema_version } from "./mock";

const key = () => crypto.randomUUID();

async function login() {
  const mock = createStaffMock();
  const api = createStaffClient(mock.send);
  await api("getSession", {});
  await api("logoutStaff", { key: key() });
  const session = await api("loginStaff", {
    key: key(),
    body: { schema_version, username: "demo", password: "demo" },
  });
  expect(session.user).not.toBeNull();
  const lab = (await api("listLaboratories", {})).items.find((l) => l.roles.includes("teacher"))!;
  const scope = { lab: lab.id };
  const card = (await api("listContent", { path: scope })).items[0]!;
  const path = { id: card.item_id };
  const draft = await api("getDraft", { path });
  const revision = { schema_version, expected_revision: draft.revision };
  return { api, mock, path, scope, draft, revision };
}

describe("D1 scenario workflow on K5", () => {
  it("validates the saved revision, publishes once and keeps the assignment and previous version", async () => {
    const { api, path, scope, draft, revision } = await login();
    const assignment = await api("listAssignments", { path: scope });
    const previous = await api("getVersion", { path: { id: draft.published!.id } });
    const saved = await api("saveDraft", {
      path,
      key: key(),
      body: { ...revision, source_yaml: draft.source_yaml + "\n" },
    });
    const body = { schema_version, expected_revision: saved.revision };
    const report = await api("validateDraft", { path, key: key(), body });
    expect(report).toMatchObject({ revision: saved.revision, diagnostics: [] });
    const command = { path, key: key(), body: { ...body, comment: "Проверено" } };
    const [first, second] = await Promise.all([
      api("publishDraft", command),
      api("publishDraft", command),
    ]);
    expect(first).toEqual(second);
    expect(first.comment).toBe(command.body.comment);
    expect(first.reference.sha256).not.toBe(previous.reference.sha256);
    expect((await api("listVersions", { path })).items).toEqual([
      first.reference,
      previous.reference,
    ]);
    const restore = { path: { id: previous.reference.id }, key: key(), body };
    const restored = await api("restoreDraft", restore);
    expect(restored).toMatchObject({
      source_yaml: previous.source_yaml,
      revision: saved.revision + 1,
      published: first.reference,
    });
    expect(await api("restoreDraft", restore)).toEqual(restored);
    expect(await api("getVersion", { path: { id: first.reference.id } })).toEqual(first);
    expect(await api("listAssignments", { path: scope })).toEqual(assignment);
  });

  it("rechecks access on a retry, a direct write, validation, publication and restoration", async () => {
    const { mock, api, draft, path, revision } = await login();
    const save = { path, key: key(), body: { ...revision, source_yaml: draft.source_yaml } };
    const saved = await api("saveDraft", save);
    const body = { schema_version, expected_revision: saved.revision };
    mock.setEditable(false);
    const forbidden = { status: 403, problem: { code: "forbidden" } };
    await expect(api("saveDraft", save)).rejects.toMatchObject(forbidden);
    await expect(
      api("saveDraft", {
        path,
        key: key(),
        body: { ...body, source_yaml: "не должно сохраниться" },
      }),
    ).rejects.toMatchObject(forbidden);
    await expect(api("validateDraft", { path, key: key(), body })).rejects.toMatchObject(forbidden);
    await expect(
      api("publishDraft", {
        path,
        key: key(),
        body: { ...body, comment: "нет прав" },
      }),
    ).rejects.toMatchObject(forbidden);
    await expect(
      api("restoreDraft", {
        path: { id: draft.published!.id },
        key: key(),
        body,
      }),
    ).rejects.toMatchObject(forbidden);
    expect(await api("getDraft", { path })).toEqual({ ...saved, editable: false });
    mock.setEditable(true);
    expect(await api("saveDraft", save)).toEqual(saved);
  });

  it("rejects publication and restore if the draft changed after validation", async () => {
    const { mock, api, draft, path, revision } = await login();
    await api("validateDraft", { path, key: key(), body: revision });
    mock.concurrentEdit();
    const conflict = { status: 409, problem: { code: "revision_conflict" } };
    await expect(
      api("publishDraft", {
        path,
        key: key(),
        body: { ...revision, comment: "старая ревизия" },
      }),
    ).rejects.toMatchObject(conflict);
    await expect(
      api("restoreDraft", {
        path: { id: draft.published!.id },
        key: key(),
        body: revision,
      }),
    ).rejects.toMatchObject(conflict);
    const current = await api("getDraft", { path });
    expect(current.revision).toBe(draft.revision + 1);
    expect(current.source_yaml).toContain("Изменено в другой вкладке");
    expect((await api("listVersions", { path })).items).toEqual([draft.published]);
  });
});


describe("Review regressions for the scenario editor", () => {
  it("accepts a Windows copy of the reference and exports LF", async () => {
    const { api, path, revision, draft } = await login();
    const windows = draft.source_yaml.replace(/\n/g, "\r\n");
    expect(normalizeYaml(windows)).toEqual(draft.source_yaml);
    const command = createDraftCommands(api);
    const saved = await command("saveDraft", { path, body: { ...revision, source_yaml: windows } });
    const body = { schema_version, expected_revision: saved.revision };
    expect((await command("validateDraft", { path, body })).diagnostics).toEqual([]);
    expect((await command("publishDraft", { path, body: { ...body, comment: "LF" } })).reference).toBeDefined();
  });

  it("keeps a lost publication key across revalidation, then retires it", async () => {
    const { mock, path, revision } = await login();
    const keys: string[] = [];
    const api = createStaffClient(async (url, init) => {
      const response = await mock.send(url, init);
      if (String(init?.body).includes("retry-test")) {
        keys.push(new Headers(init?.headers).get("Idempotency-Key")!);
        if (keys.length === 1) throw Error("lost reply");
      }
      return response;
    });
    await api("getSession", {});
    const command = createDraftCommands(api);
    const input = { path, body: { ...revision, comment: "retry-test" } };
    const before = (await api("listVersions", { path })).items.length;
    await expect(command("publishDraft", input)).rejects.toThrow("lost reply");
    mock.setEditable(false);
    await expect(command("publishDraft", input)).rejects.toMatchObject({ status: 403 });
    mock.setEditable(true);
    await command("validateDraft", { path, body: revision });
    await command("publishDraft", input);
    expect(keys.slice(0, 3)).toEqual([keys[0], keys[0], keys[0]]);
    expect((await api("listVersions", { path })).items).toHaveLength(before + 1);
    await command("publishDraft", input);
    expect(keys[3]).not.toBe(keys[0]);
  });

  it("refreshes after a failed GET and leaves the next save to the user", async () => {
    const { mock, path, revision } = await login();
    const requests: string[] = [];
    const api = createStaffClient(async (url, init) => {
      requests.push(String(url));
      if (requests.length === 2) return Response.json({ code: "unauthenticated" }, { status: 401 });
      return mock.send(url, init);
    });
    await api("getSession", {});
    await expect(api("listVersions", { path })).rejects.toMatchObject({ status: 401 });
    expect(requests).toHaveLength(3);
    expect(requests[2]).toEqual(requests[0]);
    const saved = await createDraftCommands(api)("saveDraft", {
      path, body: { ...revision, source_yaml: "edited" },
    });
    expect(saved.source_yaml).toBe("edited");
  });

  it("recovers on manual save if the automatic session refresh was offline", async () => {
    const { mock, path, revision } = await login();
    const methods: string[] = [];
    const api = createStaffClient(async (url, init) => {
      methods.push(init!.method!);
      if (methods.length === 2) return Response.json({ code: "unauthenticated" }, { status: 401 });
      if (methods.length === 3) throw Error("offline");
      return mock.send(url, init);
    });
    await api("getSession", {});
    await expect(api("getDraft", { path })).rejects.toThrow("offline");
    const saved = await createDraftCommands(api)("saveDraft", {
      path, body: { ...revision, source_yaml: "local edits" },
    });
    expect(saved.source_yaml).toBe("local edits");
    expect(methods).toEqual(["GET", "GET", "GET", "GET", "PUT"]);
  });

  it.each([401, 403])("refreshes session after HTTP %i without replaying a write", async status => {
    const { mock, path, revision } = await login();
    const methods: string[] = [];
    const api = createStaffClient(async (url, init) => {
      methods.push(init!.method!);
      if (methods.length === 2)
        return Response.json({ code: status === 401 ? "unauthenticated" : "csrf_failed" }, { status });
      return mock.send(url, init);
    });
    await api("getSession", {});
    const command = createDraftCommands(api);
    await expect(command("validateDraft", { path, body: revision })).rejects.toMatchObject({ status });
    expect(methods).toEqual(["GET", "POST", "GET"]);
    await command("validateDraft", { path, body: revision });
  });
});
