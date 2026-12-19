import { describe, expect, it } from "vitest";
import { createStaffClient, type Schema } from "./client";
import {
  allowedCommands, canConfigure, canInvite, configureBenches, invite, inviteDeadline, localDemo,
  mayManage, readBenches, readOperation, requestCommand, usableProfile, type Bench, type Profile,
} from "./benchControl";

const lab: Schema["Laboratory"] = {
  schema_version: "1.0", id: crypto.randomUUID(), name: "Lab", roles: ["engineer"],
  permissions: ["test_run", "manage_benches"], revision: 1,
};
const teacher: typeof lab = { ...lab, roles: ["teacher"], permissions: ["test_run"] };
const ref = { id: crypto.randomUUID(), version: 4, sha256: "a".repeat(64) };
const profile: Profile = {
  schema_version: "1.0", name: "F411", kind: "hardware_profile", visibility: "LABORATORY",
  item_id: crypto.randomUUID(), published: ref, revision: 8, updated_at: "2026-12-01T00:00:00Z", editable: true,
};
const bench: Bench = {
  schema_version: "1.0", id: crypto.randomUUID(), name: "virtual", state: "UNREGISTERED",
  profile: ref, last_seen: null, instruments: [], revision: 7,
};
const signal = new AbortController().signal;

describe("U2 virtual benches", () => {
  it("shows all pages to a teacher without reading profiles or issuing writes", async () => {
    const seen: string[] = [];
    const api = createStaffClient(async (url) => {
      seen.push(String(url));
      return Response.json({ items: [bench], next_cursor: seen.length === 1 ? "next" : null });
    });
    const list = await readBenches(api, teacher, signal);
    expect(list.items).toHaveLength(2);
    expect(list.profiles).toEqual([]);
    expect(seen[1]).toBe(seen[0] + "?cursor=next");
    await expect(invite(api, teacher, bench, signal)).rejects.toThrow();
    await expect(configureBenches(api)(teacher, "abc", ref.id, [profile])).rejects.toThrow();
    await expect(requestCommand(api, teacher, { ...bench, state: "READY" }, "maintenance", "A", signal)).rejects.toThrow();
    expect(seen).toHaveLength(2);
    expect(mayManage({ ...lab, id: localDemo })).toBe(false);
  });

  it("allows only published, non-private profiles in the laboratory catalog", () => {
    expect(usableProfile(profile)).toBe(true);
    expect(usableProfile({ ...profile, visibility: "GLOBAL" })).toBe(true);
    expect(usableProfile({ ...profile, visibility: "PRIVATE" })).toBe(false);
    expect(usableProfile({ ...profile, kind: "hardware_requirements" })).toBe(false);
    expect(usableProfile({ ...profile, published: null })).toBe(false);
  });

  it("separates the 60 second display limit from the earlier server deadline", () => {
    const instant = Date.parse("2026-12-19T10:00:00Z");
    expect(inviteDeadline("2026-12-19T10:10:00Z", instant)).toBe(instant + 60000);
    expect(inviteDeadline("2026-12-19T10:00:03Z", instant)).toBe(instant + 3000);
    expect(inviteDeadline("2026-12-19T09:59:59Z", instant)).toBeLessThan(instant);
    expect(inviteDeadline("invalid", instant)).toBe(instant);
  });

  it("does not auto-retry an invitation after a lost response or an existing invitation", async () => {
    const keys: string[] = [];
    const api = createStaffClient(async (url, init) => {
      if (String(url).endsWith("/session")) return Response.json({ csrf_token: "csrf" });
      expect(String(url)).toBe("/api/v1/staff/benches/" + bench.id + "/registration-tokens");
      const headers = new Headers(init?.headers);
      expect(headers.get("X-CSRF-Token")).toBe("csrf");
      expect(JSON.parse(String(init?.body))).toEqual({ schema_version: "1.0", expected_revision: 7 });
      keys.push(headers.get("Idempotency-Key")!);
      throw Error("lost");
    });
    await api("getSession", {});
    await expect(invite(api, lab, bench, signal)).rejects.toThrow("lost");
    expect(keys).toHaveLength(1);
    await expect(invite(api, lab, { ...bench, problem: "pending" }, signal)).rejects.toThrow();
    expect(keys).toHaveLength(1);
    await expect(invite(api, lab, bench, signal)).rejects.toThrow("lost");
    expect(keys[0]).not.toBe(keys[1]);
  });

  it("replays an uncertain configuration, pins the profile and carries the revision on updates", async () => {
    const keys: string[] = [];
    const api = createStaffClient(async (url, init) => {
      if (String(url).endsWith("/session")) return Response.json({ csrf_token: "csrf" });
      keys.push(new Headers(init?.headers).get("Idempotency-Key")!);
      const body = JSON.parse(String(init?.body));
      expect(body.profile_version_id).toBe(ref.id);
      if (init?.method === "PUT") expect(body.expected_revision).toBe(bench.revision);
      if (keys.length === 1) throw Error("lost");
      return Response.json(bench);
    });
    await api("getSession", {});
    const save = configureBenches(api);
    await expect(save(lab, "virtual", ref.id, [profile])).rejects.toThrow("lost");
    await save(lab, "virtual", ref.id, [profile]);
    await save(lab, "virtual", ref.id, [profile], bench);
    expect(keys[0]).toBe(keys[1]);
    expect(keys[2]).not.toBe(keys[1]);
    await expect(save(lab, "wrong", "private", [profile])).rejects.toThrow();
    expect(keys).toHaveLength(3);
  });

  it("blocks changes during a run and obtains the result from the requested operation", async () => {
    expect(canInvite(bench)).toBe(true);
    expect(canConfigure({ ...bench, state: "BUSY" })).toBe(false);
    expect(canConfigure({ ...bench, state: "MAINTENANCE" })).toBe(true);
    expect(allowedCommands("BUSY")).toEqual([]);
    expect(allowedCommands("UNREGISTERED")).toEqual([]);
    expect(allowedCommands("MAINTENANCE")).toEqual(["resume"]);
    const ready = { ...bench, state: "READY" as const };
    const api = createStaffClient(async (url, init) => {
      if (String(url).endsWith("/session")) return Response.json({ csrf_token: "csrf" });
      if (init?.method === "POST") {
        expect(JSON.parse(String(init?.body))).toEqual({
          schema_version: "1.0", action: "self_test", reason: "check", expected_revision: 7,
        });
        return Response.json({ id: "op", status: "PENDING" }, { status: 202 });
      }
      return Response.json({ id: "op", status: "SUCCEEDED" });
    });
    await api("getSession", {});
    await expect(requestCommand(api, lab, ready, "self_test", " ", signal)).rejects.toThrow();
    const op = await requestCommand(api, lab, ready, "self_test", " check ", signal);
    expect(op.status).toBe("PENDING");
    await expect(readOperation(api, "wrong", signal)).rejects.toThrow();
    expect((await readOperation(api, op.id, signal)).status).toBe("SUCCEEDED");
  });
});
