import { useEffect, useRef, useState } from "react";
import { StaffError } from "./client";
import { roleCommand, roleIssue, sameRoles, uuid, type Member, type Role } from "./memberRoles";
import { roles, type ScreenProps } from "./ui";

type Props = ScreenProps & {
  actor: string; items: Member[]; refresh: (message?: string) => void;
};

function roleNames(list: Role[]) {
  return list.map((role) => roles[role]).join(" · ") || "Без доступа";
}

export default function Members({ api, lab, actor, items, refresh }: Props) {
  const [write] = useState(() => roleCommand(api, lab));
  const [target, edit] = useState<Member | "new">();
  const [identifier, enter] = useState("");
  const [selected, select] = useState<Role[]>([]);
  const [reason, explain] = useState("");
  const [query, search] = useState("");
  const [error, fail] = useState("");
  const [conflict, stale] = useState(false);
  const [busy, saving] = useState(false);
  const request = useRef<AbortController | null>(null);
  useEffect(() => () => request.current?.abort(), []);

  const before = target === "new" ? undefined : target;
  const id = identifier.trim().toLowerCase();
  const found = items.find((member) => member.staff_id === id);
  const changed = conflict || (before && before.revision !== found?.revision);
  const duplicate = target === "new" && found;
  const allowed = uuid.test(id) && !duplicate && !changed && !busy && !!reason.trim()
    && !sameRoles(before?.roles ?? [], selected);
  const visible = items.filter((member) =>
    (member.name + " " + member.staff_id).toLowerCase().includes(query.trim().toLowerCase()));

  function open(member?: Member | "new") {
    edit(member);
    enter(member && member !== "new" ? member.staff_id : "");
    select(member && member !== "new" ? member.roles : []);
    fail("");
    explain("");
    stale(false);
  }

  async function submit() {
    if (!allowed || request.current) return;
    const controller = new AbortController();
    request.current = controller;
    saving(true);
    fail("");
    try {
      const signal = AbortSignal.any([controller.signal, AbortSignal.timeout(15000)]);
      const member = await write(id, before, selected, reason, signal);
      if (!controller.signal.aborted) refresh("Роли сохранены · " + member.name + " · редакция " + member.revision);
    } catch (error) {
      if (controller.signal.aborted) return;
      if (error instanceof StaffError && [401, 403].includes(error.status))
        return refresh("Проверьте сеанс и права администратора.");
      if (error instanceof StaffError && error.problem.code === "revision_conflict") stale(true);
      fail(roleIssue(error));
    } finally {
      request.current = null;
      saving(false);
    }
  }

  if (!lab.permissions.includes("manage_members")) return null;
  return (
    <div className="lab-members">
      <h3>Участники · {items.length}</h3>
      {target ? (
        <form onSubmit={(event) => { event.preventDefault(); void submit(); }}>
          <fieldset disabled={busy}>
            <legend>{before?.name ?? "Добавить сотрудника"}</legend>
            <label>UUID сотрудника CrAT
              <input value={identifier} required readOnly={!!before} autoComplete="off"
                onChange={(event) => { enter(event.target.value); fail(""); }} />
            </label>
            <small>Редакция участника · {before?.revision ?? 0}</small>
            {!before && <p>Введите идентификатор существующей учётной записи CrAT.</p>}
            {duplicate && <p role="alert">Сотрудник уже в списке. Откройте его карточку.</p>}
            {before && <p>Сейчас · {roleNames(before.roles)}</p>}
            {(Object.keys(roles) as Role[]).map((role) => (
              <label key={role}>
                <input type="checkbox" checked={selected.includes(role)}
                  onChange={(e) => {
                    select(e.target.checked ? [...selected, role] : selected.filter((r) => r !== role));
                    fail("");
                  }} />
                {roles[role]}
              </label>
            ))}
            {before && !selected.length && <p role="alert">Сотрудник лишится доступа к лаборатории.</p>}
            {actor === id && !selected.includes("admin") && <p role="alert">Вы утратите управление участниками.</p>}
            <label>Причина изменения
              <textarea required rows={2} value={reason} onChange={(e) => explain(e.target.value)} />
            </label>
            {error && <p role="alert">{error}</p>}
            {changed && !error && <p role="alert">Редакция изменилась. Сверьте актуальные роли.</p>}
            <button className="primary" type="submit" disabled={!allowed}>Сохранить роли</button>
            {changed && <button type="button" onClick={() => refresh()}>Обновить список</button>}
            <button type="button" onClick={() => open()}>Отмена</button>
          </fieldset>
        </form>
      ) : (
        <>
          <button onClick={() => open("new")}>Добавить по UUID</button>
          <label>Поиск по имени или UUID
            <input type="search" value={query} onChange={(event) => search(event.target.value)} />
          </label>
          {!visible.length && <p>Участники не найдены.</p>}
          <ul>
            {visible.map((member) => (
              <li key={member.staff_id}>
                <strong>{member.name}{actor === member.staff_id && " · вы"}</strong>
                <span>{roleNames(member.roles)}</span>
                <small>{member.staff_id} · редакция {member.revision}</small>
                <button onClick={() => open(member)}>Изменить роли</button>
              </li>
            ))}
          </ul>
        </>
      )}
    </div>
  );
}
