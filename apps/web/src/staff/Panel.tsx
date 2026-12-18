import { useState } from "react";
import { createStaffClient, type Schema } from "./client";
import { createStaffMock } from "./mock";
import { Assignment, Benches, Editor } from "./Workspace";
import { Student } from "./Student";
import { Attempts } from "./Attempts";
import { Icon, initials, key, Notice, roles, useData, v, type Lab, type IconName } from "./ui";
import "./panel.css";

const mock = createStaffMock();
const api = createStaffClient(mock.send);
const nav = [
  ["Задания", "file", "read_attempts"],
  ["Попытки", "list", "read_attempts"],
  ["Сценарии", "code", "edit_scenarios"],
  ["Стенды", "chip", null],
  ["Лаборатории", "lab", null],
] as const satisfies readonly (readonly [string, IconName, Schema["Permission"] | null])[];
type Page = (typeof nav)[number][0];
function Labs({
  labs,
  choose,
  refresh,
}: {
  labs: Lab[];
  choose: (l: Lab) => void;
  refresh: () => void;
}) {
  const [message, set] = useState("");
  const [name, type] = useState("");
  return (
    <>
      <div className="heading">
        <h1>Лаборатории</h1>
      </div>
      <div className="tiles">
        {labs.map((l) => (
          <section key={l.id} className="card box">
            <h2>{l.name}</h2>
            <p>{l.roles.map((r) => roles[r]).join(" · ")}</p>
            <button onClick={() => choose(l)}>
              Перейти в лабораторию <Icon name="arrow" />
            </button>
            {l.permissions.includes("manage_members") && (
              <form
                onSubmit={async (e) => {
                  e.preventDefault();
                  try {
                    await api("renameLaboratory", {
                      path: { lab: l.id },
                      key: key(),
                      body: { schema_version: v, name: name.trim(), expected_revision: l.revision },
                    });
                    refresh();
                  } catch (e) {
                    set((e as Error).message);
                  }
                }}
              >
                <hr />
                <label>
                  Название лаборатории
                  <input value={name} placeholder={l.name} onChange={(e) => type(e.target.value)} />
                </label>
                <button disabled={!name.trim()} type="submit">
                  Переименовать
                </button>
              </form>
            )}
          </section>
        ))}
      </div>
      <p role="status">{message}</p>
    </>
  );
}
export function Panel() {
  const [mode, theme] = useState(
    () =>
      localStorage.getItem("crat-theme") ??
      (window.matchMedia("(prefers-color-scheme:dark)").matches ? "dark" : "light"),
  );
  const [page, open] = useState<Page>("Попытки");
  const [selected, pick] = useState("");
  const [round, refresh] = useState(0);
  const [student, preview] = useState(false);
  const [limited, hide] = useState(false);
  const [error, fail] = useState("");
  const { value, error: issue } = useData(async () => {
    const session = await api("getSession", {});
    const labs = session.user ? (await api("listLaboratories", {})).items : [];
    return { user: session.user, labs };
  }, [round]);
  if (!value) return <Notice error={issue} />;
  const { user, labs } = value;
  const lab = labs.find((l) => l.id === selected) ?? labs[0];
  const reload = () => refresh((n) => n + 1);
  async function session(login: boolean) {
    try {
      if (login)
        await api("loginStaff", {
          key: key(),
          body: { schema_version: v, username: "demo", password: "demo" },
        });
      else await api("logoutStaff", { key: key() });
      fail("");
      reload();
    } catch (e) {
      fail((e as Error).message);
      reload();
    }
  }
  if (!user || !lab)
    return (
      <div className="panel" data-theme={mode}>
        <section className="card box login">
          <h1>CrAT</h1>
          <p>Демонстрационная панель · локальные данные</p>
          <button className="primary" onClick={() => session(true)}>
            Войти в деморежим
          </button>
          <p><a className="staff-entry" href="#staff">Вход для сотрудников</a></p>
          <p role="alert">{error}</p>
        </section>
      </div>
    );
  const pages = nav.filter(([, , right]) => !right || lab.permissions.includes(right));
  const active = pages.some(([p]) => page === p) ? page : "Стенды";
  function choose(l: Lab) {
    pick(l.id);
    open(l.permissions.includes("read_attempts") ? "Попытки" : "Стенды");
    fail("");
  }
  async function showStudent() {
    try {
      const data = await api("listAssignments", { path: { lab: lab!.id } });
      hide(data.items[0]?.report_mode === "minimal");
      preview(true);
    } catch (e) {
      fail((e as Error).message);
    }
  }
  return (
    <div className="panel" data-theme={mode}>
      {student ? (
        <Student exit={() => preview(false)} limited={limited} />
      ) : (
        <div className="shell">
          <aside className="sidebar">
            <div className="brand">
              <span>
                <Icon name="pulse" size={28} />
              </span>
              CrAT <em>Демо</em>
            </div>
            <label className="labpicker">
              <small>Лаборатория</small>
              <span>
                <Icon name="lab" />
                <b>{lab.name}</b>
                <Icon name="down" size={15} />
              </span>
              <select
                aria-label="Лаборатория"
                value={lab.id}
                onChange={(e) => choose(labs.find((l) => l.id === e.target.value)!)}
              >
                {labs.map((l) => (
                  <option key={l.id} value={l.id}>
                    {l.name} · {l.roles.map((r) => roles[r]).join(", ")}
                  </option>
                ))}
              </select>
            </label>
            <nav aria-label="Разделы">
              {pages.map(([name, icon]) => (
                <div key={name}>
                  {name === "Задания" && <small>Обучение</small>}
                  {name === "Сценарии" && <small>Разработка</small>}
                  {name === "Стенды" && <small>Оборудование</small>}
                  {name === "Лаборатории" && <small>Управление</small>}
                  <button
                    aria-current={name === active ? "page" : undefined}
                    onClick={() => open(name)}
                  >
                    <Icon name={icon} />
                    {name}
                  </button>
                </div>
              ))}
            </nav>
            <a className="healthLink" href="#health">
              <Icon name="pulse" />
              Проверка API
            </a>
            <div className="account">
              <span className="avatar">{initials(user.name)}</span>
              <div>
                <b>{user.name}</b>
                <small>{lab.roles.map((r) => roles[r]).join(", ")}</small>
              </div>
              <button aria-label="Выйти" onClick={() => session(false)}>
                <Icon name="exit" />
              </button>
            </div>
          </aside>
          <div className="right">
            <header className="bar">
              <div className="crumbs">
                {lab.name}
                <Icon name="right" size={14} />
                <b>{active}</b>
              </div>
              <div className="actions">
                <a className="staff-entry" aria-label="Вход для сотрудников" href="#staff">
                  Вход<span> для сотрудников</span>
                </a>
                <button
                  aria-label="Переключить тему"
                  onClick={() => {
                    const next = mode === "light" ? "dark" : "light";
                    theme(next);
                    localStorage.setItem("crat-theme", next);
                  }}
                >
                  <Icon name={mode === "dark" ? "sun" : "moon"} />
                </button>
                {lab.permissions.includes("read_attempts") && (
                  <button onClick={showStudent}>
                    <Icon name="eye" />
                    Вид студента
                  </button>
                )}
              </div>
            </header>
            <main className="workspace" key={lab.id}>
              {error && <p role="alert">{error}</p>}
              {active === "Попытки" ? (
                <Attempts api={api} lab={lab} />
              ) : active === "Задания" ? (
                <Assignment api={api} lab={lab} open={() => open("Попытки")} />
              ) : active === "Сценарии" ? (
                <Editor api={api} lab={lab} demo={mock} />
              ) : active === "Стенды" ? (
                <Benches api={api} lab={lab} />
              ) : (
                <Labs labs={labs} choose={choose} refresh={reload} />
              )}
            </main>
          </div>
        </div>
      )}
    </div>
  );
}
