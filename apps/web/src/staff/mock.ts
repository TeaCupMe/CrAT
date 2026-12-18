import { normalizeYaml } from "./draftCommands";
import sample from "../../../../examples/contracts/staff.json";
import type { Schema } from "./client";
import { staffRoutes } from "../generated/staffRoutes";

type Fixture = {
  session: Schema["StaffSession"];
  labs: Schema["Laboratory"][];
  bench: Schema["Bench"];
  assignment: Schema["AssignmentCard"];
  draft: Schema["ContentDraft"];
  attempts: Schema["AttemptPage"];
  report: Schema["StaffReport"];
  preview: Schema["RecalculationPreview"];
};
const fixture = sample as Fixture;
const page = (items: unknown[]) => ({ schema_version: "1.0", items, next_cursor: null });
const ok = (body: unknown, status = 200) => Response.json(body, { status });
function failure(status: number, code: string, message: string) {
  const error: Schema["ErrorResponse"] = {
    code,
    message,
    issues: [],
    request_id: crypto.randomUUID(),
    retryable: false,
  };
  return Response.json(error, { status });
}
const missing = () => failure(404, "not_found", "Объект недоступен в этой лаборатории");
const denied = () => failure(403, "forbidden", "Недостаточно прав для этого действия");
const conflict = () =>
  failure(409, "revision_conflict", "Данные изменились. Обновите версию перед сохранением.");
export const schema = "1.0" as const;

function reportFor(item: Schema["AttemptRow"], base: Schema["StaffReport"]): Schema["StaffReport"] {
  if (!item.grade) throw new Error("Нет оценки");
  const score = Number(item.grade.value);
  const points: Record<number, number[]> = {
    100: [10, 30, 15, 15, 15, 15],
    95: [10, 25, 15, 15, 15, 15],
    90: [10, 30, 15, 15, 15, 5],
    85: [10, 30, 15, 15, 15, 0],
    80: [10, 20, 5, 15, 15, 15],
    65: [10, 10, 0, 15, 15, 15],
  };
  const criteria = base.criteria.map((c, i) => {
    const earned = String(points[score]?.[i] ?? c.earned);
    const explanation =
      earned === c.maximum
        ? i === 5
          ? "На неизвестные команды получен ответ ERROR."
          : c.explanation
        : i === 5
          ? c.explanation
          : "Часть проверок пропущена после тайм-аута ответа.";
    return {
      ...c,
      earned,
      explanation:
        earned !== c.maximum && (score === 90 || score === 95)
          ? "По рубрике v4 засчитана часть баллов за этот критерий."
          : explanation,
    };
  });
  return {
    ...base,
    attempt_id: item.id,
    grade: item.grade,
    criteria,
    evaluation_id: crypto.randomUUID(),
    run_id: crypto.randomUUID(),
    feedback:
      score === 100
        ? "Все критерии выполнены."
        : score === 85
          ? base.feedback
          : "Проверьте время ответа на команды ON и OFF.",
  };
}

async function digest(source: string) {
  const hash = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(source));
  return Array.from(new Uint8Array(hash), (v) => v.toString(16).padStart(2, "0")).join("");
}

