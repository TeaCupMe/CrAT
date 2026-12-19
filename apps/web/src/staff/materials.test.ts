import { describe, expect, it } from "vitest";
import { parse } from "yaml";
import { createStaffClient, type Schema } from "./client";
import { createDraftCommands } from "./draftCommands";
import { assembleCheck, canUse, examples, mayListInMoodle, type Kind } from "./materials";

const teacher: Schema["Laboratory"] = {
  id: crypto.randomUUID(), name: "lab", roles: ["teacher"], permissions: ["publish_checks"],
  schema_version: "1.0", revision: 1,
};

function material(kind: Kind, visibility: Schema["Visibility"] = "LABORATORY"): Schema["ContentCard"] {
  return {
    kind, visibility, schema_version: "1.0", item_id: crypto.randomUUID(),
    name: "Материал", updated_at: new Date().toISOString(), revision: 2,
    published: { id: crypto.randomUUID(), version: 1, sha256: "a".repeat(64) }, editable: true,
  };
}

describe("K5 check assembly and Moodle publication", () => {
  it("uses only published inputs at least as visible as the output", () => {
    const privateCard = material("scenario", "PRIVATE");
    expect(canUse(privateCard, "PRIVATE")).toBe(true);
    expect(canUse(privateCard, "LABORATORY")).toBe(false);
    expect(canUse(privateCard, "GLOBAL")).toBe(false);
    expect(canUse(material("scenario"), "GLOBAL")).toBe(false);
    expect(canUse(material("scenario", "GLOBAL"), "LABORATORY")).toBe(true);
    expect(canUse({ ...privateCard, published: null }, "PRIVATE")).toBe(false);
  });

  it("rejects a hidden or substituted dependency before requesting the scenario", async () => {
    const cards = [material("scenario"), material("rubric", "PRIVATE"), material("hardware_requirements")];
    const data = new FormData();
    cards.forEach((card) => data.set(card.kind, card.published!.id));
    let count = 0;
    const api = createStaffClient(async () => { count++; throw Error("unexpected"); });
    await expect(assembleCheck(api, cards, data, "LABORATORY")).rejects.toThrow("доступную версию");
    data.set("rubric", data.get("scenario")!);
    await expect(assembleCheck(api, cards, data, "PRIVATE")).rejects.toThrow("доступную версию");
    expect(count).toBe(0);
  });

  it("pins the three references and deduplicates analysis functions from the published YAML", async () => {
    const scenario = material("scenario");
    const rubric = material("rubric");
    const hardware = material("hardware_requirements");
    const cards = [scenario, rubric, hardware];
    const data = new FormData();
    cards.forEach((card) => data.set(card.kind, card.published!.id));
    const api = createStaffClient(async (url) => {
      expect(String(url)).toBe("/api/v1/staff/versions/" + scenario.published!.id);
      return Response.json({ ...scenario, reference: scenario.published,
        source_yaml: examples.scenario["BlackPill · UART и GPIO"] });
    });
    const text = await assembleCheck(api, cards, data, "LABORATORY");
    expect(parse(text)).toEqual({
      schema_version: "1.0", kind: "check", scenario_version_id: scenario.published!.id,
      requirements_version_id: hardware.published!.id, rubric_version_id: rubric.published!.id,
      analysis: [{ function: "gpio_window", version: "1.0.0" }, { function: "uart_line", version: "1.0.0" }],
    });
  });

  it("keeps private checks, other authors and non-teachers out of Moodle", () => {
    const check = material("check");
    expect(mayListInMoodle(check, teacher)).toBe(true);
    expect(mayListInMoodle(material("check", "PRIVATE"), teacher)).toBe(false);
    expect(mayListInMoodle({ ...check, editable: false }, teacher)).toBe(false);
    expect(mayListInMoodle(check, { ...teacher, roles: ["admin"] })).toBe(false);
    expect(mayListInMoodle(material("scenario"), teacher)).toBe(false);
  });

  it("sends a separate, authenticated Moodle command for one immutable version", async () => {
    const path = { id: crypto.randomUUID() };
    const api = createStaffClient(async (url, init) => {
      if (String(url).endsWith("/session")) return Response.json({ csrf_token: "token" });
      expect(String(url)).toBe("/api/v1/staff/versions/" + path.id + "/moodle");
      expect(init?.method).toBe("POST");
      expect(init?.body).toBeUndefined();
      expect(new Headers(init?.headers).get("X-CSRF-Token")).toBe("token");
      expect(new Headers(init?.headers).get("Idempotency-Key")).toBeTruthy();
      return Response.json({ reference: path });
    });
    await api("getSession", {});
    const result = await createDraftCommands(api)("publishMoodleCheck", { path });
    expect(result.reference.id).toBe(path.id);
  });
});
