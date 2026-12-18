import Ajv2020 from "ajv/dist/2020";
import addFormats from "ajv-formats";
import { expect, it } from "vitest";

import fixture from "../../../examples/contracts/uart-run.json";
import journal from "../../../examples/contracts/journal-index.json";
import bundle from "../../../examples/contracts/bundle-manifest.json";
import journalSchema from "../../../packages/contracts/schemas/v1/JournalIndex.schema.json";
import moodle from "../../../examples/contracts/moodle.json";
import attemptViewSchema from "../../../packages/contracts/schemas/v1/LmsAttempt.schema.json";
import submissionSchema from "../../../packages/contracts/schemas/v1/MoodleSubmission.schema.json";
import ackSchema from "../../../packages/contracts/schemas/v1/GradeAcknowledgement.schema.json";
import reportSchema from "../../../packages/contracts/schemas/v1/StudentReport.schema.json";
import runner from "../../../examples/contracts/runner.json";
import assignmentSchema from "../../../packages/contracts/schemas/v1/Assignment.schema.json";
import heartbeatSchema from "../../../packages/contracts/schemas/v1/Heartbeat.schema.json";
import failureSchema from "../../../packages/contracts/schemas/v1/RunFailure.schema.json";
import planSchema from "../../../packages/contracts/schemas/v1/UploadPlan.schema.json";
import snapshotSchema from "../../../packages/contracts/schemas/v1/RunSnapshot.schema.json";
import rest from "../../../examples/contracts/rest.json";
import versionsSchema from "../../../packages/contracts/schemas/v1/ApiVersions.schema.json";
import errorSchema from "../../../packages/contracts/schemas/v1/ErrorResponse.schema.json";
import querySchema from "../../../packages/contracts/schemas/v1/PageQuery.schema.json";
import pageSchema from "../../../packages/contracts/schemas/v1/VersionPage.schema.json";
import attemptSchema from "../../../packages/contracts/schemas/v1/Attempt.schema.json";
import checkSchema from "../../../packages/contracts/schemas/v1/CheckVersion.schema.json";
import measurementSchema from "../../../packages/contracts/schemas/v1/Measurement.schema.json";
import manifestSchema from "../../../packages/contracts/schemas/v1/ResultManifest.schema.json";
import runSchema from "../../../packages/contracts/schemas/v1/Run.schema.json";
import scenarioSchema from "../../../packages/contracts/schemas/v1/Scenario.schema.json";
import type { components, operations } from "./generated/api";

type Schemas = components["schemas"];
type Upload = operations["putManifest"]["requestBody"]["content"]["application/json"];

const ajv = addFormats(new Ajv2020());
// OpenAPI's discriminator is a hint. JSON Schema enforces the tags via oneOf and const.
ajv.addKeyword("discriminator");

it("checks a typed scenario with nested steps and rejects ambiguous operations", () => {
  const scenario = {
    schema_version: "1.0",
    kind: "scenario",
    metadata: { id: "sample", name: "PA5" },
    target: { platform: "stm32f103c8t6" },
    limits: { timeout: "5s", max_operations: 20 },
    tests: [{
      id: "baseline",
      name: "PA5",
      steps: [{ repeat: { count: 2, steps: [{ "gpio.read": { pin: "PA5", save_as: "level" } }] } }],
    }],
  } satisfies Schemas["Scenario"];
  const validate = ajv.compile<Schemas["Scenario"]>(scenarioSchema);
  expect(validate(scenario)).toBe(true);
  const ambiguous = { reset: {}, delay: { duration: "1s" } };
  expect(validate({ ...scenario, setup: [ambiguous] })).toBe(false);
  expect(validate({ ...scenario, limits: { timeout: 5, max_operations: 20 } })).toBe(false);
});

function parse<T>(schema: object, value: unknown): T {
  const validate = ajv.compile<T>(schema);
  if (!validate(value)) throw new Error(ajv.errorsText(validate.errors));
  return value;
}

it("shares REST errors and staff command headers with the API", () => {
  type Command = operations["setManualGrade"];
  type Conflict = Command["responses"][409]["content"]["application/json"];
  const error = parse<Conflict>(errorSchema, rest.error);
  const headers = {
    "Idempotency-Key": "53524271-acf7-48b0-a279-f33461399962",
    "X-CSRF-Token": "example",
  } satisfies Command["parameters"]["header"];
  expect(headers["Idempotency-Key"]).not.toBe(error.request_id);
  expect(error.issues?.[0]?.path).toEqual(["limit"]);
  expect(ajv.validate(errorSchema, { ...rest.error, input: "sensitive" })).toBe(false);
});

