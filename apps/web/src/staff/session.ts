import { StaffError, type Schema, type StaffClient } from "./client";

export type StaffView = {
  user: Schema["StaffSession"]["user"];
  expires: number;
  labs: Schema["Laboratory"][];
  warning?: string;
  members?: { lab: string; items: Schema["Member"][] };
};

export type Command = { username: string; password: string } | "logout" | { membersOf: string };

export async function readPages<T>(
  signal: AbortSignal,
  fetchPage: (cursor?: string) => Promise<{ items: T[]; next_cursor: string | null }>,
): Promise<T[]> {
  const items: T[] = [];
  const cursors = new Set<string>();
  let cursor: string | undefined;
  do {
    signal.throwIfAborted();
    const page = await fetchPage(cursor);
    items.push(...page.items);
    cursor = page.next_cursor ?? undefined;
    if (cursor && cursors.has(cursor)) throw Error("Сервер повторил страницу.");
    if (cursor) cursors.add(cursor);
  } while (cursor);
  return items;
}

function explain(error: unknown) {
  if (error instanceof StaffError) {
    if (error.status === 429) return "Слишком много попыток. Подождите минуту и попробуйте снова.";
    if (error.status === 401) return "Вход не выполнен. Проверьте логин и пароль.";
    if (error.problem.code === "csrf_failed") return "Сеанс изменился. Повторите действие.";
  }
  return "Сервер не подтвердил действие. Состояние сеанса проверено повторно.";
}

// Re-read the cookie-backed session after every transition, including a lost response.
// Never resend a password or a logout request automatically.
export async function readStaff(
  api: StaffClient,
  signal: AbortSignal,
  command?: Command,
): Promise<StaffView> {
  let warning: string | undefined;
  if (command && (command === "logout" || "username" in command)) {
    try {
      const key = crypto.randomUUID();
      if (command === "logout") await api("logoutStaff", { key, signal });
      else await api("loginStaff", { key, signal, body: { schema_version: "1.0", ...command } });
    } catch (error) {
      signal.throwIfAborted();
      warning = explain(error);
    }
  }
  let session = await api("getSession", { signal });
  let labs: StaffView["labs"] = [];
  let members: StaffView["members"];
  if (session.user) {
    try {
      labs = await readPages(signal, (cursor) =>
        api("listLaboratories", { signal, query: { cursor } }),
      );
      if (command && command !== "logout" && "membersOf" in command) {
        const lab = labs.find((item) => item.id === command.membersOf);
        if (lab?.permissions.includes("manage_members")) {
          const items = await readPages(signal, (cursor) =>
            api("listMembers", { signal, path: { lab: lab.id }, query: { cursor } }),
          );
          members = { lab: lab.id, items };
        } else {
          warning = "Список участников этой лаборатории недоступен. Проверьте свои права.";
        }
      }
    } catch (error) {
      signal.throwIfAborted();
      if (error instanceof StaffError && error.status === 401) {
        labs = [];
        session = await api("getSession", { signal });
        warning = "Сеанс изменился. Обновите данные или войдите снова.";
      } else if (labs.length) {
        warning = "Не удалось получить список участников. Обновите данные и проверьте свои права.";
      } else {
        warning = "Не удалось получить список лабораторий. Повторите загрузку.";
      }
    }
  }
  if (command === "logout" && session.user) warning = "Сеанс по-прежнему открыт. Повторите выход.";
  if (command && command !== "logout" && !session.user && !warning && "username" in command)
    warning = "Сеанс не установлен. Проверьте, разрешены ли cookie.";
  return { user: session.user, labs, members, expires: Date.parse(session.expires_at), warning };
}
