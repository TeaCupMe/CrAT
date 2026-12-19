import { useEffect, useRef, useState } from "react";
import {
  allowedDetails, denied, help, modes, policyClient, policyError, project, sameSelection,
  type Card, type Policy, type Settings,
} from "./reportPolicies";
import { Icon, type ScreenProps } from "./ui";
import { restore } from "./recalculation";
import GradePreview from "./GradePreview";
import "./assignments.css";

const formatTime = new Intl.DateTimeFormat("ru", {
  day: "numeric", month: "long", year: "numeric", hour: "2-digit", minute: "2-digit",
  second: "2-digit", timeZoneName: "short",
});

function change(ids: string[], id: string, checked: boolean) {
  return checked ? [...ids, id] : ids.filter((key) => key !== id);
}

function Summary({ settings }: { settings: Settings }) {
  const { policy } = settings;
  const criteria = settings.criteria.filter((c) => policy.visible_criteria.includes(c.id));
  const details = settings.details.filter((d) => policy.visible_details.includes(d.id));
  return (
    <div>
      <b>{modes[policy.mode]}</b>
      {criteria.length > 0 && <p>Критерии · {criteria.map((item) => item.name).join(", ")}</p>}
      {details.length > 0 && <p>Время ответа · {details.map((item) => item.name).join(", ")}</p>}
      <p>{settings.effective_from
        ? "Для работ, сданных начиная с " + formatTime.format(new Date(settings.effective_from))
        : "Исходные правила привязки"}</p>
    </div>
  );
}

type Reader = ReturnType<typeof policyClient>;
type PanelProps = ScreenProps & { actor: string; exit: () => void; openJournal: (id: string) => void };

