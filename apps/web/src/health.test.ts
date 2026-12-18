import { afterEach, expect, it, vi } from "vitest";
import { checkApi } from "./health";

afterEach(() => vi.unstubAllGlobals());

it.each([
  [200, { service: "crat-api", status: "ok" }, true],
  [503, { service: "crat-api", status: "ok" }, false],
  [200, { service: "another-api", status: "ok" }, false],
  [200, null, false],
] as const)("checks HTTP %i and the service identity %j", async (status, body, ok) => {
  const request = vi.fn().mockResolvedValue(Response.json(body, { status }));
  vi.stubGlobal("fetch", request);
  const signal = new AbortController().signal;
  expect(await checkApi(signal)).toBe(ok);
  expect(request).toHaveBeenCalledWith("/api/v1/system/health", { signal, cache: "no-store" });
});