it("uses the same assignment, lease and upload plan as the runner", () => {
  type Assigned = operations["claimRun"]["responses"][200]["content"]["application/json"];
  const job = parse<Assigned>(assignmentSchema, runner.assignment);
  const heartbeat = parse<Schemas["Heartbeat"]>(heartbeatSchema, runner.heartbeat);
  const failure = parse<Schemas["RunFailure"]>(failureSchema, runner.failure);
  const plan = parse<Schemas["UploadPlan"]>(planSchema, runner.plan);
  const state = parse<Schemas["RunSnapshot"]>(snapshotSchema, runner.snapshot);
  const headers = {
    "X-Runner-Protocol": "1.0",
    "X-Lease-ID": job.lease.lease_id,
    "X-Content-SHA256": plan.manifest_sha256,
  } satisfies operations["putManifest"]["parameters"]["header"];
  expect(job.profile).toEqual(heartbeat.profile);
  expect(failure.lease_id).toBe(headers["X-Lease-ID"]);
  expect(state.run.id).toBe(job.run.id);
  expect(state.receipt?.manifest_sha256).toBe(headers["X-Content-SHA256"]);
  expect(ajv.validate(planSchema, { ...runner.plan, block_size_bytes: 0 })).toBe(false);
});

it("links a failed journal step to the original UART measurement", () => {
  const index = parse<Schemas["JournalIndex"]>(journalSchema, journal);
  const manifest = parse<Upload>(manifestSchema, bundle);
  expect(index.run_id).toBe(manifest.run_id);
  expect(index.status).toBe("technical_error");
  const step = index.steps.find(s => s.reading?.status === "incomplete");
  if (!step?.reading) throw new Error("Missing incomplete RX");
  const item = manifest.measurements[step.reading.index];
  if (!item) throw new Error("Unknown measurement index");
  expect(item.kind).toBe("uart_stream");
  expect(item.measurement).toBe(step.measurement);
  expect(item.quality.lost_events).toBe(3);
  expect(ajv.validate(journalSchema, { ...journal, kind: "unknown" })).toBe(false);
});

it("addresses Moodle grades by submission and revision", () => {
  type UploadForm = operations["submitAttempt"]["requestBody"]["content"]["multipart/form-data"];
  type Ack = operations["acknowledgeGrade"]["requestBody"]["content"]["application/json"];
  const first = parse<UploadForm["metadata"]>(submissionSchema, moodle.submissions[0]?.metadata);
  const corrected = parse<Schemas["LmsAttempt"]>(attemptViewSchema, moodle.corrected);
  const ack = parse<Ack>(ackSchema, moodle.ack);
  const report = parse<Schemas["StudentReport"]>(reportSchema, moodle.report);
  expect(ack.address.external_attempt_id).toBe(first.external_attempt_id);
  expect(ack.grade.revision).toBe(report.revision);
  expect(corrected.grade?.value).toBe("90.00");
  expect(corrected.address.attempt_number).toBe(0);
  expect(ajv.validate(reportSchema, { ...report, logs: ["private"] })).toBe(false);
});

it("validates discovery and cursor pages", () => {
  const versions = parse<Schemas["ApiVersions"]>(versionsSchema, rest.versions);
  expect(versions.runner_protocols).toContain("1.0");
  const query = parse<Schemas["PageQuery"]>(querySchema, rest.query);
  const page = parse<Schemas["VersionPage"]>(pageSchema, rest.page);
  expect(page.items.length).toBe(query.limit);
  expect(page.next_cursor).toBeNull();
  expect(ajv.validate(querySchema, { limit: 101 })).toBe(false);
});

it("reads the shared UART example through generated contract types", () => {
  const check = parse<Schemas["CheckVersion"]>(checkSchema, fixture.check_version);
  const attempt = parse<Schemas["Attempt"]>(attemptSchema, fixture.attempt);
  const run = parse<Schemas["Run"]>(runSchema, fixture.run);
  const upload = parse<Upload>(manifestSchema, fixture.manifest);
  expect(attempt.submission.check_version_id).toBe(check.id);
  expect(attempt.submission.student_id).toBe("0019");
  if (run.origin.type !== "STUDENT") throw new Error("Expected a student run");
  expect(run.origin.attempt_id).toBe(attempt.id);
  expect(upload.run_id).toBe(run.id);

  const trace = parse<Schemas["Measurement"]>(measurementSchema, upload.measurements[0]);
  if (trace.kind !== "digital_edges") throw new Error("Expected a GPIO trace");
  expect(trace.channels).toEqual(["PA5"]);
  expect(trace.initial_levels).toEqual([false]);
});

it("rejects a foreign schema version and invalid measurement tag", () => {
  expect(ajv.validate(attemptSchema, { ...fixture.attempt, schema_version: "2.0" })).toBe(false);
  const trace = fixture.manifest.measurements[0];
  expect(ajv.validate(measurementSchema, { ...trace, kind: "unknown" })).toBe(false);
});
