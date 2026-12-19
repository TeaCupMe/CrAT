import { describe, expect, it } from "vitest";
import { createStaffClient, type Schema } from "./client";
import { roleCommand, roleIssue, sameRoles, type Member } from "./memberRoles";

const lab: Schema["Laboratory"] = {
  schema_version: "1.0", id: crypto.randomUUID(), name: "Lab", roles: ["admin"],
  permissions: ["manage_members"], revision: 5,
};
const member: Member = {
  schema_version: "1.0", staff_id: crypto.randomUUID(), name: "Ada", roles: ["teacher"], revision: 2,
};
const id = member.staff_id;
const signal = new AbortController().signal;

async function connected(send: typeof fetch) {
  const api = createStaffClient(async (url, init) => {
    if (String(url).endsWith("/session")) return Response.json({ csrf_token: "csrf" });
    expect(url).toBe("/api/v1/staff/laboratories/" + lab.id + "/members/" + id);
    expect(init?.method).toBe("PUT");
    expect(new Headers(init?.headers).get("X-CSRF-Token")).toBe("csrf");
    return send(url, init);
  });
  await api("getSession", {});
  return roleCommand(api, lab);
}

describe("staff membership", () => {
  it("uses revision zero for an invitation and the member's revision for an explicit revocation", async () => {
    const commands: Schema["SetRoles"][] = [];
    const save = await connected(async (_, init) => {
      const body = JSON.parse(String(init?.body));
      commands.push(body);
      return Response.json({ ...member, roles: body.roles, revision: body.expected_revision + 1 });
    });
    await save(id, undefined, ["teacher"], "  Курс  ", signal);
    await save(id, member, [], "Конец курса", signal);
    expect(commands).toEqual([
      { schema_version: "1.0", expected_revision: 0, roles: ["teacher"], reason: "Курс" },
      { schema_version: "1.0", expected_revision: 2, roles: [], reason: "Конец курса" },
    ]);
  });

  it("refuses unprivileged, empty, duplicate, unchanged and misdirected requests locally", async () => {
    let count = 0;
    const api = createStaffClient(async () => { count++; return Response.json({ csrf_token: "csrf" }); });
    await api("getSession", {});
    const save = roleCommand(api, lab);
    await expect(roleCommand(api, { ...lab, permissions: [] })(id, member, [], "A", signal)).rejects.toThrow();
    await expect(save(id, undefined, [], "A", signal)).rejects.toThrow();
    await expect(save(id, member, ["engineer", "engineer"], "A", signal)).rejects.toThrow();
    await expect(save(id, member, ["teacher"], "A", signal)).rejects.toThrow();
    await expect(save(id, member, ["engineer"], " ", signal)).rejects.toThrow();
    await expect(save(crypto.randomUUID(), member, ["engineer"], "A", signal)).rejects.toThrow();
    await expect(save("bad", undefined, ["admin"], "A", signal)).rejects.toThrow();
    expect(sameRoles(["engineer", "teacher"], ["teacher", "engineer"])).toBe(true);
    expect(count).toBe(1);
  });

  it.each([
    ["revision_conflict", "Обновите список"],
    ["last_lab_admin", "должен остаться администратор"],
  ])("distinguishes %s and never repeats the change automatically", async (code, text) => {
    let calls = 0;
    const save = await connected(async () => {
      calls++;
      return Response.json({ code }, { status: 409 });
    });
    expect(await save(id, { ...member, roles: ["admin"] }, [], "A", signal).catch(roleIssue)).toContain(text);
    expect(calls).toBe(1);
  });

  it("reuses the same key on an explicit retry and checks the returned UUID", async () => {
    const keys: string[] = [];
    const save = await connected(async (_, init) => {
      keys.push(new Headers(init?.headers).get("Idempotency-Key")!);
      if (keys.length === 1) throw Error("lost");
      return Response.json({ ...member, revision: 3, roles: [], staff_id: crypto.randomUUID() });
    });
    await expect(save(id, member, [], "A", signal)).rejects.toThrow("lost");
    await expect(save(id, member, [], "A", signal)).rejects.toThrow(/другому изменению/);
    expect(keys[0]).toBeTruthy();
    expect(keys[1]).toBe(keys[0]);
  });
});
