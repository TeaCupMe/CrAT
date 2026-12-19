import { useCallback, useEffect, useRef, useState } from "react";
import { createStaffClient } from "./client";
import { readStaff, type Command, type StaffView } from "./session";
import { Icon, roles } from "./ui";
import { Journal } from "./Journal";
import { MoodleLink } from "./MoodleLink";
import { Logo, preferredTheme, themeProps } from "../brand";
import "./panel.css";
import "./session.css";

export function StaffSession() {
  const [api] = useState(() => createStaffClient());
  const [view, show] = useState<StaffView>();
  const [error, fail] = useState("");
  const request = useRef<AbortController | null>(null);
  const [journal, setJournal] = useState("");
  const active = view?.labs.find((lab) => lab.id === journal && lab.permissions.includes("read_attempts"));
  const secure = location.protocol === "https:";
  const load = useCallback(
    async (command?: Command) => {
      request.current?.abort();
      const controller = new AbortController();
      request.current = controller;
      setJournal("");
      show(undefined);
      fail("");
      try {
        const signal = AbortSignal.any([controller.signal, AbortSignal.timeout(15000)]);
        const current = await readStaff(api, signal, command);
        if (!controller.signal.aborted) show(current);
      } catch {
        if (!controller.signal.aborted)
          fail("Сервер недоступен. Состояние сеанса неизвестно. Проверьте соединение.");
      }
    },
    [api],
  );
  useEffect(() => {
    if (!secure) return;
    void load();
    return () => request.current?.abort();
  }, [load, secure]);
  useEffect(() => {
    if (!view?.user) return;
    const refresh = () => void load();
    const timer = setTimeout(refresh, Math.max(1000, view.expires - Date.now()));
    window.addEventListener("focus", refresh);
    return () => {
      clearTimeout(timer);
      window.removeEventListener("focus", refresh);
    };
  }, [load, view]);

  const theme = preferredTheme();
  return (
    <div className="panel" {...themeProps(theme)}>
      <main className="staff-session">
        <header className="between">
          <div className="brand">
            <Logo theme={theme} compact />
          </div>
          <span>Панель сотрудников</span>
        </header>
        {!secure ? (
          <section className="card box">
            <h1>Требуется HTTPS</h1>
            <p>
              Откройте защищённый адрес панели сотрудников. Данные для входа по HTTP не передаются.
            </p>
          </section>
        ) : error ? (
          <section className="card box">
            <p role="alert">{error}</p>
            <button onClick={() => load()}>Проверить сеанс</button>
          </section>
        ) : !view ? (
          <p role="status">Проверяем сеанс…</p>
        ) : view.user ? (
          <>
            <section className="heading">
              <div>
                <h1>Мои лаборатории</h1>
                <p>{view.user.name}</p>
              </div>
              <div className="actions">
                <button onClick={() => load()}>Обновить</button>
                <button onClick={() => load("logout")}>
                  <Icon name="exit" />
                  Выйти
                </button>
              </div>
            </section>
            {view.warning && (
              <p role="alert" className="note">
                {view.warning}
              </p>
            )}
            <div className="tiles">
              {view.labs.map((lab) => (
                <section className="card box" key={lab.id}>
                  <h2>{lab.name}</h2>
                  <p>{lab.roles.map((role) => roles[role]).join(" · ")}</p>
                  {lab.id === view.labs.find((item) => item.roles.includes("teacher"))?.id && (
                    <MoodleLink api={api} lab={lab.id} />
                  )}
                  {lab.permissions.includes("read_attempts") && (
                    <button aria-expanded={active?.id === lab.id} onClick={() => setJournal(active?.id === lab.id ? "" : lab.id)}>
                      <Icon name="list" />{active?.id === lab.id ? "Скрыть журнал" : "Журнал сдач"}
                    </button>
                  )}
                  {lab.permissions.includes("manage_members") && (
                    <button
                      aria-expanded={view.members?.lab === lab.id}
                      onClick={() => view.members?.lab === lab.id
                        ? show({ ...view, members: undefined })
                        : load({ membersOf: lab.id })}
                    >
                      {view.members?.lab === lab.id ? "Скрыть участников" : "Показать участников"}
                    </button>
                  )}
                  {view.members?.lab === lab.id && (
                    <div className="lab-members">
                      <h3>Участники · {view.members.items.length}</h3>
                      <ul>
                        {view.members.items.map((member) => (
                          <li key={member.staff_id}>
                            <strong>{member.name}</strong>
                            <span>{member.roles.map((role) => roles[role]).join(" · ")}</span>
                          </li>
                        ))}
                      </ul>
                    </div>
                  )}
                </section>
              ))}
            </div>
            {active && <Journal api={api} lab={active} key={active.id} />}
            {!view.labs.length && !view.warning && (
              <p>Нет доступных лабораторий. Обратитесь к администратору.</p>
            )}
          </>
        ) : (
          <form
            className="card box"
            method="post"
            onSubmit={(e) => {
              e.preventDefault();
              const data = new FormData(e.currentTarget);
              e.currentTarget.reset();
              void load({
                username: String(data.get("username")),
                password: String(data.get("password")),
              });
            }}
          >
            <h1>Вход для сотрудников</h1>
            <p>Учётная запись CrAT · {location.host}</p>
            <label>
              Логин
              <input name="username" autoComplete="username" required />
            </label>
            <label>
              Пароль
              <input name="password" type="password" autoComplete="current-password" required />
            </label>
            {view.warning && <p role="alert">{view.warning}</p>}
            <button className="primary" type="submit">
              Войти
            </button>
          </form>
        )}
        {!view?.user && (
          <a className="healthLink" href="#">
            Открыть деморежим
          </a>
        )}
      </main>
    </div>
  );
}