function PolicyEditor({ client, card, onCurrent, onDenied, onLocked, openJournal }: {
  client: Reader; card: Card; onCurrent: (card: Card) => void;
  onDenied: () => void; onLocked: (lock: boolean) => void; openJournal: (id: string) => void;
}) {
  const [settings, setSettings] = useState<Settings>();
  const [choice, select] = useState<Policy>();
  const [conflict, compare] = useState<Settings>();
  const [error, fail] = useState("");
  const [message, notify] = useState("");
  const [busy, saving] = useState(false);
  const [reload, refresh] = useState(0);
  const request = useRef<AbortController | null>(null);
  const changed = !!choice && !!settings && !sameSelection(choice, settings.policy);
  useEffect(() => {
    onLocked(changed || busy || !!conflict);
    return () => onLocked(false);
  }, [changed, busy, conflict, onLocked]);
  useEffect(() => () => request.current?.abort(), []);

  useEffect(() => {
    const active = new AbortController();
    const signal = AbortSignal.any([active.signal, AbortSignal.timeout(15000)]);
    client.read(card, signal).then((result) => {
      if (!active.signal.aborted) {
        setSettings(result);
        select(result.policy);
        if (card.revision !== result.policy.expected_revision)
          onCurrent({ ...card, revision: result.policy.expected_revision, report_mode: result.policy.mode });
      }
    }).catch((error) => {
      if (active.signal.aborted) return;
      if (denied(error)) onDenied();
      else fail(policyError(error));
    });
    return () => active.abort();
  }, [card.id, client, reload]);

  if (!settings || !choice) return error ? (
    <div role="alert">
      <p>{error}</p>
      <button onClick={() => { fail(""); refresh(reload + 1); }}>Повторить загрузку</button>
    </div>
  ) : <p role="status">Загружаем настройки отчёта…</p>;

  const current = settings;
  const selection = choice;
  const visible = allowedDetails(settings, choice.visible_criteria);
  function update(next: Policy) {
    fail("");
    notify("");
    select(project(current, next));
  }
  function accept(latest: Settings, keep: boolean) {
    setSettings(latest);
    select(keep ? project(latest, selection) : latest.policy);
    compare(undefined);
    notify(!keep ? "" : sameSelection(latest.policy, selection)
      ? "Ваш выбор уже совпадает с сохранённой редакцией."
      : "Сравните выбор с новой редакцией и подтвердите сохранение.");
    onCurrent({ ...card, revision: latest.policy.expected_revision, report_mode: latest.policy.mode });
  }
  async function save() {
    if (request.current || conflict || !changed) return;
    const controller = new AbortController();
    request.current = controller;
    saving(true);
    fail("");
    notify("");
    let confirmed = false;
    try {
      const signal = AbortSignal.any([controller.signal, AbortSignal.timeout(20000)]);
      const result = await client.save(card, current, selection, signal);
      if (controller.signal.aborted) return;
      if (result.conflict) {
        compare(result.latest);
        return;
      }
      confirmed = true;
      const latest = await client.read(result.result, signal);
      if (controller.signal.aborted) return;
      accept(latest, false);
      notify(latest.policy.expected_revision === result.result.revision
        ? "Правила сохранены. Уже сданные работы сохраняют прежний отчёт."
        : "После сохранения правила изменились ещё раз. Показана последняя редакция.");
    } catch (error) {
      if (controller.signal.aborted) return;
      if (denied(error)) onDenied();
      else if (confirmed) {
        setSettings(undefined);
        fail("Правила сохранены. Загрузите актуальные настройки и время применения.");
      } else fail(policyError(error));
    } finally {
      request.current = null;
      saving(false);
    }
  }

  return (
    <>
      <h2>{card.name}</h2>
      <p>{card.course} · Проверка v{card.check.version} · Редакция {settings.policy.expected_revision}</p>
      <details>
        <summary><Icon name="right" />Сведения о привязке</summary>
        <small>Привязка · {card.id}</small>
        <small>Проверка · {card.check.id}</small>
        <small>Для другой версии проверки измените настройку задания в Moodle.</small>
      </details>
      <h3>{conflict ? "Исходная редакция" : "Сохранённые правила"}</h3>
      <Summary settings={settings} />
      {message && <p className="note" role="status">{message}</p>}
      {error && <p className="note error" role="alert">{error}</p>}
      {conflict && (
        <section className="note">
          <h3 role="alert">Правила уже изменены · редакция {conflict.policy.expected_revision}</h3>
          <Summary settings={conflict} />
          <p>Ваш выбор сохранён в форме ниже. Выберите, что оставить.</p>
          <div className="actions">
            <button onClick={() => accept(conflict, false)}>Загрузить актуальные правила</button>
            <button onClick={() => accept(conflict, true)}>Оставить мой выбор</button>
          </div>
        </section>
      )}
      <fieldset disabled={busy || !!conflict}>
        <legend>Что увидит студент</legend>
        <label>Состав отчёта
          <select value={choice.mode} onChange={(event) => update({ ...choice, mode: event.target.value as Policy["mode"] })}>
            {Object.entries(modes).map(([value, name]) => <option key={value} value={value}>{name}</option>)}
          </select>
        </label>
        {choice.mode !== "minimal" && (
          <fieldset>
            <legend>Открытые критерии</legend>
            {settings.criteria.map((criterion) => (
              <label key={criterion.id}>
                <input type="checkbox" checked={choice.visible_criteria.includes(criterion.id)}
                  onChange={(event) => update({
                    ...choice, visible_criteria: change(choice.visible_criteria, criterion.id, event.target.checked),
                  })} />
                {criterion.name}
              </label>
            ))}
          </fieldset>
        )}
        {choice.mode === "extended" && (
          <fieldset>
            <legend>Время ответа UART в наносекундах</legend>
            {!visible.length && <p>Для выбранных критериев нет доступных измерений.</p>}
            {visible.map((item) => (
              <label key={item.id}>
                <input type="checkbox" checked={choice.visible_details.includes(item.id)}
                  onChange={(event) => update({
                    ...choice, visible_details: change(choice.visible_details, item.id, event.target.checked),
                  })} />
                {item.name}
              </label>
            ))}
          </fieldset>
        )}
        <p>Правила вступят в силу с начала следующей секунды после сохранения по часам CrAT.
          Учитывается время окончательной сдачи в Moodle.</p>
        <div className="actions">
          <button className="primary" disabled={!changed} onClick={save}>
            {busy ? "Сохранение…" : "Сохранить правила"}
          </button>
          {changed && <button onClick={() => update(settings.policy)}>Отменить изменения</button>}
        </div>
      </fieldset>
      <button disabled={busy || changed || !!conflict} onClick={() => openJournal(card.id)}>
        <Icon name="list" />Сдачи по этой привязке
      </button>
    </>
  );
}

