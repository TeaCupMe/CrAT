import { useEffect, useState } from "react";
import type { Schema, StaffClient } from "./client";
import { explainTrial, LaunchProblem } from "./testLaunch";

const messages = {
  NO_RUBRIC: "Запуск выполнен без рубрики.",
  INCONCLUSIVE: "Погрешность измерений не позволяет однозначно определить балл.",
  TECHNICAL_ERROR: "Недостаточно достоверных измерений для расчёта.",
  CONFIGURATION_ERROR: "Метрики запуска несовместимы с выбранной рубрикой.",
};
const reasons: Record<string, string> = {
  not_applicable: "Не применяется", gate_failed: "Не выполнено условие допуска",
  requires_failed: "Не выполнено обязательное условие", zero_maximum: "Без баллов",
  checks_failed: "Не все проверки пройдены", skipped: "Пропущено", timeout: "Истекло время",
};

export async function readTestScore(api: StaffClient, id: string, signal: AbortSignal) {
  const score = await api("getTestScore", { path: { id }, signal });
  const graded = score.status === "COMPLETED";
  if (score.test_id !== id || (score.status === "NO_RUBRIC") !== (score.rubric === null) ||
      graded !== !!score.grade || graded !== !!score.criteria.length || score.criteria.some(c => c.visible))
    throw new LaunchProblem("Ответ не соответствует пробному расчёту.");
  return score;
}

export default function TestScore({ api, id }: { api: StaffClient; id: string }) {
  const [score, set] = useState<Schema["TestScore"]>();
  const [error, fail] = useState("");
  const [retry, refresh] = useState(0);
  useEffect(() => {
    const controller = new AbortController();
    set(undefined);
    fail("");
    const signal = AbortSignal.any([controller.signal, AbortSignal.timeout(30000)]);
    readTestScore(api, id, signal).then(data => {
      if (!controller.signal.aborted) set(data);
    }).catch(e => {
      if (!controller.signal.aborted) fail(explainTrial(e));
    });
    return () => controller.abort();
  }, [api, id, retry]);
  if (error) return <div>
    <p role="alert">Пробный расчёт недоступен. {error}</p>
    <button onClick={() => refresh(retry + 1)}>Запросить расчёт заново</button>
  </div>;
  if (!score) return <p role="status">Проверяем измерения по рубрике…</p>;
  if (score.status !== "COMPLETED") return <p role="status">{messages[score.status]}</p>;
  return <section className="trial-score">
    <h3>Пробный балл · {score.grade?.value.replace(".", ",")} из {score.grade?.scale.maximum}</h3>
    <small>Рубрика v{score.rubric?.version} · Движок {score.engine_version} · Только для вас</small>
    <dl>
      {score.criteria.map(c => <div key={c.id}>
        <dt>{c.name}</dt>
        <dd><strong>{c.earned.replace(".", ",")} / {c.maximum.replace(".", ",")}</strong>
          <small>{reasons[c.explanation] ?? c.explanation}</small></dd>
      </div>)}
    </dl>
  </section>;
}
