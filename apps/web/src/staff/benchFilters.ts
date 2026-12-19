import { health, states, type Bench, type Profile } from "./benchControl";

export type View = "cards" | "table";
export const labels = {
  name: "Стенд", state: "Состояние", profile: "Профиль",
  instruments: "Доступно приборов", last_seen: "Последняя связь",
};
export type Order = keyof typeof labels;
type Status = Bench["instruments"][number]["status"];
export type Filter = {
  search: string; state: Bench["state"] | ""; equipment: Status | "" | "unknown";
  sort: Order; desc: boolean;
};
export const defaults: Filter = { search: "", state: "", equipment: "", sort: "name", desc: false };

export function preference(actor: string, lab: string) {
  const key = "crat.benches." + actor + "." + lab;
  return {
    read(): View {
      try { return localStorage.getItem(key) === "table" ? "table" : "cards"; }
      catch { return "cards"; }
    },
    save(mode: View) {
      try { localStorage.setItem(key, mode); } catch { /* Only the current page can retain this choice. */ }
    },
  };
}

const names = new Intl.Collator("ru", { numeric: true, sensitivity: "base" });

export function available(bench: Bench) {
  return bench.instruments.filter((item) => item.status === "AVAILABLE").length;
}

export function profileLabel(bench: Bench, profiles: Profile[]) {
  const title = profiles.find((p) => p.published.id === bench.profile.id)?.name;
  return (title ?? "Профиль") + " · v" + bench.profile.version + (title ? "" : " · " + bench.profile.id.slice(0, 8));
}

export function overview(items: Bench[], profiles: Profile[], filter: Filter) {
  const words = filter.search.toLowerCase().split(/\s+/).filter(Boolean);
  const matches = items.filter((bench) => {
    if (filter.state && bench.state !== filter.state) return false;
    const devices = filter.equipment === "unknown" ? [] : bench.instruments.filter((device) =>
      !filter.equipment || device.status === filter.equipment);
    if (filter.equipment === "unknown" ? !!bench.instruments.length : filter.equipment && !devices.length) return false;
    const values = [bench.name, bench.id, bench.state, states[bench.state], profileLabel(bench, profiles),
      bench.profile.id, bench.profile.sha256, bench.problem, ...devices.flatMap((device) => [
        device.instrument, device.driver, device.driver_version, device.status, health[device.status], ...device.channels,
      ])].join(" ").toLowerCase();
    return words.every((word) => values.includes(word));
  });
  return matches.sort((left, right) => {
    let order: number;
    switch (filter.sort) {
      case "state": order = names.compare(states[left.state], states[right.state]); break;
      case "profile": order = names.compare(profileLabel(left, profiles), profileLabel(right, profiles)); break;
      case "instruments": order = available(left) - available(right); break;
      case "last_seen":
        if (!left.last_seen || !right.last_seen) return Number(!left.last_seen) - Number(!right.last_seen)
          || names.compare(left.name, right.name);
        order = Date.parse(left.last_seen) - Date.parse(right.last_seen);
        break;
      case "name": order = names.compare(left.name, right.name);
    }
    return (filter.desc ? -order : order) || names.compare(left.name, right.name) || names.compare(left.id, right.id);
  });
}
