import type { components, operations } from "../generated/api";
import { staffRoutes } from "../generated/staffRoutes";

export type Schema = components["schemas"];
export type Action = keyof typeof staffRoutes;
type Operation<K extends Action> = operations[K];
type Body<K extends Action> =
  Operation<K> extends { requestBody: { content: infer C } }
    ? C extends { "application/json": infer B }
      ? { body: B }
      : C extends { "multipart/form-data": { metadata: infer M } }
        ? { body: { metadata: M; firmware: Blob } }
        : never
    : { body?: never };
type Input<K extends Action> = Pick<Operation<K>["parameters"], "path" | "query"> &
  Body<K> & { signal?: AbortSignal } & (Operation<K> extends { parameters: { header: unknown } }
    ? { key: string }
    : { key?: never });
type Output<K extends Action> = Operation<K>["responses"] extends {
  200: { content: { "application/json": infer T } };
}
  ? T
  : Operation<K>["responses"] extends { 202: { content: { "application/json": infer T } } }
    ? T
    : Operation<K>["responses"] extends {
          200: { content: { "application/octet-stream": unknown } };
        }
      ? Blob
      : never;

export class StaffError extends Error {
  constructor(
    public status: number,
    public problem: Schema["ErrorResponse"],
  ) {
    super(problem.message);
  }
}

function multipart(value: unknown): value is { metadata: Schema["TestLaunch"]; firmware: Blob } {
  return typeof value === "object" && value !== null && "metadata" in value && "firmware" in value;
}

export function createStaffClient(send: typeof fetch = fetch) {
  let csrf: string | undefined;
  let epoch = 0;
  return async function request<K extends Action>(action: K, input: Input<K>): Promise<Output<K>> {
    const route = staffRoutes[action];
    const params: Record<string, string> = input.path ?? {};
    const path = route.path.replace(/\{(\w+)\}/g, (_, name: string) => {
      const value = params[name];
      if (!value || value === "." || value === "..") throw new Error("Отсутствует идентификатор");
      return encodeURIComponent(value);
    });
    const query = new URLSearchParams();
    for (const [k, v] of Object.entries(input.query ?? {})) {
      if (v !== undefined) query.set(k, String(v));
    }
    const binary = action === "downloadFirmware";
    const headers = new Headers({
      Accept: binary ? "application/octet-stream, application/json" : "application/json",
    });
    if (route.method !== "GET") {
      // A refresh may itself have failed while offline. A new manual command
      // can recover the session without retrying the previous write.
      if (!csrf && epoch > 0 && input.key) await request("getSession", {});
      if (!csrf || !input.key) throw new Error("Сначала получите сеанс и ключ команды");
      headers.set("X-CSRF-Token", csrf);
      headers.set("Idempotency-Key", input.key);
    }
    let payload: BodyInit | undefined;
    const body: unknown = input.body;
    if (multipart(body)) {
      const form = new FormData();
      form.append(
        "metadata",
        new Blob([JSON.stringify(body.metadata)], { type: "application/json" }),
      );
      form.append("firmware", body.firmware, "firmware.bin");
      payload = form;
    } else if (input.body) {
      headers.set("Content-Type", "application/json");
      payload = JSON.stringify(input.body);
    }
    const sessionChange =
      action === "getSession" || action === "loginStaff" || action === "logoutStaff";
    const sent = sessionChange ? ++epoch : epoch;
    const response = await send(path + (query.size ? "?" + query : ""), {
      method: route.method,
      credentials: "same-origin",
      cache: "no-store",
      redirect: "error",
      signal: input.signal,
      headers,
      body: payload,
    });
    if (!response.ok) {
      const problem: Schema["ErrorResponse"] = await response.json();
      if (!sessionChange && sent === epoch && (response.status === 401 || problem.code === "csrf_failed")) {
        // A failed read can also invalidate the previous CSRF token. Refresh
        // the session only; the caller decides whether to retry the operation.
        csrf = undefined;
        await request("getSession", {});
      }
      throw new StaffError(response.status, problem);
    }
    if (binary) {
      const file = await response.blob();
      const hash = await crypto.subtle.digest("SHA-256", await file.arrayBuffer());
      const sha256 = Array.from(new Uint8Array(hash), (v) => v.toString(16).padStart(2, "0")).join(
        "",
      );
      if (!file.size || sha256 !== response.headers.get("X-Content-SHA256"))
        throw new Error("Контрольная сумма прошивки не совпала");
      return file as Output<K>;
    }
    const result = await response.json();
    if (sessionChange && sent === epoch) csrf = (result as Schema["StaffSession"]).csrf_token;
    return result as Output<K>;
  };
}
export type StaffClient = ReturnType<typeof createStaffClient>;
