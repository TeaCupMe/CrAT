import type { StaffClient } from "./client";
import { readIndex, readWindow, TraceProblem, type Index, type Page, type Source, type WindowNs } from "./measurements";

function csvField(value: string | boolean | number | null) {
  // Quoting alone does not neutralize spreadsheet formulas. Keep line separators
  // and control characters visible without changing the raw JSON export.
  let text = String(value ?? "").replace(/[\x00-\x1f\x7f]/g, (c) =>
    "\\x" + c.charCodeAt(0).toString(16).padStart(2, "0"));
  if (/^\s*[=+@\-＝＋－＠]/u.test(text)) text = "'" + text;
  return '"' + text.replaceAll('"', '""') + '"';
}

export function summaryCsv(index: Index) {
  const lines = ["run_id,test,iteration,measurement,start_ns,end_ns,criteria,metric,quantity,value,unit,uncertainty_ns,status"];
  for (const part of index.fragments) {
    for (const metric of part.metrics.length ? part.metrics : [null]) {
      lines.push([
        index.run_id, part.test, part.iteration, part.measurement, part.start_ns, part.end_ns,
        part.criteria_ids.join(" "), metric?.id ?? null, metric?.quantity ?? null, metric?.value ?? null,
        metric?.unit ?? null, metric?.uncertainty_ns ?? null, metric?.status ?? null,
      ].map(csvField).join(","));
    }
  }
  return "\ufeff" + lines.join("\r\n") + "\r\n";
}

export function digitalVcd(page: Page) {
  if (!page.channels.length) throw new TraceProblem("В выбранном участке нет цифровых каналов.");
  const rows = ["$timescale 1 ns $end", "$scope module crat $end"];
  const initial: string[] = [];
  const events: { time: number; value: string }[] = [];
  page.channels.forEach((channel, i) => {
    const key = "c" + i;
    const name = channel.name.replace(/[^a-zA-Z0-9_]/g, "_").slice(0, 64);
    rows.push("$var wire 1 " + key + " " + key + "_" + name + " $end");
    initial.push(Number(channel.initial) + key);
    for (const edge of channel.edges) events.push({ time: edge.at_ns, value: Number(edge.value) + key });
  });
  rows.push("$upscope $end", "$enddefinitions $end", "#" + page.start_ns, "$dumpvars", ...initial, "$end");
  let last = page.start_ns;
  for (const event of events.sort((a, b) => a.time - b.time)) {
    if (event.time !== last) rows.push("#" + event.time);
    rows.push(event.value);
    last = event.time;
  }
  if (last !== page.end_ns) rows.push("#" + page.end_ns);
  return rows.join("\n") + "\n";
}

export type Format = "csv" | "json" | "vcd" | "window.json";

export async function refreshIndex(api: StaffClient, source: Source, index: Index, signal: AbortSignal) {
  const live = await readIndex(api, source, signal);
  if (!live.available || live.run_id !== index.run_id || live.scenario_sha256 !== index.scenario_sha256 ||
      live.evaluation_id !== index.evaluation_id) throw new TraceProblem("Результат изменился. Откройте измерения заново.");
  return live;
}

export async function exportTrace(api: StaffClient, source: Source, index: Index,
  fragmentId: string, bounds: WindowNs, format: Format, signal: AbortSignal) {
  const live = await refreshIndex(api, source, index, signal);
  const part = live.fragments.find((f) => f.id === fragmentId);
  if (!part) throw new TraceProblem("Запись изменилась. Откройте измерения заново.");
  if (format === "csv") return new Blob([summaryCsv(live)], { type: "text/csv;charset=utf-8" });
  if (format === "json") return new Blob([JSON.stringify(live, null, 2)], { type: "application/json" });
  const page = await readWindow(api, source, live, part, bounds, signal);
  if (format === "window.json") {
    const evidence = source.evidence;
    if (!evidence || evidence.mode !== "physical" || !evidence.manifest_sha256)
      throw new TraceProblem("Физическая запись недоступна.");
    const record = {
      mode: evidence.mode, manifest_sha256: evidence.manifest_sha256, scenario_sha256: live.scenario_sha256,
      uart_rx: "host_block_timestamps", uart_tx: "host_send_start", uart_calibrated: false,
      test: part.test, iteration: part.iteration, measurement: part.measurement, page,
    };
    return new Blob([JSON.stringify(record, null, 2)], { type: "application/json" });
  }
  return new Blob([digitalVcd(page)], { type: "text/plain;charset=utf-8" });
}
