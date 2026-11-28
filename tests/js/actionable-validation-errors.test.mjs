import assert from "node:assert/strict";
import test from "node:test";
import { api } from "../../web/js/api.js";

const sentinel = "DO_NOT_DISPLAY_SECRET_INPUT_9df3";
const exactGeneration422 = {
  detail: {
    code: "generation_request_invalid",
    message: "Generation request validation failed.",
    fields: [
      { path: "workspace.durationSeconds", message: "Input should be less than or equal to 15", type: "less_than_equal", input: sentinel },
      { path: "workspace.assets.0.kind", message: "Input should be 'image'", type: "literal_error", input: `data:image/png;base64,${sentinel}` },
    ],
    input: sentinel,
  },
};

async function withResponse(body, status, run) {
  const originalFetch = globalThis.fetch;
  globalThis.fetch = async () => ({ ok: false, status, json: async () => body });
  try { await run(); } finally { globalThis.fetch = originalFetch; }
}

test("AUD-023 streamGenerate displays bounded actionable fields without request inputs", async () => {
  await withResponse(exactGeneration422, 422, async () => {
    await assert.rejects(api.streamGenerate({ workspace: { creativeRequest: sentinel } }, {}), error => {
      assert.equal(error.status, 422);
      assert.match(error.message, /Generation request validation failed\./);
      assert.match(error.message, /workspace\.durationSeconds: Input should be less than or equal to 15/);
      assert.match(error.message, /workspace\.assets\.0\.kind: Input should be 'image'/);
      assert.doesNotMatch(error.message, new RegExp(sentinel));
      assert.doesNotMatch(error.message, /data:image/);
      return true;
    });
  });
});

test("AUD-023 empty and malformed field lists safely use the generic message", async () => {
  for (const body of [
    { detail: { code: "generation_request_invalid", message: "Generation request validation failed.", fields: [] } },
    { detail: { code: "generation_request_invalid", message: "Generation request validation failed.", fields: [null, { path: {}, message: 4 }] } },
    { detail: { code: "generation_request_invalid", message: "Generation request validation failed.", fields: "bad" } },
    { detail: { message: "", fields: [] } },
    {},
  ]) {
    await withResponse(body, 422, async () => {
      await assert.rejects(api.streamGenerate({}, {}), error => {
        assert.equal(error.status, 422);
        assert.equal(error.message, body.detail?.message || "Request failed (422)");
        return true;
      });
    });
  }
});

test("AUD-023 preserves ordinary FastAPI arrays, string details and categorized Story diagnostics", async () => {
  await withResponse({ detail: [{ loc: ["body", "workspace", "durationSeconds"], msg: "Required" }] }, 422, async () => {
    await assert.rejects(api.validate({}), /workspace\.durationSeconds: Required/);
  });
  await withResponse({ detail: "Conflict" }, 409, async () => {
    await assert.rejects(api.validate({}), error => error.status === 409 && error.message === "Conflict");
  });
  await withResponse({ detail: { category: "story_generation_failed", message: "Story failed safely.", rawResponse: "raw story" } }, 502, async () => {
    await assert.rejects(api.streamGenerate({}, {}), error => error.status === 502
      && error.message === "Story failed safely." && error.rawResponse === "raw story");
  });
  await withResponse({ detail: { category: "story_generation_failed", message: "Story failed safely.", rawResponseWithheld: true } }, 502, async () => {
    await assert.rejects(api.streamGenerate({}, {}), error => error.rawResponseWithheld === true);
  });
});