import { describe, expect, it } from "vitest";
import { createStaffClient } from "./client";
import {
  createDraftCommands, normalizeYaml, readDraft, readMaterials, readVersion, readYaml, draftBody,
} from "./draftCommands";
import { examples } from "./materials";
import { parseSource } from "./visualModel";

const signal = new AbortController().signal;
const lab = crypto.randomUUID();
const item = crypto.randomUUID();

describe("Staff scenario library on live K5 routes", () => {
  it("imports each shipped example as a draft that the block editor can read", () => {
    for (const [name, source] of Object.entries(examples.scenario)) {
      const payload = draftBody("scenario", name, source, "LABORATORY");
      expect(payload.source_yaml).toEqual(normalizeYaml(source));
      if (source) expect(parseSource(payload.source_yaml).groups.length).toBeGreaterThan(0);
    }
  });

  it("rejects invalid UTF-8 and keeps Unicode, comments and final whitespace", async () => {
    await expect(readYaml(new Blob([new Uint8Array([255])]))).rejects.toThrow("UTF-8");
    const source = await readYaml(new Blob(["# Инициализация\r\n\r\n "]));
    expect(draftBody("scenario", " Мой ", source, "PRIVATE")).toEqual({
      name: "Мой", source_yaml: "# Инициализация\n\n ", schema_version: "1.0",
      kind: "scenario", visibility: "PRIVATE",
    });
    expect(() => draftBody("scenario", " ", "", "PRIVATE")).toThrow();
  });

  it("uses all visible pages and retains cards from each content tab", async () => {
    const seen: string[] = [];
    const api = createStaffClient(async (path) => {
      seen.push(String(path));
      return Response.json(seen.length === 1
        ? { items: [{ kind: "rubric" }], next_cursor: "last" }
        : { items: [{ kind: "scenario", item_id: item }], next_cursor: null });
    });
    const list = await readMaterials(api, lab, signal);
    expect(list.map((card) => card.kind)).toEqual(["rubric", "scenario"]);
    expect(list[1]?.item_id).toBe(item);
    expect(seen).toEqual([
      "/api/v1/staff/laboratories/" + lab + "/content",
      "/api/v1/staff/laboratories/" + lab + "/content?cursor=last",
    ]);
  });

  it("stops on repeated cursors and never opens a reply from another item", async () => {
    const api = createStaffClient(async () => Response.json({
      items: [], next_cursor: "loop", item_id: "other", kind: "scenario", reference: { id: "v1" },
    }));
    await expect(readMaterials(api, lab, signal)).rejects.toThrow("страницу");
    await expect(readDraft(api, item, "scenario")).rejects.toThrow("выбранному материалу");
    await expect(readVersion(api, item, "v1")).rejects.toThrow("Версия");
  });

  it("uses the same creation key after a lost response but a new key for a second draft", async () => {
    const keys: string[] = [];
    const body = draftBody("scenario", "Черновик", "steps: [", "LABORATORY");
    const api = createStaffClient(async (url, options) => {
      if (String(url).endsWith("/session")) return Response.json({ csrf_token: "csrf" });
      expect(String(url)).toBe("/api/v1/staff/laboratories/" + lab + "/content");
      expect(options?.method).toBe("POST");
      expect(JSON.parse(String(options?.body))).toEqual(body);
      const headers = new Headers(options?.headers);
      expect(headers.get("X-CSRF-Token")).toBe("csrf");
      keys.push(headers.get("Idempotency-Key")!);
      if (keys.length === 1) throw Error("lost response");
      return Response.json({ ...body, item_id: item, revision: 1 });
    });
    await api("getSession", {});
    const create = createDraftCommands(api);
    await expect(create("createContent", { path: { lab }, body })).rejects.toThrow("lost");
    await create("createContent", { path: { lab }, body });
    await create("createContent", { path: { lab }, body });
    expect(keys[0]).toBeTruthy();
    expect(keys[1]).toBe(keys[0]);
    expect(keys[2]).not.toBe(keys[1]);
  });
});
