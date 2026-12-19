import { parse, stringify } from "yaml";
import type { Schema, StaffClient } from "./client";
import { readVersion } from "./draftCommands";
import blue from "../../../../examples/scenarios/uart_gpio_control.yaml?raw";
import black from "../../../../examples/scenarios/uart_gpio_control_f411.yaml?raw";
import baseline from "../../../../examples/scenarios/gpio_baseline.yaml?raw";
import events from "../../../../examples/scenarios/gpio_events.yaml?raw";
import loops from "../../../../examples/scenarios/loop_control.yaml?raw";
import numericRubric from "../../../../examples/rubrics/uart_gpio_models.yaml?raw";
import rubric from "../../../../examples/rubrics/uart_gpio_points.yaml?raw";
import f103 from "../../../../examples/requirements/uart_gpio_control.yaml?raw";
import f411 from "../../../../examples/requirements/uart_gpio_control_f411.yaml?raw";
import blueProfile from "../../../../examples/profiles/bluepill_basic.yaml?raw";
import blackProfile from "../../../../examples/profiles/blackpill_basic.yaml?raw";

export type Kind = Schema["ContentKind"];
type Card = Schema["ContentCard"];
type Scope = Schema["Visibility"];
export const names: Record<Kind, string> = {
  scenario: "Сценарии", rubric: "Рубрики", hardware_requirements: "Требования",
  hardware_profile: "Профили стендов", check: "Проверки",
};
export const editRight: Record<Kind, Schema["Permission"]> = {
  scenario: "edit_scenarios", hardware_requirements: "edit_scenarios",
  hardware_profile: "manage_benches", rubric: "edit_rubrics", check: "publish_checks",
};
// Start from the published example definitions. Standalone templates do not inherit
// the lab-wide gate, which would require unrelated metrics from other criteria.
function rubricExamples() {
  const mixed = parse(numericRubric, { maxAliasCount: 0 });
  const titles: Record<string, string> = {
    binary: "GPIO · Начальное состояние", proportional: "GPIO · Взвешенные переходы",
    stepped: "UART · Ступени времени ответа", linear: "UART · Линейная шкала",
  };
  return Object.fromEntries(mixed.criteria.map((rule: { model: string; id: string }) => {
    const name = titles[rule.model];
    return [name, stringify({
      schema_version: "1.0", kind: "rubric", metadata: { id: rule.id + "_example", name }, criteria: [rule],
    })];
  }));
}

export const examples: Record<Kind, Record<string, string>> = {
  scenario: {
    "BluePill · UART и GPIO": blue,
    "BlackPill · UART и GPIO": black,
    "Начальные уровни GPIO": baseline,
    "События GPIO": events,
    "Циклы и условия": loops,
  },
  hardware_requirements: { "BluePill · USART1 и PA5": f103, "BlackPill · USART1 и PA1": f411 },
  hardware_profile: { "BluePill · базовый стенд": blueProfile, "BlackPill · базовый стенд": blackProfile },
  rubric: { "UART и GPIO · Баллы": rubric, "UART и GPIO · Четыре модели": numericRubric, ...rubricExamples() },
  check: {},
};

export const inputs = {
  scenario: "Сценарий", rubric: "Рубрика", hardware_requirements: "Требования к оборудованию",
};
export const dependencies = Object.keys(inputs) as (keyof typeof inputs)[];

export function canUse(card: Card, scope: Scope) {
  return !!card.published && (card.visibility === "GLOBAL" || scope === "PRIVATE" ||
    (scope === "LABORATORY" && card.visibility === "LABORATORY"));
}

export async function assembleCheck(api: StaffClient, cards: Card[], data: FormData, scope: Scope) {
  function selected(kind: keyof typeof inputs) {
    const id = data.get(kind);
    const card = cards.find((c) => c.kind === kind && c.published?.id === id && canUse(c, scope));
    if (!card?.published) throw Error("Выберите доступную версию материала.");
    return { id: card.published.id, item: card.item_id };
  }
  const scenario = selected("scenario");
  const rubric = selected("rubric");
  const requirements = selected("hardware_requirements");
  const published = await readVersion(api, scenario.item, scenario.id);
  const source = parse(published.source_yaml, { maxAliasCount: 0 });
  const metrics: { function: string }[] = source.metrics ?? [];
  const functions = [...new Set(metrics.map((metric) => metric.function))];
  if (functions.some((name) => !["gpio_window", "uart_line"].includes(name)))
    throw Error("Для этой функции анализа требуется явная версия в YAML.");
  // Keep only pinned references, never embed the private input documents.
  return stringify({
    schema_version: "1.0", kind: "check", scenario_version_id: scenario.id,
    rubric_version_id: rubric.id, requirements_version_id: requirements.id,
    analysis: functions.map((name) => ({ function: name, version: "1.0.0" })),
  });
}

export function mayListInMoodle(card: Card, lab: Schema["Laboratory"]) {
  return card.kind === "check" && card.editable && card.visibility !== "PRIVATE"
    && lab.roles.includes("teacher") && lab.permissions.includes("publish_checks");
}
