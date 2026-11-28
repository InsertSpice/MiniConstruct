import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import vm from "node:vm";
import { api } from "../../web/js/api.js";
import { currentFormatAudit } from "../../web/js/history-preview.js";

const app = readFileSync(new URL("../../web/js/app.js", import.meta.url), "utf8");
const mounted = app.slice(app.indexOf("async function validateCurrent()"), app.indexOf("async function repairCurrent()"));

function mount({ story = false } = {}) {
  const old = { prompt: "visible candidate", authoringPath: story ? "story" : "one_shot",
    executionRouting: { assets: { clip: { useFrames: false } } } };
  const state = { outputs: [old], outputIndex: 0, mode: "Ref2VA", assets: [{ id: "clip", kind: "video" }],
    subjects: [{ id: "hero", number: 7 }], dialogueLanguage: "ja", dialogueResolution: { status: "user_edited" },
    activeProjectType: "filesystem", currentProjectId: "project", activeGenerationId: "generation" };
  const controls = { "#duration": { value: "13" }, "#shots": { value: "2" }, "#dialogue": { value: "Kent: Run." } };
  const rendered = [], errors = [];
  const context = vm.createContext({ state, api, currentFormatAudit, $: key => controls[key],
    renderValidation: (...args) => rendered.push(args), workflowPreparation: { sync() {} }, toast: error => errors.push(error) });
  vm.runInContext(mounted, context);
  return { state, controls, old, rendered, errors, click: () => context.validateCurrent() };
}

test("mounted Format Audit sends live Subject and reference authority, candidate routing and saved Story identity", async t => {
  let request;
  const validation = { valid: false, findings: [{ code: "identity_reference_missing", severity: "ERROR" }] };
  t.mock.method(globalThis, "fetch", async (path, options) => {
    request = { path, method: options.method, body: JSON.parse(options.body) };
    return Response.json(validation);
  });
  const h = mount({ story: true });
  await h.click();
  assert.deepEqual(request, { path: "/api/validate", method: "POST", body: {
    filesystemProjectId: "project", generationId: "generation", authoringPath: "story",
    prompt: h.old.prompt, mode: "Ref2VA", durationSeconds: 13, shots: 2,
    assets: h.state.assets, subjects: h.state.subjects, dialogue: "Kent: Run.",
    dialogueLanguage: "ja", dialogueResolution: h.state.dialogueResolution,
    executionRouting: h.old.executionRouting,
  } });
  assert.deepEqual(h.state.outputs[0].currentAudit, validation);
  assert.deepEqual(h.rendered, [[validation, "Current Format Audit"]]);
  assert.deepEqual(h.errors, []);
});

for (const change of ["candidate", "selection", "repair", "duration"]) {
  test("mounted Format Audit does not adopt a late result after " + change, async t => {
    let resolve;
    const response = new Promise(done => { resolve = done; });
    t.mock.method(globalThis, "fetch", () => response);
    const h = mount();
    const pending = h.click();
    if (change === "candidate") h.state.outputs[0] = { prompt: "replacement" };
    if (change === "selection") h.state.outputIndex = 1;
    if (change === "repair") h.state.repairRunning = true;
    if (change === "duration") h.controls["#duration"].value = "14";
    const current = h.state.outputs[0];
    resolve(Response.json({ valid: true, findings: [] }));
    await pending;
    assert.equal(h.state.outputs[0], current);
    assert.deepEqual(h.rendered, []);
    assert.deepEqual(h.errors, []);
  });
}
