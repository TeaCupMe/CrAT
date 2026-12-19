import type { Schema, StaffClient } from "./client";
import { selectEvidence, type Evidence } from "./evidence";

export type Index = Schema["MeasurementIndex"];
export type Fragment = Schema["MeasurementFragment"];
export type Page = Schema["MeasurementPage"];
export type Source = { kind: "attempt" | "test"; id: string; evidence?: Evidence };
export type WindowNs = { from_ns: number; to_ns: number };

export class TraceProblem extends Error {}

function check(value: unknown): asserts value {
  if (!value) throw new TraceProblem("Запись неполна или не соответствует выбранному запуску.");
}

const ns = (x: number) => Number.isSafeInteger(x) && x >= 0;
const label = (x: string) => typeof x === "string" && !!x.trim();
const uuid = (x: string) => /^[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}$/i.test(x);
const unique = (items: string[]) => new Set(items).size === items.length;

function owner(source: Source, value: Index | Page) {
  check(value.schema_version === "1.0" && uuid(value.run_id));
  if (source.kind === "attempt") check(value.attempt_id === source.id && value.test_id === null);
  else check(value.test_id === source.id && value.attempt_id === null && value.run_id === source.id);
}

export function validateIndex(source: Source, index: Index) {
  owner(source, index);
  check(/^[a-f0-9]{64}$/.test(index.scenario_sha256) && typeof index.available === "boolean");
  if (source.kind === "test") check(index.evaluation_id === null && !source.evidence);
  else {
    if (source.evidence) check(index.run_id === source.evidence.run_id);
    if (index.evaluation_id === null) check(source.evidence?.mode === "physical" && source.evidence.accepted_at);
    else check(uuid(index.evaluation_id));
  }
  check(index.available === (index.fragments.length > 0) && unique(index.fragments.map((f) => f.id)));
  check(index.reason === null || label(index.reason));
  for (const part of index.fragments) {
    check(uuid(part.id) && [part.clock, part.test, part.measurement, ...part.channels, ...part.criteria_ids].every(label));
    check(ns(part.iteration) && ns(part.start_ns) && ns(part.end_ns) && part.end_ns >= part.start_ns);
    check(unique(part.channels));
    for (const metric of part.metrics) {
      check(label(metric.id) && label(metric.quantity) && (metric.unit === null || label(metric.unit)));
      check(["ok", "timeout", "skipped", "uncertain", "technical_error"].includes(metric.status));
      check(metric.value === null || typeof metric.value === "boolean" || typeof metric.value === "string");
      check(metric.uncertainty_ns === null || ns(metric.uncertainty_ns));
    }
    for (const bound of part.limits) {
      check(label(bound.metric_id) && label(bound.quantity) && (bound.criterion_id === null || label(bound.criterion_id)));
      check(typeof bound.min_inclusive === "boolean" && typeof bound.max_inclusive === "boolean");
      check(ns(bound.origin_ns) && [bound.min_ns, bound.max_ns].every((v) =>
        v === null || (ns(v) && ns(bound.origin_ns + v))));
      check(bound.min_ns === null || bound.max_ns === null || bound.min_ns <= bound.max_ns);
    }
  }
  return index;
}

export async function readIndex(api: StaffClient, source: Source, signal: AbortSignal,
  report?: Pick<Schema["StaffReport"], "evaluation_id" | "run_id">) {
  const input = { signal, path: { id: source.id } };
  const index = source.kind === "attempt" ? await api("getAttemptMeasurements", input)
    : await api("getTestMeasurements", input);
  signal.throwIfAborted();
  if (report && (report.run_id !== index.run_id || report.evaluation_id !== index.evaluation_id))
    throw new TraceProblem("Отчёт изменился. Обновите журнал и заново откройте попытку.");
  return validateIndex(source, index);
}

export async function compareSource(api: StaffClient, source: Source, other: string, signal: AbortSignal): Promise<Source> {
  if (source.kind === "test") return { kind: "test", id: other };
  const data = await api("getAttemptEvidence", { path: { id: other }, signal });
  signal.throwIfAborted();
  const target = selectEvidence(other, data);
  if (!target || source.evidence?.mode !== target.mode)
    throw new TraceProblem("Для сравнения выберите запуск того же типа стенда.");
  return { kind: "attempt", id: other, evidence: target };
}

export const fullWindow = (part: Fragment): WindowNs => ({ from_ns: part.start_ns, to_ns: part.end_ns });

export async function readWindow(
  api: StaffClient, source: Source, index: Index, part: Fragment, bounds: WindowNs, signal: AbortSignal,
): Promise<Page> {
  owner(source, index);
  const { from_ns, to_ns } = bounds;
  check(index.available && index.fragments.includes(part) && ns(from_ns) && ns(to_ns)
    && part.start_ns <= from_ns && from_ns <= to_ns && to_ns <= part.end_ns);
  let cursor: string | undefined;
  const cursors = new Set<string>();
  let result: Page | undefined;
  const inside = (value: number) => ns(value) && value >= from_ns && value <= to_ns;
  let count = 0;
  do {
    signal.throwIfAborted();
    const input = { signal, path: { id: source.id, fragment: part.id }, query: { ...bounds, cursor } };
    const page: Page = source.kind === "attempt" ? await api("getMeasurementFragment", input)
      : await api("getTestMeasurementFragment", input);
    signal.throwIfAborted();
    owner(source, page);
    check(page.run_id === index.run_id && page.fragment_id === part.id && page.clock === part.clock);
    check(page.start_ns === from_ns && page.end_ns === to_ns && unique(page.channels.map((c) => c.name)));
    result ??= { ...page, channels: page.channels.map((c) => ({ ...c, edges: [] })), uart: [], next_cursor: null };
    check(page.channels.length === result.channels.length);
    for (const channel of page.channels) {
      const dest = result.channels.find((c) => c.name === channel.name);
      check(dest && part.channels.includes(channel.name) && typeof channel.initial === "boolean"
        && channel.initial === dest.initial);
      for (const edge of channel.edges) {
        check(typeof edge.value === "boolean" && inside(edge.at_ns) && (dest.edges.at(-1)?.at_ns ?? from_ns) <= edge.at_ns);
        dest.edges.push(edge);
        count++;
      }
    }
    for (const event of page.uart) {
      check(inside(event.at_ns) && (result.uart.at(-1)?.at_ns ?? from_ns) <= event.at_ns);
      check(["tx", "rx"].includes(event.direction) && typeof event.hex === "string" && /^([a-f0-9]{2})+$/.test(event.hex));
      result.uart.push(event);
      count += event.hex.length / 2;
    }
    check(page.next_cursor === null || (label(page.next_cursor) && /^[A-Za-z0-9_-]{1,1024}$/.test(page.next_cursor)));
    cursor = page.next_cursor ?? undefined;
    if (cursor !== undefined) {
      check(label(cursor) && !cursors.has(cursor));
      cursors.add(cursor);
    }
    if (count > 100000 || cursors.size > 200) throw new TraceProblem("Много событий. Уменьшите окно просмотра.");
  } while (cursor);
  return result;
}
