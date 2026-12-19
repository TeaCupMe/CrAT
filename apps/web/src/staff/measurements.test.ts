import { describe, expect, it, vi } from "vitest";
import { createStaffClient, type Schema } from "./client";
import { compareSource, readIndex, readWindow, validateIndex, fullWindow, type Source, type Index, type Page, type Fragment } from "./measurements";
import { alignedWindow, adjustWindow, edgeTimes, searchBytes, serialText, delta } from "./traceMath";
import { digitalVcd, exportTrace, summaryCsv } from "./traceExport";

const source: Source = { kind: "attempt", id: crypto.randomUUID() };
const test: Source = { kind: "test", id: crypto.randomUUID() };
const part: Fragment = {
  id: crypto.randomUUID(), test: "first_on", iteration: 1, measurement: "first_on.trace",
  start_ns: 100, end_ns: 500, channels: ["PA5"], clock: "monotonic",
  criteria_ids: ["stable"],
  metrics: [{ id: "GPIO", quantity: "rose", unit: null, value: true, uncertainty_ns: 2, status: "ok" }],
  limits: [{ criterion_id: null, metric_id: "GPIO", quantity: "stable_window", origin_ns: 100,
    min_ns: 55, max_ns: 200, min_inclusive: true, max_inclusive: false }],
};
const index: Index = {
  schema_version: "1.0", attempt_id: source.id, test_id: null, run_id: crypto.randomUUID(),
  evaluation_id: crypto.randomUUID(), scenario_sha256: "a".repeat(64), available: true,
  reason: null, fragments: [part],
};
const page: Page = {
  schema_version: "1.0", attempt_id: source.id, test_id: null, run_id: index.run_id,
  fragment_id: part.id, clock: part.clock, start_ns: part.start_ns, end_ns: part.end_ns,
  channels: [{ name: "PA5", initial: false, edges: [{ at_ns: 155, value: true }] }],
  uart: [], next_cursor: null,
};
const uart: Page["uart"] = [
  { at_ns: 115, direction: "tx", hex: "4f4e0d0a" },
  { at_ns: 210, direction: "rx", hex: "4f" },
  { at_ns: 220, direction: "rx", hex: "4b0d0a" },
];
const bounds = fullWindow(part);
const signal = new AbortController().signal;

