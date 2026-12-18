import Ajv2020 from "ajv/dist/2020";
import addFormats from "ajv-formats";
import { expect, it } from "vitest";

import sample from "../../../../examples/contracts/staff.json";
import spec from "../../../../packages/contracts/schemas/v1/openapi.json";
import { createStaffClient } from "./client";
import { createStaffMock, schema as schema_version } from "./mock";

const ajv = addFormats(new Ajv2020({ strict: false }));
ajv.addSchema(spec, "urn:crat:openapi");
const save = spec.paths["/api/v1/staff/content/{id}/draft"].put;
const request = save.requestBody.content["application/json"].schema;
const success = save.responses[200].content["application/json"].schema;
const conflict = spec.components.responses.Error409.content["application/json"].schema;

function check(schema: { $ref: string }, value: unknown) {
  const validate = ajv.getSchema("urn:crat:openapi" + schema.$ref);
  if (!validate) throw new Error(schema.$ref);
  expect(validate(value), ajv.errorsText(validate.errors)).toBe(true);
}

it("validates the serialized saveDraft request, replay, response and conflict against OpenAPI", async () => {
  const mock = createStaffMock();
  const path = { id: sample.draft.item_id };
  const statuses: number[] = [];
  const api = createStaffClient(async (url, init) => {
    const reply = await mock.send(url, init);
    if (init?.method === "PUT") {
      expect(url).toBe("/api/v1/staff/content/" + path.id + "/draft");
      const headers = new Headers(init.headers);
      for (const parameter of save.parameters) {
        if (parameter.in === "header" && parameter.required)
          expect(headers.get(parameter.name)).toBeTruthy();
      }
      check(request, JSON.parse(String(init.body)));
      expect(save.responses[409].$ref).toBe("#/components/responses/Error409");
      check(reply.ok ? success : conflict, await reply.clone().json());
      statuses.push(reply.status);
    }
    return reply;
  });
  await api("getSession", {});
  const body = {
    schema_version,
    expected_revision: sample.draft.revision,
    source_yaml: sample.draft.source_yaml,
  };
  const key = crypto.randomUUID();
  const saved = await api("saveDraft", { path, body, key });
  expect(saved.revision).toBe(body.expected_revision + 1);
  expect(await api("saveDraft", { path, body, key })).toEqual(saved);
  await expect(api("saveDraft", { path, body, key: crypto.randomUUID() })).rejects.toMatchObject({
    status: 409,
    problem: { code: "revision_conflict" },
  });
  expect(statuses).toEqual([200, 200, 409]);
});