export default function Assignments({ api, lab, actor, exit, openJournal }: PanelProps) {
  const [client] = useState(() => policyClient(api, lab));
  const [cards, setCards] = useState<Card[]>();
  const [selected, choose] = useState("");
  const [grading, grade] = useState(false);
  const [locked, lock] = useState(false);
  const [error, fail] = useState("");
  const [reload, refresh] = useState(0);
  function clear(reason: string) {
    grade(false);
    setCards(undefined);
    choose("");
    fail(reason);
  }
  useEffect(() => {
    const controller = new AbortController();
    const signal = AbortSignal.any([controller.signal, AbortSignal.timeout(15000)]);
    client.list(signal).then((items) => {
      if (!controller.signal.aborted) {
        setCards(items);
        const previous = items.find((card) => restore({ actor, lab, card }));
        choose(previous?.id ?? items[0]?.id ?? "");
      }
    }).catch((error) => {
      if (!controller.signal.aborted) clear(policyError(error));
    });
    const timer = setTimeout(() => clear(help), 300000);
    return () => {
      clearTimeout(timer);
      controller.abort();
    };
  }, [client, reload]);
  useEffect(() => {
    if (!selected) return;
    const controller = new AbortController();
    // The Moodle grant belongs to one assignment. Recheck it on returning from another tab.
    const check = async () => {
      try {
        const signal = AbortSignal.any([controller.signal, AbortSignal.timeout(15000)]);
        const latest = await client.list(signal);
        if (controller.signal.aborted) return;
        if (!latest.some((item) => item.id === selected)) clear(help);
        else setCards(latest);
      } catch (error) {
        if (!controller.signal.aborted) clear(policyError(error));
      }
    };
    window.addEventListener("focus", check);
    return () => {
      window.removeEventListener("focus", check);
      controller.abort();
    };
  }, [client, selected]);
  const card = cards?.find((item) => item.id === selected);

  return (
    <section className="assignments">
      <div className="heading">
        <div><h1>Задания Moodle</h1><p>{lab.name}</p></div>
        <div className="actions">
          <button disabled={locked} onClick={() => { clear(""); refresh(reload + 1); }}><Icon name="sync" />Обновить</button>
          <button disabled={locked} onClick={exit}>К лабораториям</button>
        </div>
      </div>
      {!!card && <p>Подтверждение Moodle действует пять минут. При истечении доступа форма закроется.</p>}
      {error ? <p className="note" role="alert">{error}</p>
        : !cards ? <p role="status">Загружаем задания…</p>
        : !card ? <p className="note">Нет доступных привязок. {help}</p>
        : <div className="policy-layout">
          <nav aria-label="Задания с подтверждённым доступом" className="card box">
            {cards.map((item) => (
              <button disabled={locked} key={item.id} aria-pressed={selected === item.id} onClick={() => { grade(false); choose(item.id); }}>
                <b>{item.name}</b>
                <small>{item.course} · v{item.check.version}</small>
                <small>{modes[item.report_mode]}</small>
              </button>
            ))}
          </nav>
          <article className="card box">
            {grading ? (
              <GradePreview api={api} key={card.id} scope={{ actor, lab, card }}
                onLocked={lock} onDenied={() => clear(help)} openJournal={() => openJournal(card.id)}
                close={() => grade(false)} />
            ) : (
              <>
                {lab.permissions.includes("read_attempts") && (
                  <button className="grade-link" disabled={locked} onClick={() => grade(true)}>
                    <Icon name="chart" />
                    {restore({ actor, lab, card }) ? "Продолжить перерасчёт" : "Перерасчёт оценок"}
                  </button>
                )}
                <PolicyEditor key={card.id} card={card} client={client} openJournal={openJournal}
                  onLocked={lock} onDenied={() => clear(help)}
                  onCurrent={(next) => setCards((current) => current?.map((item) => item.id === next.id ? next : item))}
                />
              </>
            )}
          </article>
        </div>}
    </section>
  );
}
