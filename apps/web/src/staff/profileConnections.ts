import type { Schema, StaffClient } from "./client";
import type { Lab } from "./ui";
import { mayManage, type Bench } from "./benchControl";

type Hardware = Schema["HardwareProfile"];
export type Route = {
  endpoint: string; pin: string; signal: string; name: string; port: string;
  direction: "input" | "output" | "both";
};

export function connections(profile: Hardware) {
  // Directions are always relative to the DUT. Hardware validity and permitted
  // pin combinations are checked by the server when the profile is published.
  const lines: Route[] = [];
  for (const [endpoint, group] of Object.entries(profile.connections)) {
    for (const link of group) {
      if (!Object.hasOwn(profile.instruments, link.instrument)) throw Error("Неизвестный прибор");
      const name = link.instrument;
      switch (link.role) {
        case "uart":
          lines.push({ endpoint, pin: link.dut_tx, signal: "TX", name, port: "RX", direction: "output" });
          lines.push({ endpoint, pin: link.dut_rx, signal: "RX", name, port: "TX", direction: "input" });
          break;
        case "program":
          lines.push({ endpoint, pin: link.swdio, signal: "SWDIO", name, port: "SWDIO", direction: "both" });
          lines.push({ endpoint, pin: link.swclk, signal: "SWCLK", name, port: "SWCLK", direction: "input" });
          break;
        case "reset":
          lines.push({ endpoint, pin: endpoint, signal: "Сброс", name, port: "NRST", direction: "input" });
          break;
        case "drive":
        case "observe":
          lines.push({ endpoint, pin: endpoint, signal: link.role === "observe" ? "Наблюдение" : "Управление",
            name, port: link.channel, direction: link.role === "observe" ? "output" : "input" });
          break;
        default: throw Error("Неизвестная связь");
      }
    }
  }
  return lines;
}

export async function readBenchProfile(api: StaffClient, lab: Lab, bench: Pick<Bench, "id" | "profile">, signal: AbortSignal) {
  if (!mayManage(lab)) throw Error("Нет доступа");
  const data = await api("getBenchProfile", { path: { id: bench.id }, signal });
  signal.throwIfAborted();
  const ref = data.reference;
  if (data.bench_id !== bench.id || ref.id !== bench.profile.id || ref.version !== bench.profile.version ||
    ref.sha256 !== bench.profile.sha256 || data.profile.kind !== "hardware_profile")
    throw Error("Версия профиля изменилась");
  return data;
}

export async function readDiagram(api: StaffClient, lab: Lab, bench: Bench, signal: AbortSignal) {
  const data = await readBenchProfile(api, lab, bench, signal);
  return { profile: data.profile, lines: connections(data.profile) };
}