describe("K5 measurement windows and ownership", () => {
  it("accepts only the selected physical run without a grade and exports distinct host blocks", async () => {
    const evidence: Schema["EvidenceRun"] = { mode: "physical", run_id: index.run_id, runner_version: "1.1",
      profile: { id: crypto.randomUUID(), sha256: "a".repeat(64), version: 1 },
      manifest_sha256: "b".repeat(64), accepted_at: new Date().toISOString() };
    const hardware = { ...source, evidence };
    const data = { ...index, evaluation_id: null };
    const blocks = [{ at_ns: 125, direction: "rx", hex: "4f" }, { at_ns: 125, direction: "rx", hex: "4b" }];
    const client = createStaffClient(async (url) => Response.json(
      String(url).endsWith("measurements") ? data : { ...page, channels: [], uart: blocks }));
    expect(() => validateIndex(source, data)).toThrow();
    expect(() => validateIndex(hardware, { ...data, run_id: crypto.randomUUID() })).toThrow();
    const live = await readIndex(client, hardware, signal);
    const json = await exportTrace(client, hardware, live, part.id, bounds, "window.json", signal);
    expect(JSON.parse(await json.text())).toMatchObject({
      mode: "physical", uart_calibrated: false, uart_rx: "host_block_timestamps", page: { uart: blocks },
    });
    const other = crypto.randomUUID();
    const virtual = createStaffClient(async () => Response.json({
      schema_version: "1.0", attempt_id: other, evaluation_id: index.evaluation_id,
      run_id: evidence.run_id, runs: [{ ...evidence, mode: "virtual" }],
    }));
    await expect(compareSource(virtual, hardware, other, signal)).rejects.toThrow("типа стенда");
  });
  it("never accepts a different test, attempt, run, unsafe time or missing bounds", async () => {
    expect(() => validateIndex(source, { ...index, attempt_id: "another" })).toThrow();
    expect(() => validateIndex(test, { ...index, attempt_id: null, test_id: test.id })).toThrow();
    for (const end_ns of [99, Number.MAX_SAFE_INTEGER + 1, NaN, 1.1]) {
      expect(() => validateIndex(source, { ...index, fragments: [{ ...part, end_ns }] })).toThrow();
    }
    const api = createStaffClient(async () => Response.json(index));
    await expect(readIndex(api, source, signal, { run_id: index.run_id, evaluation_id: "stale" })).rejects.toThrow("Отчёт изменился");
    const send = vi.fn();
    await expect(readWindow(createStaffClient(send), source, index, part, { ...bounds, to_ns: 501 }, signal)).rejects.toThrow();
    expect(send).not.toHaveBeenCalled();
  });

  it("uses TEST routes exclusively and keeps the full window across cursors", async () => {
    const fields = { attempt_id: null, test_id: test.id, run_id: test.id, evaluation_id: null };
    const calls: string[] = [];
    const api = createStaffClient(async (url) => {
      calls.push(String(url));
      if (calls.length === 1) return Response.json({ ...index, ...fields });
      if (calls.length === 2) return Response.json({ ...page, ...fields, next_cursor: "second" });
      return Response.json({ ...page, ...fields, channels: [
        { name: "PA5", initial: false, edges: [{ at_ns: 500, value: false }] },
      ] });
    });
    const current = await readIndex(api, test, signal);
    const loaded = await readWindow(api, test, current, current.fragments[0]!, bounds, signal);
    expect(loaded.channels[0]!.edges).toHaveLength(2);
    expect(calls[0]).toContain("/test-runs/" + test.id + "/measurements");
    expect(calls[1]).toBe(calls[0] + "/" + part.id + "?from_ns=100&to_ns=500");
    expect(calls[2]).toBe(calls[1] + "&cursor=second");
    expect(edgeTimes(loaded, ["PA5"])).toEqual([155, 500]);
    expect(edgeTimes(loaded, [])).toEqual([]);
  });

  it("rejects foreign pages, broken clocks, cursor loops, unordered events and invalid bytes", async () => {
    for (const changes of [
      { attempt_id: null }, { run_id: "other" }, { fragment_id: "other" }, { clock: "different" },
      { start_ns: 99 }, { end_ns: 400 }, { next_cursor: "again" },
      { channels: [{ name: "PA4", initial: false, edges: [] }] },
      { channels: [{ name: "PA5", initial: true, edges: [{ at_ns: 501, value: false }] }] },
      { uart: uart.slice().reverse() }, { uart: [{ ...uart[0], hex: "a" }] },
    ]) {
      const api = createStaffClient(async () => Response.json({ ...page, ...changes }));
      await expect(readWindow(api, source, index, part, bounds, signal)).rejects.toThrow();
    }
  });

  it("preserves integer times and aligns only the common portion by relative start", () => {
    const closer = adjustWindow(part, bounds, "in");
    expect(closer).toEqual({ from_ns: 200, to_ns: 400 });
    expect(adjustWindow(part, closer, "left")).toEqual({ from_ns: 100, to_ns: 300 });
    expect(adjustWindow(part, closer, "right")).toEqual({ from_ns: 300, to_ns: 500 });
    expect(adjustWindow(part, closer, "out")).toEqual(bounds);
    expect(alignedWindow(part, closer, { ...part, start_ns: 1000, end_ns: 1200 })).toEqual({ from_ns: 1100, to_ns: 1200 });
    expect(alignedWindow(part, closer, { ...part, start_ns: 1000, end_ns: 1099 })).toBeNull();
    expect(delta("100", "99")).toBe("-1");
    expect(delta("9007199254740992", "9007199254740993")).toBe("+1");
    expect(delta(true, false)).toBe("Отличается");
  });

  it("matches UART data across byte events but never across direction or nibbles", () => {
    expect(searchBytes(uart, "4F 4B")).toEqual(uart.slice(1));
    expect(searchBytes(uart, "0a4f")).toEqual([]);
    expect(searchBytes(uart, "f4")).toEqual([]);
    expect(searchBytes(uart, "0")).toBeNull();
    expect(serialText("4f4b0d0a", "ASCII")).toBe("OK\\r\\n");
    expect(serialText("4f4b0d0a", "HEX")).toBe("4F 4B 0D 0A");
    expect(serialText("0080", "Binary")).toBe("00000000 10000000");
  });

  it("escapes spreadsheet formulas, VCD identifiers and preserves signal timestamps", () => {
    const csv = summaryCsv({ ...index, fragments: [{ ...part, test: " =1+2", measurement: "@x,\n\"END" }] });
    expect(csv).toContain("' =1+2");
    expect(csv).toContain("'@x,\\x0a\"\"END");
    expect(csv.split("\r\n")).toHaveLength(3);
    const vcd = digitalVcd({ ...page, channels: [...page.channels, {
      name: "unsafe\n$end", initial: true, edges: [{ at_ns: 150, value: false }],
    }] });
    expect(vcd).toContain("c1_unsafe__end");
    expect(vcd).toContain("#100\n$dumpvars\n0c0\n1c1\n$end\n#150\n0c1\n#155\n1c0\n#500");
    expect(() => digitalVcd({ ...page, channels: [] })).toThrow();
  });

  it("rechecks permissions and evaluation identity for every export including cached metrics", async () => {
    for (const replacement of [null, { ...index, evaluation_id: "changed" }, { ...index, available: false }]) {
      const send = vi.fn(async () => replacement ? Response.json(replacement)
        : Response.json({ code: "not_found" }, { status: 404 }));
      for (const format of ["csv", "json", "vcd"] as const) {
        await expect(exportTrace(createStaffClient(send), source, index, part.id, bounds, format, signal)).rejects.toThrow();
      }
      expect(send).toHaveBeenCalledTimes(3);
    }
    const api = createStaffClient(async (url) => Response.json(String(url).endsWith("measurements") ? index : page));
    const vcd = await exportTrace(api, source, index, part.id, bounds, "vcd", signal);
    expect(await vcd.text()).toContain("#155");
    const json = await exportTrace(api, source, index, part.id, bounds, "json", signal);
    expect(JSON.parse(await json.text())).toEqual(index);
  });
});
