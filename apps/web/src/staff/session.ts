import { StaffError, type Schema, type StaffClient } from "./client";

export type StaffView = {
  user: Schema["StaffSession"]["user"];
  expires: number;
  labs: Schema["Laboratory"][];
  warning?: string;
};

export type Command = { username: string; password: string } | "logout";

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
  if (command) {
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
  const labs: StaffView["labs"] = [];
  if (session.user) {
    try {
      let cursor: string | undefined;
      do {
        const page: Schema["LaboratoryPage"] = await api("listLaboratories", {
          signal,
          query: { cursor },
        });
        labs.push(...page.items);
        cursor = page.next_cursor ?? undefined;
      } while (cursor);
    } catch (error) {
      signal.throwIfAborted();
      labs.length = 0;
      if (error instanceof StaffError && error.status === 401) {
        session = await api("getSession", { signal });
        warning = "Сеанс изменился. Обновите данные или войдите снова.";
      } else {
        warning = "Не удалось получить список лабораторий. Повторите загрузку.";
      }
    }
  }
  if (command === "logout" && session.user) warning = "Сеанс по-прежнему открыт. Повторите выход.";
  if (command && command !== "logout" && !session.user && !warning)
    warning = "Сеанс не установлен. Проверьте, разрешены ли cookie.";
  return { user: session.user, labs, expires: Date.parse(session.expires_at), warning };
}
