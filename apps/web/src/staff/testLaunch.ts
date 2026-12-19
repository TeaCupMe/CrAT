import { StaffError, type Schema, type StaffClient } from "./client";
import { canTest, readOperation, states, type Bench } from "./benchControl";
import { readMaterials } from "./draftCommands";
import { readPages } from "./session";

type Lab = Schema["Laboratory"];
type Card = Schema["ContentCard"];
type Options = Omit<Schema["TestLaunch"], "schema_version" | "firmware">;
type Choice = { key: string; label: string; options: Options };

export function testChoices(benches: Bench[], cards: Card[]) {
  const targets: Choice[] = [];
  const scenarios: Choice[] = [];
  const rubrics: Choice[] = [];
  const groups = new Map<string, Bench[]>();
  for (const bench of benches) {
    if (bench.state === "MAINTENANCE" || bench.state === "UNREGISTERED") continue;
    targets.push({ key: bench.id, label: bench.name + " · " + states[bench.state], options: { bench_id: bench.id } });
    const id = bench.profile.id;
    groups.set(id, [...(groups.get(id) ?? []), bench]);
  }
  for (const [id, group] of groups) {
    const name = cards.find((c) => c.kind === "hardware_profile" && c.published?.id === id)?.name;
    const profile = (name || "Профиль") + " · v" + group[0]!.profile.version;
    targets.push({
      key: "profile-" + id,
      label: profile + " · любой из " + group.map((b) => b.name).join(", "),
      options: { profile_version_id: id },
    });
  }
  for (const card of cards) {
    const { published, kind, name } = card;
    if (published && (kind === "scenario" || kind === "rubric")) {
      const list = kind === "scenario" ? scenarios : rubrics;
      list.push({
        key: published.id, label: name + " · v" + published.version,
        options: kind === "scenario" ? { scenario_version_id: published.id } : { rubric_version_id: published.id },
      });
    }
    if (kind === "scenario" && card.editable) {
      scenarios.push({
        key: "draft-" + card.item_id, label: name + " · мой черновик r" + card.revision,
        options: { draft_item_id: card.item_id, draft_revision: card.revision },
      });
    }
  }
  return { targets, scenarios, rubrics };
}

export async function readChoices(api: StaffClient, lab: Lab, signal: AbortSignal) {
  if (!canTest(lab)) throw Error("Нет доступа");
  const [benches, cards] = await Promise.all([
    readPages(signal, (cursor) => api("listBenches", { path: { lab: lab.id }, query: { cursor }, signal })),
    readMaterials(api, lab.id, signal),
  ]);
  return testChoices(benches, cards);
}

export class LaunchProblem extends Error {}

export function explainTrial(error: unknown) {
  if (error instanceof LaunchProblem) return error.message;
  if (error instanceof StaffError) {
    if (error.status === 401) return "Войдите заново.";
    if (error.status === 403 || error.status === 404) return "Проверьте доступ к лаборатории, её материалам и запуску.";
    if (error.problem.code === "revision_conflict") return "Черновик изменился. Обновите список и проверьте ревизию.";
    if (error.problem.code === "bench_not_ready") return "Стенд недоступен. Для журнала фаз нужен раннер с протоколом 1.1.";
    if (error.status === 413) return "Размер файла превышает ограничение сервера.";
    if (error.status === 422) return "Проверьте контрольный файл и совместимость сценария, профиля стенда и рубрики.";
  }
  return "Не удалось получить ответ сервера.";
}

async function sample(file: Blob) {
  if (!file.size || file.size > 65536) throw new LaunchProblem("Выберите файл размером от 1 до 65 536 байт.");
  const bytes = await file.arrayBuffer();
  // The eight byte vector header precedes the simulator marker. Only the server
  // can match the entire image to the pinned hardware profile.
  const marker = new TextDecoder().decode(bytes.slice(8));
  if (!/^CrAT SIMULATION ONLY v1 (stm32f103c8t6|stm32f411ceu6) (reference|partial)$/.test(marker))
    throw new LaunchProblem("Выберите reference.bin или partial.bin из генератора симулятора.");
  const hash = await crypto.subtle.digest("SHA-256", bytes);
  const sha256 = Array.from(new Uint8Array(hash), (v) => v.toString(16).padStart(2, "0")).join("");
  return { sha256, firmware: new Blob([bytes], { type: "application/octet-stream" }) };
}

export function createTrial(api: StaffClient) {
  // Both IDs are part of the original request. An explicit retry after a lost
  // response must use the same metadata, even if the file was selected again.
  let pending: { fingerprint: string; key: string; object_id: string } | undefined;
  return async (lab: Lab, choices: ReturnType<typeof testChoices>, data: FormData) => {
    const target = choices.targets.find((c) => c.key === data.get("target"));
    const scenario = choices.scenarios.find((c) => c.key === data.get("scenario"));
    const rubric = choices.rubrics.find((c) => c.key === data.get("rubric"));
    const file = data.get("firmware");
    if (!canTest(lab) || !target || !scenario || (data.get("rubric") && !rubric) || !(file instanceof Blob))
      throw new LaunchProblem("Проверьте стенд, выбранные материалы и файл.");
    const { sha256, firmware } = await sample(file);
    const options = { ...target.options, ...scenario.options, ...rubric?.options };
    const fingerprint = JSON.stringify([lab.id, options, sha256]);
    if (pending?.fingerprint !== fingerprint)
      pending = { fingerprint, key: crypto.randomUUID(), object_id: crypto.randomUUID() };
    const metadata: Schema["TestLaunch"] = {
      schema_version: "1.0", ...options,
      firmware: { object_id: pending.object_id, sha256, size_bytes: firmware.size },
    };
    const operation = await api("launchTest", {
      path: { lab: lab.id }, key: pending.key, body: { metadata, firmware }, signal: AbortSignal.timeout(30000),
    });
    pending = undefined;
    return operation;
  };
}

export async function readTrial(api: StaffClient, id: string, signal: AbortSignal) {
  const operation = await readOperation(api, id, signal);
  let run: Schema["Run"] | undefined;
  if (operation.status !== "PENDING") {
    try {
      run = await api("getTestRun", { path: { id }, signal });
      if (run.id !== id || run.origin.type !== "TEST" || run.origin.request_id !== id)
        throw new LaunchProblem("Ответ не соответствует тестовому запуску.");
    } catch (error) {
      // A failed request may have expired before any runner claimed it.
      if (!(error instanceof StaffError && error.status === 404 && operation.status === "FAILED")) throw error;
    }
  }
  return { operation, run };
}

export function trialHistory(actor: string, lab: string) {
  const key = "crat.trial." + actor + "." + lab;
  return {
    read() {
      try {
        const id = sessionStorage.getItem(key);
        return id && /^[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}$/i.test(id) ? id : "";
      } catch { return ""; }
    },
    save(id: string) {
      try {
        if (id) sessionStorage.setItem(key, id);
        else sessionStorage.removeItem(key);
        return true;
      } catch { return false; }
    },
  };
}
