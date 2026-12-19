import { describe, expect, it, vi } from "vitest";
import { createStaffClient, type Schema } from "./client";
import { localDemo, type Profile } from "./benchControl";
import { canEnroll, enrollMonitor, prepareMonitor, readMonitors, type Monitor } from "./piEnrollment";

const lab: Schema["Laboratory"] = {
  schema_version: "1.0", id: "lab", name: "Lab", roles: ["engineer"], permissions: ["manage_benches"], revision: 1,
};
const profile: Profile = {
  schema_version: "1.0", name: "F411", kind: "hardware_profile", visibility: "LABORATORY",
  item_id: "p", published: { id: "v", version: 1, sha256: "a".repeat(64) }, revision: 1,
  updated_at: "2026-12-01T00:00:00Z", editable: true,
};
const monitor: Monitor = {
  schema_version: "1.0", bench_id: "pi", name: "Pi", profile: profile.published, revision: 7,
  state: "UNREGISTERED", registered: false, invitation_pending: false, online: false, last_seen: null, instruments: [],
};
const signal = new AbortController().signal;

describe("passive Pi observation", () => {
  it("never submits a monitor action without management, a published shared profile and eligible enrollment", async () => {
    const send = vi.fn();
    const api = createStaffClient(send);
    const create = prepareMonitor(api);
    for (const actor of [{ ...lab, id: localDemo }, { ...lab, permissions: [] }]) {
      await expect(readMonitors(api, actor, signal)).rejects.toThrow();
      await expect(create(actor, "Pi", "v", [profile], signal)).rejects.toThrow();
      await expect(enrollMonitor(api, actor, monitor, signal)).rejects.toThrow();
    }
    await expect(create(lab, "Pi", "v", [{ ...profile, visibility: "PRIVATE" }], signal)).rejects.toThrow();
    expect(canEnroll({ ...monitor, registered: true })).toBe(false);
    await expect(enrollMonitor(api, lab, { ...monitor, invitation_pending: true }, signal)).rejects.toThrow();
    expect(send).not.toHaveBeenCalled();
  });

  it("separates monitor creation and single-use keys from virtual registration", async () => {
    const keys = new Set<string>();
    const api = createStaffClient(async (url, options) => {
      if (String(url).endsWith("/session")) return Response.json({ csrf_token: "csrf" });
      expect(options?.method).toBe("POST");
      const headers = new Headers(options?.headers);
      expect(headers.get("X-CSRF-Token")).toBe("csrf");
      keys.add(headers.get("Idempotency-Key")!);
      const body = JSON.parse(String(options?.body));
      if (String(url) === "/api/v1/staff/laboratories/lab/monitors") {
        expect(body).toEqual({ schema_version: "1.0", name: "Pi", profile_version_id: "v" });
        return Response.json(monitor);
      }
      expect(String(url)).toBe("/api/v1/staff/benches/pi/monitor-registration-tokens");
      expect(body).toEqual({ schema_version: "1.0", expected_revision: 7 });
      return Response.json({ token: "once", expires_at: new Date(Date.now() + 600000).toISOString() });
    });
    await api("getSession", {});
    const created = await prepareMonitor(api)(lab, " Pi ", "v", [profile], signal);
    const invitation = await enrollMonitor(api, lab, created, signal);
    expect(invitation.deadline).toBeLessThanOrEqual(Date.now() + 60000);
    expect(keys.size).toBe(2);
  });

  it("reads last-known offline inventory separately, rejecting unknown presence values or impossible live reports", async () => {
    const offline = {
      ...monitor, state: "OFFLINE", registered: true, last_seen: "2026-12-19T12:00:00Z",
      instruments: [{ instrument: "serial", driver: "usb_uart", presence: "DETECTED" }],
    };
    const page = (item: unknown) => Response.json({ items: [item], next_cursor: null });
    const send = vi.fn(async () => page(offline));
    const api = createStaffClient(send);
    expect(await readMonitors(api, lab, signal)).toEqual([offline]);
    expect(send).toHaveBeenCalledWith("/api/v1/staff/laboratories/lab/monitors", expect.anything());
    send.mockImplementationOnce(async () => page({ ...monitor, online: true }));
    await expect(readMonitors(api, lab, signal)).rejects.toThrow();
    send.mockImplementationOnce(async () => page({ ...offline, instruments: [{ driver: "jlink", presence: "READY" }] }));
    await expect(readMonitors(api, lab, signal)).rejects.toThrow();
  });
});
