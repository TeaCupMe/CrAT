import type { paths } from "./generated/api";

export const healthPath = "/api/v1/system/health" satisfies keyof paths;
type Health = paths[typeof healthPath]["get"]["responses"][200]["content"]["application/json"];
const expected = { service: "crat-api", status: "ok" } satisfies Health;

export async function checkApi(signal: AbortSignal): Promise<boolean> {
  const response = await fetch(healthPath, { signal, cache: "no-store" });
  if (!response.ok) return false;
  const body: unknown = await response.json();
  return (
    !!body &&
    typeof body === "object" &&
    "service" in body &&
    body.service === expected.service &&
    "status" in body &&
    body.status === expected.status
  );
}
