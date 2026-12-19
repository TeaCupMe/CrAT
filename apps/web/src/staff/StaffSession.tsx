import { lazy, Suspense, useCallback, useEffect, useRef, useState } from "react";
import { createStaffClient } from "./client";
import { readStaff, type Command, type StaffView } from "./session";
import { Icon, roles } from "./ui";
import { canTest } from "./benchControl";
import { canEditPolicy } from "./reportPolicies";
import Members from "./Members";
import { Journal } from "./Journal";
import { MoodleLink } from "./MoodleLink";
import { Logo, preferredTheme, themeProps } from "../brand";
import "./panel.css";
import "./session.css";

const TestLaunchPanel = lazy(() => import("./TestLaunchPanel"));
const Assignments = lazy(() => import("./Assignments"));
const BenchPanel = lazy(() => import("./BenchPanel"));
const Scenarios = lazy(() => import("./Scenarios"));

export function StaffSession() {
  const [api] = useState(() => createStaffClient());
  const [view, show] = useState<StaffView>();
  const [error, fail] = useState("");
  const [feedback, notify] = useState("");
  const request = useRef<AbortController | null>(null);
  const [testLab, setTestLab] = useState("");
  const testing = view?.labs.find((lab) => lab.id === testLab && canTest(lab));
  const [benchLab, setBenchLab] = useState("");
  const benches = view?.labs.find((lab) => lab.id === benchLab && lab.permissions.includes("test_run"));
  const [assignmentLab, setAssignmentLab] = useState("");
  const assignments = view?.labs.find((lab) => lab.id === assignmentLab && canEditPolicy(lab));
  const [binding, setBinding] = useState<string>();
  const [journal, setJournal] = useState("");
  const active = view?.labs.find((lab) => lab.id === journal && lab.permissions.includes("read_attempts"));
  const [editor, setEditor] = useState("");
  const editing = view?.labs.find((lab) => lab.id === editor && lab.permissions.includes("edit_scenarios"));
  const secure = location.protocol === "https:";
  const load = useCallback(
    async (command?: Command, message = "") => {
      notify(message);
      request.current?.abort();
      const controller = new AbortController();
      request.current = controller;
      setAssignmentLab("");
      setBinding(undefined);
      setTestLab("");
      setBenchLab("");
      setEditor("");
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
    // A file picker or a second tab returns focus while the user still owns an unsaved buffer.
    // Refresh the cookie without unmounting the editor for the same staff account.
    const controller = new AbortController();
    const identity = view.user.id;
    const refresh = async () => {
      const members = view.members;
      if (!editing && !assignments && !members && !active && !testing && !benches) return load();
      try {
        const signal = AbortSignal.any([controller.signal, AbortSignal.timeout(15000)]);
        if ((members || active || testing || benches) && !editing && !assignments) {
          const current = await readStaff(api, signal, members ? { membersOf: members.lab } : undefined);
          if (!controller.signal.aborted) {
            if (current.user?.id !== identity) return load();
            show(current);
          }
          return;
        }
        const session = await api("getSession", { signal });
        if (controller.signal.aborted) return;
        if (session.user?.id !== identity) return load();
        const expires = Date.parse(session.expires_at);
        if (expires !== view.expires) show({ ...view, expires });
      } catch {
        if (!controller.signal.aborted && view.expires <= Date.now()) void load();
      }
    };
    const timer = setTimeout(refresh, Math.max(1000, view.expires - Date.now()));
    window.addEventListener("focus", refresh);
    return () => {
      controller.abort();
      clearTimeout(timer);
      window.removeEventListener("focus", refresh);
    };
  }, [api, editing, assignments, active, testing, benches, load, view]);

  const [theme, setTheme] = useState(preferredTheme);
  return (
    <div className="panel" {...themeProps(theme)}>
      <main className={editing ? "scenario-screen" : benches ? "bench-screen" : "staff-session"}>
        <header className="between">
          <div className="brand">
            <Logo theme={theme} compact />
          </div>
          <div className="actions">
            <span>Панель сотрудников</span>
            <button aria-label="Переключить тему" onClick={() => {
              const next = theme === "light" ? "dark" : "light";
              setTheme(next);
              localStorage.setItem("crat-theme", next);
            }}><Icon name={theme === "light" ? "moon" : "sun"} /></button>
          </div>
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
        ) : testing ? (
          <Suspense fallback={<p role="status">Загружаем параметры запуска…</p>}>
            <TestLaunchPanel key={testing.id} actor={view.user!.id} api={api} lab={testing} exit={() => void load()} />
          </Suspense>
        ) : assignments ? (
          <Suspense fallback={<p role="status">Загружаем задания…</p>}>
            <Assignments key={assignments.id} actor={view.user!.id} api={api} lab={assignments} exit={() => void load()}
              openJournal={(id) => {
                setBinding(id);
                setJournal(assignments.id);
                setAssignmentLab("");
              }}
            />
          </Suspense>
        ) : benches ? (
          <Suspense fallback={<p role="status">Загружаем стенды…</p>}>
            <BenchPanel api={api} actor={view.user!.id} lab={benches} exit={() => void load()} key={benches.id} />
          </Suspense>
        ) : editing ? (
          <Suspense fallback={<p role="status">Открываем сценарии…</p>}>
            <Scenarios key={editing.id} api={api} lab={editing} exit={() => void load()} />
          </Suspense>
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
            {feedback && <p role="status" className="note">{feedback}</p>}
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
                  <div className="actions">
                  {lab.permissions.includes("edit_scenarios") && (
                    <button onClick={() => setEditor(lab.id)}>
                      <Icon name="code" />Сценарии и материалы
                    </button>
                  )}
                  {lab.permissions.includes("test_run") && (
                    <button onClick={() => setBenchLab(lab.id)}><Icon name="chip" />Стенды</button>
                  )}
                  {canTest(lab) && (
                    <button onClick={() => setTestLab(lab.id)}><Icon name="pulse" />Тестовый запуск</button>
                  )}
                  {canEditPolicy(lab) && (
                    <button onClick={() => setAssignmentLab(lab.id)}><Icon name="cap" />Задания Moodle</button>
                  )}
                  {lab.permissions.includes("read_attempts") && (
                    <button aria-expanded={active?.id === lab.id} onClick={() => {
                      setBinding(undefined);
                      setJournal(active?.id === lab.id ? "" : lab.id);
                    }}>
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
                  </div>
                  {view.members?.lab === lab.id && (
                    <Members api={api} lab={lab} actor={view.user!.id} items={view.members.items}
                      refresh={(message) => void load({ membersOf: lab.id }, message)} />
                  )}
                </section>
              ))}
            </div>
            {active && <Journal api={api} lab={active} key={active.id} initialAssignment={binding} />}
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
