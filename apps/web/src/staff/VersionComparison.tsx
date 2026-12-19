import { useEffect, useMemo, useState } from "react";
import type { Schema, StaffClient } from "./client";
import { readVersion } from "./draftCommands";
import { diff } from "./versionDiff";
import "./comparison.css";

type Version = Schema["PublishedContent"];
type Props = {
  api: StaffClient; base: Version; versions: Schema["VersionRef"][]; draft: string;
};

function Lines({ before, after }: { before: string; after: string }) {
  const [all, include] = useState(false);
  const [limit, more] = useState(200);
  const result = useMemo(() => diff(before, after), [before, after]);
  if (!result.added && !result.removed) return <p role="status">Изменений нет.</p>;
  const visible = all ? result.lines : result.lines.filter((item) => item.kind !== "same");
  return <>
    <p role="status">Добавлено строк · {result.added} · Удалено · {result.removed}</p>
    {result.compact && <p>Большой фрагмент показан как замена целиком.</p>}
    <button aria-pressed={all} onClick={() => { include(!all); more(200); }}>
      {all ? "Только изменения" : "Включить неизменённые строки"}
    </button>
    <pre tabIndex={0} aria-label="Сравнение YAML" className="version-lines">
      {visible.slice(0, limit).map((line, index) => (
        <span className={line.kind} key={index}>
          <span>{line.before ?? " "}</span>
          <span>{line.after ?? " "}</span>
          <b>{line.kind === "same" ? " " : line.kind === "added" ? "+" : "−"}</b>
          <code>{line.text || " "}</code>
        </span>
      ))}
    </pre>
    {limit < visible.length && <button onClick={() => more(limit + 200)}>Показать ещё строки</button>}
  </>;
}

export default function VersionComparison({ api, base, versions, draft }: Props) {
  const [selected, choose] = useState("");
  const [target, show] = useState<Version>();
  const [error, fail] = useState(false);

  useEffect(() => {
    if (!selected) return;
    let active = true;
    readVersion(api, base.item_id, selected, base.kind)
      .then((data) => { if (active) show(data); })
      .catch(() => { if (active) fail(true); });
    return () => { active = false; };
  }, [api, base.item_id, base.kind, selected]);
  const value = selected ? target?.source_yaml : draft;
  return (
    <section className="version-comparison">
      <label>Сравнить v{base.reference.version} с
        <select value={selected} onChange={(event) => {
          show(undefined);
          fail(false);
          choose(event.target.value);
        }}>
          <option value="">Текущим черновиком</option>
          {versions.filter((v) => v.id !== base.reference.id).map((item) => (
            <option key={item.id} value={item.id}>v{item.version}</option>
          ))}
        </select>
      </label>
      {target && <small>{target.comment || "Без комментария"} · SHA-256 · {target.reference.sha256}</small>}
      {error ? <p role="alert">Версия недоступна. Проверьте доступ к материалу.</p>
        : value === undefined ? <p role="status">Загружаем версию…</p>
        : <Lines key={selected} before={base.source_yaml} after={value} />}
    </section>
  );
}
