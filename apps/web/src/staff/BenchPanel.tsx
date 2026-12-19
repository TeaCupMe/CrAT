import { useCallback, useEffect, useState } from "react";
import {
  allowedCommands, benchFailure, canConfigure, canInvite, commands, configureBenches,
  invite, localDemo, mayManage, readBenches, readOperation, requestCommand,
  type Bench, type Command, type Profile,
} from "./benchControl";
import { Icon, type ScreenProps } from "./ui";
import { prepareDrain } from "./benchDrain";
import BenchMonitor, { type Target } from "./BenchMonitor";
import PiMonitors from "./PiMonitors";
import { prepareMonitor, enrollMonitor, type Monitor } from "./piEnrollment";
import PiDiagnostics from "./PiDiagnostics";
import BenchHealth from "./BenchHealth";
import BenchOverview, { BenchState, Instruments } from "./BenchOverview";
import { profileLabel } from "./benchFilters";
import "./benches.css";

type Directory = Awaited<ReturnType<typeof readBenches>>;
type Invitation = Awaited<ReturnType<typeof invite>> & { bench: string };
type Pending = { bench: string; action: Command | "drain"; id: string };
const actionTitles = { ...commands, drain: "Обслуживание после запуска" };
const profileName = (profile: Profile) => profile.name + " · v" + profile.published.version;

function Settings({ profiles, bench, submit, cancel, busy, passive }: {
  passive?: boolean;
  profiles: Profile[]; bench?: Bench; busy: boolean;
  submit: (name: string, profile: string) => void; cancel: () => void;
}) {
  const current = bench?.profile;
  return (
    <form className="bench-config" onSubmit={(event) => {
      event.preventDefault();
      const data = new FormData(event.currentTarget);
      submit(String(data.get("name")), String(data.get("profile")));
    }}>
      <label>{passive ? "Название наблюдения" : "Название стенда"}
        <input name="name" required pattern=".*\S.*" defaultValue={bench?.name} placeholder={passive ? "Например, Pi 3 · Аудитория 1" : "Например, BlackPill 01"} />
      </label>
      <label>Версия профиля
        <select name="profile" defaultValue={current?.id ?? ""} required>
          <option value="">Выберите профиль</option>
          {current && !profiles.some((p) => p.published.id === current.id) && (
            <option value={current.id}>Текущий · v{current.version}</option>
          )}
          {profiles.map((profile) => (
            <option key={profile.item_id} value={profile.published.id}>{profileName(profile)}</option>
          ))}
        </select>
      </label>
      <div className="actions">
        <button type="submit" className="primary" disabled={busy}>{passive ? "Создать наблюдение" : bench ? "Сохранить" : "Создать стенд"}</button>
        <button type="button" disabled={busy} onClick={cancel}>Отмена</button>
      </div>
    </form>
  );
}

function Ticket({ value, dismiss, passive }: { passive?: boolean; value: Invitation; dismiss: () => void }) {
  const [now, update] = useState(Date.now);
  useEffect(() => {
    const timer = setInterval(() => update(Date.now()), 1000);
    const cutoff = setTimeout(dismiss, Math.max(0, value.deadline - Date.now()));
    const hide = () => { if (document.hidden) dismiss(); };
    document.addEventListener("visibilitychange", hide);
    window.addEventListener("pagehide", dismiss);
    return () => {
      clearTimeout(cutoff);
      clearInterval(timer);
      document.removeEventListener("visibilitychange", hide);
      window.removeEventListener("pagehide", dismiss);
    };
  }, [value, dismiss]);
  if (now >= value.deadline) return null;
  return (
    <section className="note invite">
      <h3>Одноразовое приглашение</h3>
      <p>Скопируйте ключ в скрытое поле команды <b>crat-runner {passive ? "register-monitor-pi" : "register-virtual"}</b>. Повторный просмотр недоступен.</p>
      <code dir="ltr">{value.token}</code>
      <p>Скроется через {Math.ceil((value.deadline - now) / 1000)} с · Действует до {new Date(value.expires).toLocaleTimeString("ru")}</p>
      <button onClick={dismiss}>Скрыть ключ</button>
    </section>
  );
}

function Card({ api, lab, bench, profiles, instrument, incidents }: ScreenProps & {
  bench: Bench; profiles: Profile[]; instrument?: string; incidents?: (name: string) => void;
}) {

  return (
    <>
      <div className="heading">
        <h2>{bench.name}</h2>
        <BenchState bench={bench} />
      </div>
      <p>{profileLabel(bench, profiles)} · r{bench.revision}</p>
      <small>Виртуальный раннер · имя хоста не передаётся</small>
      <Instruments bench={bench} />
      <small>Последняя связь · {bench.last_seen ? new Date(bench.last_seen).toLocaleString("ru") : "Нет данных"}</small>
      {bench.problem && <p className="note">{bench.problem}</p>}
      <BenchHealth api={api} lab={lab} bench={bench} initial={instrument} incidents={incidents} />
    </>
  );
}

