import { describe, expect, it, vi } from "vitest";
import { defaults, overview, preference } from "./benchFilters";
import type { Bench } from "./benchControl";
import { piReport, readPiReport } from "./piReport";

const base: Bench = {
  id: "b10", name: "Стенд 10", state: "READY", schema_version: "1.0", last_seen: "2026-12-20T09:00:00Z",
  profile: { id: "profile", version: 7, sha256: "f".repeat(64) }, revision: 4,
  instruments: [
    { instrument: "serial", driver: "usb_uart", driver_version: "3.0", channels: ["USART1"], status: "AVAILABLE" },
    { instrument: "gpio", driver: "rpi_gpio", driver_version: "2.0", channels: ["BCM27"], status: "FAILED" },
  ],
};
const items: Bench[] = [
  base, { ...base, id: "b2", name: "Стенд 2", state: "BUSY", last_seen: "2026-12-20T09:01:00Z" },
  { ...base, id: "b3", name: "Стенд 3", state: "UNREGISTERED", last_seen: null, instruments: [] },
];

describe("bench overview", () => {
  it("combines hardware, device and bench filters without matching channels on an excluded device", () => {
    expect(overview(items, [], { ...defaults, state: "READY", search: "усы" })).toEqual([]);
    expect(overview(items, [], { ...defaults, state: "READY", search: "BCM27 rpi_Gpio стенд" })).toEqual([base]);
    expect(overview(items, [], { ...defaults, equipment: "AVAILABLE", search: "BCM27" })).toEqual([]);
    expect(overview(items, [], { ...defaults, equipment: "unknown" })).toEqual([items[2]]);
    expect(overview(items, [], { ...defaults, search: "usart1 3.0" })).toHaveLength(2);
  });
  it("orders naturally without mutating the server result, and always puts unknown times last", () => {
    expect(overview(items, [], defaults).map((b) => b.id)).toEqual(["b2", "b3", "b10"]);
    expect(overview(items, [], { ...defaults, sort: "last_seen", desc: true }).map((b) => b.id)).toEqual(["b2", "b10", "b3"]);
    expect(overview(items, [], { ...defaults, sort: "instruments" })[0]?.id).toBe("b3");
    expect(items[0]).toBe(base);
  });
  it("stores the view only, scoped to actor and lab, and tolerates blocked storage", () => {
    const bag = new Map();
    try {
      vi.stubGlobal("localStorage", { getItem: bag.get.bind(bag), setItem: bag.set.bind(bag) });
      preference("teacher", "lab").save("table");
      expect(preference("teacher", "lab").read()).toBe("table");
      expect(preference("teacher", "other").read()).toBe("cards");
      expect(preference("engineer", "lab").read()).toBe("cards");
      expect([...bag.values()]).toEqual(["table"]);
      vi.stubGlobal("localStorage", undefined);
      preference("teacher", "lab").save("table");
      expect(preference("teacher", "lab").read()).toBe("cards");
    } finally { vi.unstubAllGlobals(); }
  });
});

const candidate = { status: "candidate", channels: [], issues: [] };
const input = {
  schema: "crat.runner.pi-diagnostics/1", ok: true, dut_verified: false, admission: "requires_engineer",
  host: { model: "Raspberry Pi 3 Model B Rev 1.2", os: ["ubuntu", "24.04"], machine: "aarch64",
    bits: 64, python: "3.12.4", service_account: true },
  dependencies: { JLinkExe: "arm64_elf", libjlinkarm: "arm64_elf", libusb: "arm64_elf",
    libgpiod: "missing", pyserial: "3.5" },
  inventory: { usb_access: { probe: { path: "/dev/bus/usb/002/006" } }, serial: "SECRET" },
  instruments: { probe: candidate, serial: candidate, gpio: { ...candidate, channels: ["BCM27"] } },
  problems: [], warnings: [], jlink_verification: "matched", snapshot_matches: true,
};
describe("local Pi diagnostics", () => {
  it("projects a passive report without network, device numbers, filenames or arbitrary fields", async () => {
    const fetch = vi.fn();
    try {
      vi.stubGlobal("fetch", fetch);
      const malicious = { ...input, token: "SECRET", profile: "SECRET", bindings: ["SECRET"],
        instruments: { ...input.instruments, probe: { ...candidate, channels: ["SECRET", "ttyACM0"] }, SECRET: {} },
        dependencies: { ...input.dependencies, pyserial: "SECRET" } };
      const result = await readPiReport(new Blob([JSON.stringify(malicious)]));
      expect(result.ok).toBe(true);
      expect(result.instruments[2]?.channels).toEqual(["BCM27"]);
      expect(JSON.stringify(result)).not.toMatch(/SECRET|bus\/usb|ttyACM0/);
      expect(fetch).not.toHaveBeenCalled();
    } finally { vi.unstubAllGlobals(); }
  });

  it("distinguishes early failure, correct mappings with missing dependencies, and instrument denial", () => {
    const early = piReport({ ...input, ok: false, snapshot_matches: undefined, host: {}, dependencies: {},
      instruments: {}, problems: ["privileged_user"] });
    expect(early.problems[0]).toContain("root");
    const dependency = piReport({ ...input, ok: false, dependencies: { ...input.dependencies, JLinkExe: "missing" },
      problems: ["JLinkExe_missing"] });
    expect(dependency.matched).toBe(true);
    expect(dependency.problems[0]).toContain("JLinkExe");
    const denied = piReport({ ...input, ok: false, snapshot_matches: false,
      problems: ["probe_access_denied", "SECRET", "constructor", "toString", "__proto__"],
      instruments: { ...input.instruments, probe: { status: "excluded", channels: [], issues: ["access_unavailable", "SECRET"] } } });
    expect(denied.problems[0]).toContain("Нет доступа");
    expect(denied.instruments[0]?.candidate).toBe(false);
    expect(JSON.stringify(denied)).not.toMatch(/SECRET|constructor|toString|__proto__/);
  });

  it("rejects admissions, partial successes, contradictory data, malformed UTF-8 and oversized files", async () => {
    for (const patch of [
      { schema: "crat.bench.inventory/1" }, { ok: "true" }, { admission: "ready" }, { dut_verified: true },
      { instruments: {} }, { problems: ["privileged_user"] }, { host: {} }, { snapshot_matches: false },
      { jlink_verification: "constructor" }, { dependencies: {} },
    ]) expect(() => piReport({ ...input, ...patch })).toThrow();
    for (const file of [new Blob(["{}"]), new Blob([new Uint8Array([0xff])]), new Blob([new Uint8Array(1048577)])])
      await expect(readPiReport(file)).rejects.toThrow();
  });
});
