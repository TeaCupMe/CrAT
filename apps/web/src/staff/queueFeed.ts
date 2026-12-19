import { StaffError, type Schema, type StaffClient } from "./client";
import { mayManage } from "./benchControl";
import type { Lab } from "./ui";

export type QueueFilter = {
  state?: Schema["QueueState"]; binding_id?: string; bench_id?: string; work_id?: string; cursor?: string;
};
type Notice = Schema["StaffNotification"];
export type NoticeFilter = { severity?: Notice["severity"]; unread?: boolean; cursor?: string };

export const reasons: Record<NonNullable<Schema["QueueEntry"]["reason"]>, string> = {
  READY: "Есть свободный стенд. Ожидается назначение.",
  NO_MATCH: "Нет совместимых стендов.",
  UNAVAILABLE: "Совместимые стенды сейчас недоступны.",
  PREVIOUS: "Сначала должна завершиться предыдущая попытка.",
  BACKOFF: "Пауза перед повторным назначением.",
  VIRTUAL_ONLY: "Симулятор принимает только контрольные файлы.",
};
export const stages: Record<Schema["RunStatus"], string> = {
  ASSIGNED: "Назначено", PREPARING: "Подготовка", FLASHING: "Прошивка",
  EXECUTING: "Исполнение", UPLOADING: "Передача данных", COMPLETED: "Завершено",
  FAILED: "Ошибка", EXPIRED: "Истёк срок назначения", CANCELLED: "Отменено",
};
export const notificationTitles: Record<Notice["code"], string> = {
  BENCH_FAULT: "Стенд в карантине", INSTRUMENT_FAULT: "Прибор в карантине",
  NO_CAPACITY: "Оборудование долго недоступно", LONG_WAIT: "Длительное ожидание в очереди",
};
export function elapsed(since: string, observed: string) {
  const seconds = Math.max(0, Math.floor((Date.parse(observed) - Date.parse(since)) / 1000));
  if (seconds < 60) return seconds + " с";
  const minutes = Math.floor(seconds / 60);
  return minutes < 60 ? minutes + " мин" : Math.floor(minutes / 60) + " ч " + minutes % 60 + " мин";
}
export function feedError(error: unknown) {
  if (error instanceof StaffError) {
    if (error.status === 401) return "Сеанс завершён. Войдите заново.";
    if (error.status === 403 || error.status === 404) return "Доступ изменился. Проверьте права на управление стендами.";
    if (error.status === 400 || error.status === 422) return "Проверьте фильтры и вернитесь к первой странице.";
  }
  return "Сервер не подтвердил данные. Обновите раздел.";
}

const date = (value: string) => Number.isFinite(Date.parse(value));
const count = (n: number | null) => n !== null && Number.isSafeInteger(n) && n >= 0;
export async function readQueue(api: StaffClient, lab: Lab, filter: QueueFilter, signal: AbortSignal) {
  if (!mayManage(lab)) throw Error("Нет доступа");
  const page = await api("listQueue", { path: { lab: lab.id }, query: { ...filter, limit: 15 }, signal });
  signal.throwIfAborted();
  if (!date(page.observed_at) || (page.next_cursor && page.next_cursor === filter.cursor)) throw Error("Некорректная страница");
  for (const entry of page.items) {
    const waiting = entry.state === "QUEUED";
    if (!date(entry.since) || !entry.work_id || !entry.id ||
        (filter.state && entry.state !== filter.state) ||
        (filter.work_id && entry.work_id !== filter.work_id) ||
        (filter.binding_id && entry.binding_id !== filter.binding_id) ||
        (filter.bench_id && !waiting && entry.bench_id !== filter.bench_id) ||
        (waiting && (!count(entry.compatible) || !count(entry.available) || entry.available! > entry.compatible! ||
          !entry.reason || !Object.hasOwn(reasons, entry.reason))) ||
        (!waiting && (!entry.run_status || !Object.hasOwn(stages, entry.run_status)))) throw Error("Запись изменилась");
  }
  return page;
}

export async function readNotices(api: StaffClient, lab: Lab, filter: NoticeFilter,
  signal: AbortSignal, badgeOnly = false) {
  if (!mayManage(lab)) throw Error("Нет доступа");
  const page = await api("listNotifications", {
    path: { lab: lab.id }, query: { ...filter, limit: badgeOnly ? 1 : 15 }, signal,
  });
  signal.throwIfAborted();
  if (!count(page.unread_count) || (page.next_cursor && page.next_cursor === filter.cursor)) throw Error("Некорректная страница");
  for (const entry of page.items) {
    if (!entry.id || !date(entry.created_at) || !Object.hasOwn(notificationTitles, entry.code) ||
        (filter.severity && entry.severity !== filter.severity) ||
        (filter.unread !== undefined && filter.unread !== (entry.read_at === null))) throw Error("Уведомление изменилось");
  }
  return page;
}

export function createReadReceipt(api: StaffClient) {
  let pending: { lab: string; id: string; key: string } | undefined;
  return async (lab: Lab, entry: Notice, signal: AbortSignal) => {
    if (!mayManage(lab) || entry.read_at !== null) throw Error("Уведомление недоступно");
    if (pending?.lab !== lab.id || pending.id !== entry.id)
      pending = { lab: lab.id, id: entry.id, key: crypto.randomUUID() };
    const notice = await api("markNotificationRead", {
      path: { lab: lab.id, notification: entry.id }, key: pending.key, signal,
    });
    signal.throwIfAborted();
    if (notice.id !== entry.id || notice.bench_id !== entry.bench_id || notice.work_id !== entry.work_id ||
        !notice.read_at || !date(notice.read_at)) throw Error("Сервер не подтвердил прочтение");
    pending = undefined;
    return notice;
  };
}

export type DeviceScope = { bench: string; instrument: string };
export async function readIncidents(api: StaffClient, lab: Lab, filter: NoticeFilter, scope: DeviceScope,
  signal: AbortSignal) {
  // K5 filters by severity/receipt only. Follow signed cursors until a page
  // matches, then let the engineer continue through older events on demand.
  const visited = new Set<string>();
  let cursor = filter.cursor;
  for (;;) {
    if (cursor) {
      if (visited.has(cursor)) throw Error("Сервер повторил страницу.");
      visited.add(cursor);
    }
    const page = await readNotices(api, lab, { ...filter, cursor }, signal);
    const items = page.items.filter((entry) => entry.code === "INSTRUMENT_FAULT"
      && entry.bench_id === scope.bench && entry.instrument === scope.instrument);
    if (items.length || !page.next_cursor || visited.size >= 4) return { ...page, items };
    cursor = page.next_cursor;
  }
}