export default function BenchPanel({ api, lab, exit, actor }: ScreenProps & { actor: string; exit: () => void }) {
  const [target, jump] = useState<Target>({ pane: "benches" });
  const [directory, show] = useState<Directory>();
  const [sequence, refresh] = useState(0);
  const [config, edit] = useState("");
  const [message, notify] = useState("");
  const [error, fail] = useState("");
  const [busy, setBusy] = useState(false);
  const [waiting, setWaiting] = useState<Pending>();
  const [ticket, setTicket] = useState<Invitation>();
  const [save] = useState(() => configureBenches(api));
  const [createMonitor] = useState(() => prepareMonitor(api));
  const [drain] = useState(() => prepareDrain(api));
  const manage = mayManage(lab);

  const reload = useCallback(() => {
    setTicket(undefined);
    edit("");
    show(undefined);
    refresh((n) => n + 1);
  }, []);
  useEffect(() => {
    const controller = new AbortController();
    const signal = AbortSignal.any([controller.signal, AbortSignal.timeout(15000)]);
    readBenches(api, lab, signal).then((data) => {
      if (!controller.signal.aborted) show(data);
    }).catch((error) => {
      if (!controller.signal.aborted) fail(benchFailure(error));
    });
    return () => controller.abort();
  }, [api, lab, sequence]);

  useEffect(() => {
    if (!waiting) return;
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout>;
    const poll = async () => {
      try {
        const signal = AbortSignal.any([controller.signal, AbortSignal.timeout(15000)]);
        const result = await readOperation(api, waiting.id, signal);
        if (controller.signal.aborted) return;
        if (result.status === "PENDING" || result.status === "RUNNING") {
          timer = setTimeout(poll, 3000);
          return;
        }
        if (result.status === "SUCCEEDED") notify("Выполнено · " + actionTitles[waiting.action]);
        else fail(result.errors?.[0]?.message ?? "Стенд не подтвердил выполнение.");
      } catch (error) {
        if (controller.signal.aborted) return;
        fail(benchFailure(error));
      }
      setWaiting(undefined);
      reload();
    };
    void poll();
    return () => {
      clearTimeout(timer);
      controller.abort();
    };
  }, [api, waiting, reload]);

  async function perform(task: () => Promise<void>) {
    if (busy) return;
    setBusy(true);
    notify("");
    fail("");
    setTicket(undefined);
    try {
      await task();
    } catch (error) {
      fail(benchFailure(error));
    } finally {
      setBusy(false);
    }
  }

  function settings(bench?: Bench) {
    if (!directory) return null;
    const profiles = directory.profiles;
    const passive = target.pane === "pi";
    return <Settings passive={passive} busy={busy} bench={bench} profiles={profiles} cancel={() => edit("")}
      submit={(name, profile) => perform(async () => {
        const saved = passive
          ? await createMonitor(lab, name, profile, profiles, AbortSignal.timeout(15000))
          : await save(lab, name, profile, profiles, bench);
        notify("Сохранено · " + saved.name);
        reload();
      })}
    />;
  }

  async function issue(bench: Bench | Monitor) {
    try {
      const signal = AbortSignal.timeout(15000);
      const result = "bench_id" in bench
        ? await enrollMonitor(api, lab, bench, signal)
        : await invite(api, lab, bench, signal);
      if (document.hidden) reload();
      else setTicket({ ...result, bench: "bench_id" in bench ? bench.bench_id : bench.id });
    } catch (error) {
      reload();
      throw error;
    }
  }

  return (
    <>
      <section className="heading">
        <div>
          <h1>{manage && target.pane === "pi" ? "Пассивное наблюдение" : "Виртуальные стенды"}</h1>
          <p>{lab.name}{!manage && " · Только просмотр"}</p>
        </div>
        <div className="actions">
          <button disabled={busy} onClick={() => { fail(""); notify(""); reload(); }}><Icon name="sync" />Обновить</button>
          <button disabled={busy} onClick={exit}>К лабораториям</button>
        </div>
      </section>

      {error && <p className="note error" role="alert">{error}</p>}
      {message && <p className="note" role="status">{message}</p>}
      {waiting && <p className="note" role="status">{actionTitles[waiting.action]} · {waiting.action === "drain"
        ? "Ждём завершения текущего запуска. Прекращение отслеживания не отменит обслуживание."
        : "Ждём подтверждения от раннера"}
        {" "}<button onClick={() => { setWaiting(undefined); reload(); }}>Прекратить отслеживание</button>
      </p>}
      {!directory ? !error && <p role="status">Загружаем стенды…</p> : (
        <>
          {manage && <BenchMonitor key={target.pane === "notices" && target.device
            ? JSON.stringify(target.device) : "all"} target={target} jump={jump} api={api} lab={lab} benches={directory.items}
            schedule={manage && lab.roles.includes("admin") && !busy && !waiting ? (bench, run, reason) => {
              void perform(async () => {
                const operation = await drain(lab, bench, run, reason, AbortSignal.timeout(15000));
                setWaiting({ id: operation.id, action: "drain", bench: bench.id });
                reload();
              });
            } : undefined}
            locked={busy || !!config || !!ticket} />}
          {manage && target.pane === "pi" && <PiMonitors api={api} lab={lab}
            locked={busy || !!config || !!ticket || !!waiting}
            add={directory.profiles.length ? () => edit("new") : undefined}
            form={config === "new" ? settings() : undefined}
            issue={(monitor) => perform(() => issue(monitor))}
            ticket={ticket ? { id: ticket.bench, dismiss: reload, content: <Ticket passive value={ticket} dismiss={reload} /> } : undefined}
          />}
          {(!manage || target.pane === "benches") && <>
          {manage && <PiDiagnostics />}
          <div className="card box heading">
            <div>
              <b>Стендов · {directory.items.length}</b>
              <p>Готово · {directory.items.filter((b) => b.state === "READY").length} · Занято · {directory.items.filter((b) => b.state === "BUSY").length}</p>
            </div>
            {manage && directory.profiles.length > 0 && (
              <button className="primary" disabled={busy || !!config || !!ticket || !!waiting} onClick={() => edit("new")}>
                <Icon name="chip" />Добавить стенд
              </button>
            )}
            {lab.id === localDemo && <p>Лаборатория выделена для локальной демонстрации.</p>}
            {manage && !directory.profiles.length && <p>Сначала опубликуйте профиль стенда в материалах лаборатории. Личные профили недоступны.</p>}
          </div>
          {config === "new" && <section className="card box new-bench">
            <h2>Новый виртуальный стенд</h2>
            <p>Используйте отдельную тестовую лабораторию. Физическое оборудование не подключается.</p>
            {settings()}
          </section>}
          <BenchOverview initial={target.pane === "benches" ? target.bench : undefined}
            actor={actor} lab={lab.id} items={directory.items} profiles={directory.profiles}
            locked={busy || !!config || !!ticket}>
            {(bench) => (
              <section className="card box bench" key={bench.id}>
                <Card api={api} lab={lab} bench={bench} profiles={directory.profiles}
                  instrument={target.pane === "benches" && target.bench === bench.id ? target.instrument : undefined}
                  incidents={manage && !busy && !config && !ticket ? (instrument) => jump({
                    pane: "notices", device: { bench: bench.id, instrument },
                  }) : undefined}
                />
                {manage && ticket?.bench === bench.id && bench.state === "UNREGISTERED" &&
                  <Ticket value={ticket} dismiss={reload} />}
                {manage && config === bench.id && settings(bench)}
                {manage && !config && !ticket && (
                  <>
                    {canConfigure(bench) && (
                      <div className="actions">
                        {canInvite(bench) && <button className="primary" disabled={busy || !!waiting}
                          onClick={() => perform(() => issue(bench))}>Выдать приглашение</button>}
                        {canConfigure(bench) && <button disabled={busy || !!waiting} onClick={() => edit(bench.id)}>
                          Настроить
                        </button>}
                      </div>
                    )}
                    {!!allowedCommands(bench.state).length && (
                      <form className="bench-command" onSubmit={(event) => {
                        event.preventDefault();
                        const data = new FormData(event.currentTarget);
                        const action = data.get("action") as Command;
                        void perform(async () => {
                          const result = await requestCommand(api, lab, bench, action, String(data.get("reason")), AbortSignal.timeout(15000));
                          setWaiting({ id: result.id, action, bench: bench.id });
                          reload();
                        });
                      }}>
                        <label>Команда
                          <select name="action" required defaultValue="">
                            <option value="">Выберите действие</option>
                            {allowedCommands(bench.state).map((action) => (
                              <option key={action} value={action}>{commands[action]}</option>
                            ))}
                          </select>
                        </label>
                        <label>Основание
                          <input name="reason" required pattern=".*\S.*" placeholder="Причина обслуживания" />
                        </label>
                        <button disabled={busy || !!waiting} type="submit">Отправить команду</button>
                      </form>
                    )}
                  </>
                )}
              </section>
            )}
          </BenchOverview>
          </>}
        </>
      )}
    </>
  );
}
