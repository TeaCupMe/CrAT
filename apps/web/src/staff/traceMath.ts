import type { Fragment, Page, WindowNs } from "./measurements";

export function adjustWindow(part: Fragment, bounds: WindowNs, change: "left" | "right" | "in" | "out") {
  const { from_ns, to_ns } = bounds;
  const width = to_ns - from_ns;
  const step = Math.ceil(width / 2);
  const next = change === "in" ? Math.max(1, step) : change === "out" ? width * 2 : width;
  const span = Math.min(part.end_ns - part.start_ns, next);
  const delta = change === "left" ? -step : change === "right" ? step : Math.floor((width - span) / 2);
  const start = Math.max(part.start_ns, Math.min(part.end_ns - span, from_ns + delta));
  return { from_ns: start, to_ns: start + span };
}

export function alignedWindow(part: Fragment, bounds: WindowNs, other: Fragment) {
  const start = other.start_ns + (bounds.from_ns - part.start_ns);
  const end = Math.min(other.end_ns, start + (bounds.to_ns - bounds.from_ns));
  return start <= end ? { from_ns: start, to_ns: end } : null;
}

export type Display = "HEX" | "ASCII" | "Binary";
export function serialText(hex: string, display: Display) {
  return (hex.match(/../g) ?? []).map((pair) => {
    if (display === "HEX") return pair.toUpperCase();
    const byte = parseInt(pair, 16);
    if (display === "Binary") return byte.toString(2).padStart(8, "0");
    if (byte === 13) return "\\r";
    if (byte === 10) return "\\n";
    return byte >= 32 && byte < 127 ? String.fromCharCode(byte) : "\\x" + pair;
  }).join(display === "ASCII" ? "" : " ");
}

export type Uart = Page["uart"];
// Match consecutive bytes across events, keeping their original timestamps.
// A direction change interrupts the byte sequence.
export function searchBytes(events: Uart, query: string) {
  const pattern = query.replace(/\s+/g, "").toLowerCase();
  if (!pattern) return events;
  if (!/^([a-f0-9]{2})+$/.test(pattern)) return null;
  const selected = new Set<Uart[number]>();
  let start = 0;
  while (start < events.length) {
    let end = start + 1;
    while (end < events.length && events[end]!.direction === events[start]!.direction) end++;
    const group = events.slice(start, end);
    const text = group.map((event) => event.hex).join("");
    let match = text.indexOf(pattern), pos = 0, through = 0;
    for (const event of group) {
      const next = pos + event.hex.length;
      while (match >= 0 && match < next) {
        if (match % 2 === 0) through = match + pattern.length;
        match = text.indexOf(pattern, match + 1);
      }
      if (through > pos) selected.add(event);
      pos = next;
    }
    start = end;
  }
  return [...selected];
}

export function delta(a: string | boolean | null, b: string | boolean | null) {
  if (a === null || b === null) return "—";
  if (typeof a === "string" && typeof b === "string" && /^\d{1,16}$/.test(a) && /^\d{1,16}$/.test(b)) {
    const value = BigInt(b) - BigInt(a);
    return (value > 0 ? "+" : "") + value.toString();
  }
  return a === b ? "Совпадает" : "Отличается";
}

export function edgeTimes(page: Page, channels: string[]) {
  const set = new Set<number>(page.uart.map((e) => e.at_ns));
  for (const channel of page.channels) {
    if (channels.includes(channel.name)) for (const edge of channel.edges) set.add(edge.at_ns);
  }
  return [...set].sort((a, b) => a - b);
}
