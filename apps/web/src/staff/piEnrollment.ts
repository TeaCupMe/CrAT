import type { Schema, StaffClient } from "./client";
import { openInvitation, mayManage, usableProfile, type Profile } from "./benchControl";
import { readPages } from "./session";
import type { Lab } from "./ui";

export type Monitor = Schema["BenchMonitor"];
type Instrument = Schema["MonitorInstrument"];

export const driverNames: Record<Instrument["driver"], string> = {
  rpi_gpio: "GPIO Raspberry Pi", jlink: "J-Link", usb_uart: "USB-UART",
};
export const indications: Record<Instrument["presence"], string> = {
  DETECTED: "Обнаружен, права доступа есть",
  MISSING: "Подходящее устройство не найдено",
  AMBIGUOUS: "Найдено несколько устройств",
  INACCESSIBLE: "Не хватает прав доступа",
  UNKNOWN: "Не удалось проверить привязку или драйвер",
};

export async function readMonitors(api: StaffClient, lab: Lab, signal: AbortSignal) {
  if (!mayManage(lab)) throw Error("Нет доступа");
  const monitors = await readPages(signal, (cursor) =>
    api("listMonitors", { path: { lab: lab.id }, query: { cursor }, signal }));
  signal.throwIfAborted();
  for (const monitor of monitors) {
    if (!monitor.bench_id || (monitor.online && (!monitor.registered || !monitor.last_seen)) ||
      (monitor.last_seen !== null && !Number.isFinite(Date.parse(monitor.last_seen))) ||
      monitor.instruments.some((item) => !Object.hasOwn(driverNames, item.driver)
        || !Object.hasOwn(indications, item.presence))) throw Error("Неизвестное состояние");
  }
  return monitors;
}

export function prepareMonitor(api: StaffClient) {
  let previous: { fingerprint: string; key: string } | undefined;
  return async (lab: Lab, name: string, version: string, profiles: Profile[], signal: AbortSignal) => {
    const ref = profiles.find((p) => usableProfile(p) && p.published.id === version)?.published;
    if (!mayManage(lab) || !name.trim() || !ref) throw Error("Нет доступного профиля");
    const body: Schema["BenchConfig"] = { schema_version: "1.0", name: name.trim(), profile_version_id: ref.id };
    const fingerprint = JSON.stringify([lab.id, body]);
    const key = previous?.fingerprint === fingerprint ? previous.key : crypto.randomUUID();
    previous = { fingerprint, key };
    const monitor = await api("createMonitor", { path: { lab: lab.id }, body, key, signal });
    signal.throwIfAborted();
    if (!monitor.bench_id || monitor.profile.id !== ref.id || monitor.profile.version !== ref.version ||
        monitor.profile.sha256 !== ref.sha256) throw Error("Другой профиль");
    previous = undefined;
    return monitor;
  };
}

export function canEnroll(monitor: Monitor) {
  return !monitor.registered && monitor.state === "UNREGISTERED" && !monitor.invitation_pending;
}

export async function enrollMonitor(api: StaffClient, lab: Lab, monitor: Monitor, signal: AbortSignal) {
  if (!mayManage(lab) || !canEnroll(monitor)) throw Error("Регистрация недоступна");
  const result = await api("issueMonitorRegistrationToken", {
    path: { id: monitor.bench_id }, key: crypto.randomUUID(), signal,
    body: { schema_version: "1.0", expected_revision: monitor.revision },
  });
  signal.throwIfAborted();
  return openInvitation(result);
}
