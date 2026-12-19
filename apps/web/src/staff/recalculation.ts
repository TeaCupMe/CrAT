import { StaffError, type Schema, type StaffClient } from "./client";
import { readMaterials } from "./draftCommands";
import { readPages } from "./session";
import { canEditPolicy, type Card } from "./reportPolicies";

export type Row = Schema["AttemptRow"];
export type Preview = Schema["RecalculationPreview"];
export type Job = { stage: "preview" | "confirm"; id: string; rubric: string };
export type Context = { actor: string; lab: Schema["Laboratory"]; card: Card };
export type Rubric = Schema["ContentCard"] & { published: Schema["VersionRef"] };
type Grade = Schema["Grade"];
export const limit = 100;
const uuid = /^[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}$/i;

// Tab-scoped pointers only. Every restoration reads the authorized K5 resources again.
function storageKey({ actor, lab, card }: Context) {
  return ["crat", "recalculation", actor, lab.id, card.id].join(".");
}

export function restore(scope: Context): Job | undefined {
  try {
    const value = sessionStorage.getItem(storageKey(scope));
    if (!value) return;
    const { stage, id, rubric } = JSON.parse(value);
    if (canEditPolicy(scope.lab) && (stage === "preview" || stage === "confirm") &&
        typeof id === "string" && uuid.test(id) && typeof rubric === "string" && uuid.test(rubric))
      return { stage, id, rubric };
  } catch {
    // Storage can be disabled in a private tab.
  }
}

export function remember(scope: Context, job?: Job) {
  try {
    if (job) sessionStorage.setItem(storageKey(scope), JSON.stringify({
      stage: job.stage, id: job.id, rubric: job.rubric,
    }));
    else sessionStorage.removeItem(storageKey(scope));
    return true;
  } catch {
    return false;
  }
}

function requireTeacher(scope: Context) {
  if (!canEditPolicy(scope.lab) || !scope.lab.permissions.includes("read_attempts"))
    throw Error("Недостаточно прав на перерасчёт.");
}

export async function readInputs(api: StaffClient, scope: Context, signal: AbortSignal) {
  requireTeacher(scope);
  const { lab, card } = scope;
  const [attempts, materials] = await Promise.all([
    readPages(signal, (cursor) => api("listAttempts", {
      path: { lab: lab.id }, query: { cursor, assignment_id: card.id }, signal,
    })),
    readMaterials(api, lab.id, signal),
  ]);
  if (attempts.some((a) => a.assignment_id !== card.id || a.check_version_id !== card.check.id))
    throw Error("Попытка не относится к выбранной привязке.");
  const rubrics = materials.filter((c): c is Rubric => c.kind === "rubric" && !!c.published
    && (c.visibility === "LABORATORY" || c.visibility === "GLOBAL"));
  return { attempts, rubrics };
}

export type Inputs = Awaited<ReturnType<typeof readInputs>>;

function validIds(selected: string[], allowed: string[]) {
  return selected.length > 0 && selected.length <= limit && new Set(selected).size === selected.length
    && selected.every((id) => allowed.includes(id));
}

export function choices(preview: Preview) {
  return preview.rows.filter((r) => !r.excluded && r.proposed && r.evaluation_id)
    .map((r) => r.evaluation_id!);
}

export function recalculationClient(api: StaffClient, scope: Context) {
  let pending: { payload: string; key: string } | undefined;
  function key(payload: string) {
    if (pending?.payload !== payload) pending = { payload, key: crypto.randomUUID() };
    return pending.key;
  }

  async function start(inputs: Inputs, attempts: string[], rubric: string, signal: AbortSignal): Promise<Job> {
    requireTeacher(scope);
    const allowed = inputs.attempts.filter((r) =>
      r.assignment_id === scope.card.id && r.check_version_id === scope.card.check.id).map((r) => r.id);
    if (!validIds(attempts, allowed) || !inputs.rubrics.some((r) => r.published.id === rubric))
      throw Error("Проверьте выбор попыток и рубрики.");
    const body = { schema_version: "1.0" as const, attempt_ids: attempts, rubric_version_id: rubric };
    const result = await api("previewRecalculation", { body, signal, key: key(JSON.stringify(body)) });
    pending = undefined;
    return { stage: "preview", id: result.id, rubric };
  }

  async function status(job: Job, signal: AbortSignal) {
    requireTeacher(scope);
    const result = await api("getOperation", { path: { id: job.id }, signal });
    if (result.id !== job.id) throw Error("Ответ относится к другой операции.");
    return result;
  }

  async function preview(job: Job, inputs: Inputs, total: number, signal: AbortSignal) {
    requireTeacher(scope);
    if (job.stage !== "preview") throw Error("Предпросмотр недоступен.");
    const data = await api("getRecalculation", { path: { id: job.id }, signal });
    const ids = data.rows.map((r) => r.attempt_id);
    if (data.operation_id !== job.id || data.rows.length !== total ||
        !validIds(ids, inputs.attempts.map((a) => a.id)))
      throw Error("Предпросмотр не соответствует заданию.");
    return data;
  }

  async function confirm(job: Job, data: Preview, ids: string[], signal: AbortSignal): Promise<Job> {
    requireTeacher(scope);
    if (job.stage !== "preview" || job.id !== data.operation_id || !validIds(ids, choices(data)))
      throw Error("Проверьте выбранные оценки.");
    const body = { schema_version: "1.0" as const, evaluation_ids: ids };
    const result = await api("confirmRecalculation", {
      path: { id: job.id }, body, signal, key: key(JSON.stringify([job.id, body])),
    });
    pending = undefined;
    return { stage: "confirm", id: result.id, rubric: job.rubric };
  }

  return { start, status, preview, confirm };
}

export function gradeText(grade?: Grade | null) {
  return grade ? grade.value + " из " + grade.scale.maximum : "Нет оценки";
}

// Grade amounts are decimal strings and the scales can differ. Compare exact fractions.
export function difference(row: Schema["PreviewRow"]) {
  if (row.excluded === "manual_override") return "Ручная оценка или конфликт с Moodle";
  if (!row.proposed) return "Недостаточно данных";
  if (!row.previous) return "Новая оценка";
  const values = [row.previous.value, row.previous.scale.maximum, row.proposed.value, row.proposed.scale.maximum];
  const places = Math.max(...values.map((v) => v.split(".")[1]?.length ?? 0));
  const amount = (v: string) => {
    const [whole, part = ""] = v.split(".");
    return BigInt(whole + part.padEnd(places, "0"));
  };
  const before = amount(row.previous.value) * amount(row.proposed.scale.maximum);
  const after = amount(row.proposed.value) * amount(row.previous.scale.maximum);
  return after < before ? "Снижение" : after > before ? "Повышение" : "Без изменений";
}

export const outdated = "Оценки или исходные данные изменились. Создайте новый предпросмотр.";

export function failure(error: unknown) {
  if (error instanceof StaffError) {
    if (error.status === 409) return outdated;
    if (error.status === 422) return "Проверьте выбор попыток и совместимость рубрики.";
  }
  return "Ответ сервера не получен. Проверьте соединение и повторите запрос.";
}