// Local UI fixture. No request is forwarded to a real server.
export function createStaffMock() {
  const { session, labs, attempts, report, draft, assignment, bench, preview } =
    structuredClone(fixture);
  const [teacher, engineer, admin] = labs;
  if (!teacher || !engineer || !admin) throw new Error("Отсутствуют лаборатории");
  const actor = session.user;
  const versions: Schema["PublishedContent"][] = [];
  const ready = digest(draft.source_yaml).then((sha256) => {
    if (!draft.published) return;
    draft.published.sha256 = sha256;
    versions.push({
      schema_version: schema,
      item_id: draft.item_id,
      kind: draft.kind,
      reference: draft.published,
      source_yaml: fixture.draft.source_yaml,
      published_at: draft.updated_at,
      comment: "Образец первой лабораторной",
    });
  });
  const reports = new Map(
    attempts.items.filter((a) => a.grade).map((a) => [a.id, reportFor(a, report)]),
  );
  const benches = labs.map((l, i) => ({
    ...structuredClone(bench),
    id: i ? crypto.randomUUID() : bench.id,
    lab: l.id,
  }));
  const fault = {
    ...structuredClone(bench),
    name: "BluePill 02",
    id: crypto.randomUUID(),
    lab: teacher.id,
    state: "FAULTED" as const,
    problem: "Программатор J-Link не отвечает. Требуется диагностика.",
  };
  fault.instruments.forEach((i) => {
    if (i.instrument === "probe") i.status = "FAILED";
  });
  benches.push(fault);
  const receipts = new Map<string, { fingerprint: string; response: Response }>();
  const previews = new Map<string, Schema["RecalculationPreview"]>();
  const operations = new Map<string, Schema["Operation"]>();
  function operation(id: string, total: number) {
    const result: Schema["Operation"] = {
      schema_version: schema,
      id,
      total,
      processed: total,
      status: "SUCCEEDED",
      errors: [],
    };
    operations.set(id, result);
    return ok(result, 202);
  }
  const send: typeof fetch = async (resource, init) => {
    await ready;
    const url = new URL(String(resource), "https://mock.invalid");
    const method = init?.method ?? "GET";
    const entry = Object.entries(staffRoutes).find(
      ([, route]) =>
        route.method === method &&
        new RegExp("^" + route.path.replace(/\{\w+\}/g, "[^/]+") + "$").test(url.pathname),
    );
    if (!entry) return missing();
    const [action, route] = entry;
    const segments = url.pathname.split("/");
    const part = (name: string) => segments[route.path.split("/").indexOf("{" + name + "}")];
    const id = part("id") ?? "";
    const lab = labs.find((l) => l.id === part("lab"));
    const headers = new Headers(init?.headers);
    const body = typeof init?.body === "string" ? JSON.parse(init.body) : {};
    // Complete asynchronous work before the atomic access, replay and revision checks.
    const sha256 = action === "publishDraft" ? await digest(draft.source_yaml) : "";
    if (action === "getSession") return ok(session);
    if (!session.user && action !== "loginStaff")
      return failure(401, "unauthenticated", "Сеанс завершён");
    const key = headers.get("Idempotency-Key") ?? "";
    const fingerprint = JSON.stringify([method, url.pathname, body]);
    const transition = action === "loginStaff" || action === "logoutStaff";
    if (method !== "GET") {
      if (headers.get("X-CSRF-Token") !== session.csrf_token)
        return failure(403, "csrf_failed", "Получите новый сеанс");
      if (!key) return failure(400, "invalid_idempotency_key", "Нет ключа команды");
      if (
        !draft.editable &&
        ["saveDraft", "validateDraft", "publishDraft", "restoreDraft"].includes(action)
      )
        return denied();
      const replay = receipts.get(key);
      if (!transition && replay)
        return replay.fingerprint === fingerprint
          ? replay.response.clone()
          : failure(409, "idempotency_conflict", "Ключ уже использован с другими параметрами");
    }
    if (part("lab") && !lab) return missing();
    function handle(): Response {
      switch (action) {
        case "loginStaff":
        case "logoutStaff":
          if (action === "loginStaff" && (body.username !== "demo" || body.password !== "demo"))
            return failure(401, "unauthenticated", "Неверный демонстрационный логин");
          session.user = action === "loginStaff" ? actor : null;
          session.csrf_token = crypto.randomUUID();
          // This demo has one actor. Like the API, keep receipts across session renewal.
          return ok(session);
        case "listLaboratories":
          return ok(page(labs));
        case "renameLaboratory":
          if (!lab?.permissions.includes("manage_members")) return denied();
          if (lab.revision !== body.expected_revision) return conflict();
          lab.name = body.name;
          lab.revision++;
          return ok(lab);
        case "listAssignments":
          return lab?.permissions.includes("read_attempts") ? ok(page([assignment])) : denied();
        case "setReportPolicy":
          if (id !== assignment.id) return missing();
          if (assignment.revision !== body.expected_revision) return conflict();
          assignment.report_mode = body.mode;
          for (const report of reports.values()) {
            for (const criterion of report.criteria) {
              criterion.visible =
                body.mode !== "minimal" && body.visible_criteria.includes(criterion.id);
            }
          }
          assignment.revision++;
          return ok(assignment);
        case "listAttempts": {
          if (!lab?.permissions.includes("read_attempts")) return denied();
          const get = (name: string) => url.searchParams.get(name);
          const rows = attempts.items.filter(
            (row) =>
              (!get("status") || get("status") === row.status) &&
              (!get("assignment_id") || get("assignment_id") === row.assignment_id) &&
              row.student.toLowerCase().includes(get("search")?.toLowerCase() ?? ""),
          );
          const start = Number(get("cursor") ?? 0),
            end = start + Number(get("limit") ?? 50);
          return ok({
            ...page(rows.slice(start, end)),
            next_cursor: end < rows.length ? String(end) : null,
          });
        }
        case "getStaffReport":
          return reports.has(id) ? ok(reports.get(id)) : missing();
        case "requestExtraRun": {
          const row = attempts.items.find((a) => a.id === id);
          if (!row) return missing();
          if (!body.reason?.trim()) return failure(422, "validation_error", "Укажите причину");
          if (row.status !== "TECHNICAL_ERROR" && row.status !== "INCONCLUSIVE") return conflict();
          row.status = "QUEUED";
          row.bench_name = null;
          row.problem = null;
          return operation(crypto.randomUUID(), 1);
        }
        case "listBenches":
          return ok(page(benches.filter((b) => b.lab === lab?.id).map(({ lab: _, ...v }) => v)));
        case "commandBench": {
          const b = benches.find((b) => b.id === id);
          if (!b) return missing();
          if (!labs.find((l) => l.id === b.lab)?.permissions.includes("manage_benches"))
            return denied();
          if (b.revision !== body.expected_revision) return conflict();
          b.state = body.action === "maintenance" ? "MAINTENANCE" : "READY";
          b.revision++;
          return operation(crypto.randomUUID(), 1);
        }
        case "listContent": {
          const { source_yaml: _, ...card } = draft;
          return ok(page(lab?.id === teacher!.id ? [card] : []));
        }
        case "listVersions": {
          if (id !== draft.item_id) return missing();
          const start = Number(url.searchParams.get("cursor") ?? 0);
          const end = start + Number(url.searchParams.get("limit") ?? 50);
          return ok({
            ...page(versions.slice(start, end).map((version) => version.reference)),
            next_cursor: end < versions.length ? String(end) : null,
          });
        }
        case "restoreDraft": {
          const version = versions.find((v) => v.reference.id === id);
          if (!version) return missing();
          if (body.expected_revision !== draft.revision) return conflict();
          draft.source_yaml = version.source_yaml;
          draft.updated_at = new Date().toISOString();
          draft.revision++;
          return ok(draft);
        }
        case "getVersion":
          return versions.some((v) => v.reference.id === id)
            ? ok(versions.find((v) => v.reference.id === id))
            : missing();
        case "getDraft":
          return id === draft.item_id ? ok(draft) : missing();
        case "saveDraft":
        case "validateDraft":
        case "publishDraft": {
          if (id !== draft.item_id) return missing();
          if (body.expected_revision !== draft.revision) return conflict();
          if (action === "saveDraft") {
            draft.source_yaml = body.source_yaml;
            draft.updated_at = new Date().toISOString();
            draft.revision++;
            return ok(draft);
          }
          // Controlled U1 example, full DSL diagnostics are provided by C4 in D1.
          const lines = draft.source_yaml.split("\n");
          const bad = lines.findIndex((l) => l.includes("PA99"));
          const valid = normalizeYaml(draft.source_yaml).trimEnd() === normalizeYaml(fixture.draft.source_yaml).trimEnd();
          if (action === "validateDraft")
            return ok({
              schema_version: schema,
              revision: draft.revision,
              compatible_benches: valid ? [bench.id] : [],
              diagnostics: valid
                ? []
                : [
                    {
                      severity: "error",
                      code: "example",
                      message:
                        bad < 0
                          ? "Макет проверяет только эталонный сценарий. Верните исходный текст."
                          : "Вывод PA99 отсутствует на STM32F103C8T6. Выберите PA5.",
                      line: bad < 0 ? 1 : bad + 1,
                      column: bad < 0 ? 1 : lines[bad]!.indexOf("PA99") + 1,
                    },
                  ],
            });
          if (!valid) return failure(422, "validation_error", "Исправьте сценарий");
          draft.published = {
            id: crypto.randomUUID(),
            version: (draft.published?.version ?? 0) + 1,
            sha256,
          };
          const version = {
            schema_version: schema,
            item_id: id,
            kind: draft.kind,
            reference: draft.published,
            source_yaml: draft.source_yaml,
            published_at: new Date().toISOString(),
            comment: body.comment,
          };
          versions.unshift(version);
          return ok(version);
        }
        case "previewRecalculation": {
          if (body.attempt_ids.some((key: string) => !attempts.items.some((a) => a.id === key)))
            return denied();
          const rows = attempts.items
            .filter((a) => body.attempt_ids.includes(a.id))
            .map((a) => {
              const base = preview.rows.find((r) => r.attempt_id === a.id);
              const previous = a.grade ? { value: a.grade.value, scale: a.grade.scale } : null;
              const excluded = base?.excluded ?? (previous ? null : ("insufficient_data" as const));
              return {
                attempt_id: a.id,
                expected_revision: a.grade?.revision ?? 0,
                previous,
                excluded,
                proposed: excluded ? null : (base?.proposed ?? previous),
                evaluation_id: excluded ? null : crypto.randomUUID(),
              };
            });
          if (!rows.length) return failure(422, "validation_error", "Выберите попытки");
          const operation_id = crypto.randomUUID();
          previews.set(operation_id, { schema_version: schema, operation_id, rows });
          return operation(operation_id, rows.length);
        }
        case "getOperation":
          return operations.has(id) ? ok(operations.get(id)) : missing();
        case "getRecalculation":
          return previews.has(id) ? ok(previews.get(id)) : missing();
        case "confirmRecalculation": {
          const snapshot = previews.get(id);
          if (!snapshot) return missing();
          const selected = snapshot.rows.filter(
            (r) => r.evaluation_id && body.evaluation_ids.includes(r.evaluation_id),
          );
          if (!selected.length || selected.length !== body.evaluation_ids.length) return denied();
          for (const r of selected) {
            const row = attempts.items.find((a) => a.id === r.attempt_id);
            if (row?.grade?.revision !== r.expected_revision) return conflict();
          }
          for (const r of selected) {
            const row = attempts.items.find((a) => a.id === r.attempt_id)!;
            row.grade = { ...r.proposed!, revision: r.expected_revision + 1 };
            const old = reports.get(row.id)!;
            reports.set(row.id, {
              ...old,
              grade: row.grade,
              evaluation_id: r.evaluation_id!,
              feedback: "Оценка пересчитана по новой версии рубрики.",
              delivery: "pending",
              criteria: reportFor(row, old).criteria,
            });
          }
          return operation(crypto.randomUUID(), selected.length);
        }
        default:
          return missing();
      }
    }
    const response = handle();
    if (response.ok && method !== "GET" && !transition)
      receipts.set(key, { fingerprint, response: response.clone() });
    return response;
  };
  return {
    send,
    sample: fixture.draft.source_yaml,
    setEditable: (editable: boolean) => {
      draft.editable = editable;
    },
    concurrentEdit: () => {
      draft.revision++;
      draft.source_yaml += "# Изменено в другой вкладке\n";
    },
  };
}
