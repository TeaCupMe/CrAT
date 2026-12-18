import { describe, expect, it } from "vitest";
import { createStaffClient } from "./client";
import { createStaffMock } from "./mock";
import { readStaff } from "./session";
import { staffRoutes } from "../generated/staffRoutes";

const signal = new AbortController().signal;
const login = { username: "demo", password: "demo" };

describe("S1 live session flow", () => {
  it("recovers the anonymous CSRF token after invalid credentials and clears the session at logout", async () => {
    const api = createStaffClient(createStaffMock().send);
    await readStaff(api, signal);
    expect((await readStaff(api, signal, "logout")).user).toBeNull();
    const rejected = await readStaff(api, signal, { ...login, password: "wrong" });
    expect(rejected.warning).toContain("Проверьте");
    expect(rejected.labs).toEqual([]);
    const accepted = await readStaff(api, signal, login);
    expect(accepted.user).toBeTruthy();
    expect(accepted.labs).toHaveLength(3);
    expect(accepted).not.toHaveProperty("csrf_token");
    expect((await readStaff(api, signal, "logout")).labs).toEqual([]);
  });

  it("does not replay a login after a lost response and reads all memberships", async () => {
    const mock = createStaffMock();
    let submissions = 0;
    const api = createStaffClient(async (url, init) => {
      const reply = await mock.send(url, init);
      if (init?.method === "POST" && url === staffRoutes.loginStaff.path) {
        submissions++;
        throw Error("lost response");
      }
      if (String(url).startsWith(staffRoutes.listLaboratories.path)) {
        const { items } = await reply.json();
        const next = String(url).endsWith("?cursor=rest");
        return Response.json({
          schema_version: "1.0",
          items: next ? items.slice(1) : items.slice(0, 1),
          next_cursor: next ? null : "rest",
        });
      }
      return reply;
    });
    await readStaff(api, signal);
    await readStaff(api, signal, "logout");
    const result = await readStaff(api, signal, login);
    expect(result.user).toBeTruthy();
    expect(result.labs).toHaveLength(3);
    expect(submissions).toBe(1);
  });

  it("discards partial results if the cookie expires between pages", async () => {
    const mock = createStaffMock();
    let expired = false;
    const api = createStaffClient(async (url, init) => {
      if (url === staffRoutes.listLaboratories.path) {
        return Response.json({ items: [{ name: "private" }], next_cursor: "last" });
      }
      if (String(url).endsWith("?cursor=last")) {
        expired = true;
        return Response.json({ code: "unauthenticated" }, { status: 401 });
      }
      if (expired)
        return Response.json({
          user: null,
          expires_at: "2099-01-01T00:00:00Z",
          csrf_token: "fresh",
        });
      return mock.send(url, init);
    });
    const result = await readStaff(api, signal);
    expect(result.user).toBeNull();
    expect(result.labs).toEqual([]);
    expect(result.warning).toContain("Сеанс изменился");
  });
});

describe("S1 laboratory directory", () => {
  const first = { staff_id: crypto.randomUUID(), name: "Елена", roles: ["admin"] };
  const second = { staff_id: crypto.randomUUID(), name: "Мария", roles: ["engineer", "teacher"] };

  async function directory(last: () => Response) {
    const mock = createStaffMock();
    const requests: string[] = [];
    const api = createStaffClient(async (url, init) => {
      if (!String(url).includes("/members")) return mock.send(url, init);
      requests.push(String(url));
      expect(init?.method).toBe("GET");
      return requests.length === 1
        ? Response.json({ items: [first], next_cursor: "opaque/+" })
        : last();
    });
    const { labs, members } = await readStaff(api, signal);
    expect(members).toBeUndefined();
    const admin = labs.find(l => l.permissions.includes("manage_members"))!;
    const other = labs.find(l => !l.permissions.includes("manage_members"))!;
    const denied = await readStaff(api, signal, { membersOf: other.id });
    expect(denied.members).toBeUndefined();
    expect(denied.warning).toContain("недоступен");
    expect(requests).toEqual([]);
    const result = await readStaff(api, signal, { membersOf: admin.id });
    const path = staffRoutes.listMembers.path.replace("{lab}", admin.id);
    expect(requests).toEqual([path, path + "?cursor=opaque%2F%2B"]);
    return { result, admin };
  }

  it("loads all members only for the selected authorized laboratory", async () => {
    const { result, admin } = await directory(() => Response.json({ items: [second], next_cursor: null }));
    expect(result.members).toEqual({ lab: admin.id, items: [first, second] });
    expect(result.warning).toBeUndefined();
  });

  it.each([401, 403, 404])("discards every member on HTTP %i between pages", async status => {
    const { result } = await directory(() => Response.json({ code: "forbidden" }, { status }));
    expect(result.members).toBeUndefined();
    expect(result.warning).toBeTruthy();
    if (status === 401) expect(result.labs).toEqual([]);
  });

  it("rejects repeated cursors instead of loading a page forever", async () => {
    const { result } = await directory(() => Response.json({ items: [second], next_cursor: "opaque/+" }));
    expect(result.members).toBeUndefined();
    expect(result.warning).toContain("список участников");
  });
});
