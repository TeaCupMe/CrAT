import { StrictMode, Suspense, lazy, useEffect, useState } from "react";
import { createRoot } from "react-dom/client";
import { checkApi, healthPath } from "./health";
import "./style.css";
import { StaffSession } from "./staff/StaffSession";

const Panel = lazy(async () => ({ default: (await import("./staff/Panel")).Panel }));

const labels = {
  pending: "Проверяем соединение…",
  online: "API отвечает",
  offline: "Нет корректного ответа API",
};

function App() {
  const [status, setStatus] = useState<keyof typeof labels>("pending");
  const [attempt, setAttempt] = useState(0);

  useEffect(() => {
    const controller = new AbortController();
    const signal = AbortSignal.any([controller.signal, AbortSignal.timeout(5000)]);
    void checkApi(signal)
      .catch(() => false)
      .then((ok) => {
        if (!controller.signal.aborted) setStatus(ok ? "online" : "offline");
      });
    return () => controller.abort();
  }, [attempt]);

  return (
    <main>
      <header>
        <svg width="40" height="32" viewBox="0 0 40 32" aria-hidden="true">
          <path d="M1 25H10V7H24V25H39" fill="none" stroke="currentColor" strokeWidth="4" />
        </svg>
        CrAT
      </header>
      <h1>Проверка окружения</h1>
      <section data-status={status}>
        <div role="status">
          <strong>{labels[status]}</strong>
          <code>GET {healthPath}</code>
          {status === "offline" && (
            <p>
              Запустите <code>corepack pnpm dev:api</code> в корне проекта и повторите проверку.
            </p>
          )}
        </div>
        <button
          disabled={status === "pending"}
          onClick={() => {
            setStatus("pending");
            setAttempt((value) => value + 1);
          }}
        >
          Проверить снова
        </button>
      </section>
      <footer>Локальная разработка · Проверяется только связь с сервером CrAT.</footer>
    </main>
  );
}

function Root() {
  const [hash, setHash] = useState(location.hash);
  useEffect(() => {
    const change = () => setHash(location.hash);
    window.addEventListener("hashchange", change);
    return () => window.removeEventListener("hashchange", change);
  }, []);
  if (hash === "#staff") return <StaffSession />;
  return hash === "#health" ? (
    <div className="health">
      <App />
      <a href="#">Вернуться в панель</a>
    </div>
  ) : (
    <Suspense fallback={<p>Открываем деморежим…</p>}>
      <Panel />
    </Suspense>
  );
}

createRoot(document.getElementById("root")!).render(
  <StrictMode>
    <Root />
  </StrictMode>,
);
