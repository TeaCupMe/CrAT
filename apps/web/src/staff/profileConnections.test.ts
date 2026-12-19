import { describe, expect, it, vi } from "vitest";
import { parse } from "yaml";
import source from "../../../../examples/profiles/bluepill_basic.yaml?raw";
import { createStaffClient, type Schema } from "./client";
import { localDemo, type Bench } from "./benchControl";
import { connections, readDiagram } from "./profileConnections";

const profile: Schema["HardwareProfile"] = parse(source);
const reference = { id: "published", version: 2, sha256: "a".repeat(64) };
const bench: Bench = {
  schema_version: "1.0", id: "virtual", name: "Test", state: "BUSY",
  profile: reference, last_seen: null, instruments: [], revision: 4,
};
const lab: Schema["Laboratory"] = {
  schema_version: "1.0", id: "lab", name: "Lab", roles: ["engineer"],
  permissions: ["manage_benches"], revision: 1,
};
const signal = new AbortController().signal;
const snapshot = { bench_id: bench.id, reference, profile, drain_run_id: null };

describe("logical bench profile", () => {
  it("shows UART crossing, bidirectional SWDIO and GPIO directions relative to the DUT", () => {
    const lines = connections(profile);
    expect(lines).toHaveLength(13);
    const pin = (name: string) => lines.find((l) => l.pin === name);
    expect(pin("PA9")).toEqual({ endpoint: "USART1", pin: "PA9", name: "serial", signal: "TX", port: "RX", direction: "output" });
    expect(pin("PA10")).toMatchObject({ signal: "RX", port: "TX", direction: "input" });
    expect(pin("PA13")).toMatchObject({ port: "SWDIO", direction: "both" });
    expect(pin("PA14")).toMatchObject({ port: "SWCLK", direction: "input" });
    expect(pin("NRST")).toMatchObject({ name: "probe", direction: "input" });
    expect(pin("PA0")).toMatchObject({ port: "BCM12", direction: "input" });
    expect(pin("PA5")).toMatchObject({ port: "BCM27", direction: "output" });
    expect(() => connections({ ...profile, instruments: {} })).toThrow();
  });

  it("requires bench management and the expected immutable profile reference", async () => {
    const send = vi.fn(async () => Response.json(snapshot));
    const api = createStaffClient(send);
    for (const denied of [{ ...lab, id: localDemo }, { ...lab, permissions: [] }])
      await expect(readDiagram(api, denied, bench, signal)).rejects.toThrow();
    expect(send).not.toHaveBeenCalled();
    const loaded = await readDiagram(api, lab, bench, signal);
    expect(send).toHaveBeenCalledWith("/api/v1/staff/benches/virtual/profile", expect.anything());
    expect(loaded.lines).toHaveLength(13);
    for (const wrong of [
      { bench_id: "other" }, { reference: { ...reference, version: 1 } },
      { reference: { ...reference, id: "other" } }, { reference: { ...reference, sha256: "b".repeat(64) } },
    ]) {
      send.mockImplementationOnce(async () => Response.json({ ...snapshot, ...wrong }));
      await expect(readDiagram(api, lab, bench, signal)).rejects.toThrow();
    }
  });
});
