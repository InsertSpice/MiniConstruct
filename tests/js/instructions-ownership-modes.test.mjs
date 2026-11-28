import assert from "node:assert/strict";
import test from "node:test";
import vm from "node:vm";
import { readFileSync } from "node:fs";
import { createNavigationAuthority } from "../../web/js/navigation-authority.js";
import { createHash } from "node:crypto";
import { beginProviderActivity, createProviderActivity } from "../../web/js/provider-activity.js";
import { dialogueResolutionIsCurrent, dialogueResolutionNeedsProvider, editedDialogueResolution } from "../../web/js/dialogue-language-state.js";
import { mountHtml, domOrder } from "./support/html.mjs";

const source = readFileSync(new URL("../../web/js/app.js", import.meta.url), "utf8").replace(/\r\n/g, "\n");
const deferred = () => { let resolve, reject; const promise = new Promise((yes, no) => { resolve = yes; reject = no; }); return { promise, resolve, reject }; };
const flush = () => new Promise(resolve => setImmediate(resolve));

function instructionsHarness({ sync = async () => {}, needsProvider = dialogueResolutionNeedsProvider, language = "as_written" } = {}) {
  const controls = {
    "#instructions-dialog": { open: false, showModal() { this.open = true; }, close() { this.open = false; } },
    "#instructions-path": { value: "one_shot" }, "#instructions-output": { textContent: "old" },
    "#dialogue": { value: "" }, "#dialogue-resolution-status": { textContent: "" },
    "#dialogue-language": { selectedOptions: [] }, "#resolved-dialogue-wrap": { classList: { toggle() {} } },
    "#dialogue-source-label": { firstChild: {} }, "#resolved-dialogue-label": { firstChild: {} }, "#resolved-dialogue": {},
  };
  const state = { outputs: [{ authoringPath: "one_shot" }], outputIndex: 0, activeProjectType: "filesystem",
    currentProjectId: "P1", activeGenerationId: "G1", dialogueLanguage: language, dialogueResolution: null,
    visualHandoff: {}, assets: [], mode: "T2VA" };
  const calls = { assembles: [], requests: [], warnings: [], errors: [], resolutions: [] };
  const context = {
    state, navigationAuthority: createNavigationAuthority(), structuredClone,
    $: selector => controls[selector],
    syncReferenceAuthority: sync,
    dialogueResolutionNeedsProvider: needsProvider,
    buildGenerateRequest: path => { calls.requests.push({ path, projectId: state.currentProjectId, generationId: state.activeGenerationId }); return { authoringPath: path }; },
    api: {
      assemble: request => { const wait = deferred(); calls.assembles.push(wait); calls.assembleRequests = (calls.assembleRequests || []).concat(request); return wait.promise; },
      resolveDialogue: (...args) => { calls.resolutions.push(args); const wait = deferred(); calls.resolveDialogueWaits = (calls.resolveDialogueWaits || []).concat(wait); return wait.promise; },
    },
    renderWarnings: warnings => calls.warnings.push(warnings), toast: message => calls.errors.push(message),

    beginProviderActivity, providerActivity: createProviderActivity({ setTimer: () => 1, clearTimer() {} }),
    captureWorkspace: () => ({ dialogue: controls["#dialogue"].value, dialogueLanguage: state.dialogueLanguage }), settings: () => ({}),
    dialogueResolutionIsCurrent, setDirty() {}, AbortController,
  };
  vm.createContext(context);
  vm.runInContext("let instructionsSession = 0, instructionsRequest = 0;", context);
  const extract = (start, end) => source.slice(source.indexOf(start), source.indexOf(end));
  vm.runInContext(extract("let providerContextEpoch", "let workflowPreparation"), context);
  vm.runInContext(extract("function dialogueLanguageLabel()", "async function ensureDialogueResolution("), context);
  vm.runInContext(extract("async function showInstructions()", "function persistenceWorkspace()"), context);
  return { context, controls, state, calls };
}

async function waitForLength(getLength, expected) {
  const deadline = Date.now() + 2000;
  while (getLength() < expected && Date.now() < deadline) await flush();
  assert.equal(getLength(), expected, "expected deferred operation to start before the 2s deadline");
}

test("AUD-016 One-shot then Story: the selected path wins with either response order", async () => {
  for (const order of [["story", "one_shot"], ["one_shot", "story"]]) {
    const h = instructionsHarness();
    const old = h.context.showInstructions();
    await waitForLength(() => h.calls.assembles.length, 1);
    h.controls["#instructions-path"].value = "story";
    const current = h.context.loadInstructions("story");
    await waitForLength(() => h.calls.assembles.length, 2);
    const responses = {
      one_shot: { instructions: "ONE SHOT", warnings: ["stale one-shot warning"] },
      story: { instructions: "STORY", warnings: ["current Story warning"] },
    };
    for (const path of order) h.calls.assembles[path === "one_shot" ? 0 : 1].resolve(responses[path]);
    await Promise.all([old, current]);
    assert.equal(h.controls["#instructions-output"].textContent, "STORY");
    assert.deepEqual(h.calls.warnings.map(value => Array.from(value)), [["current Story warning"]]);
    assert.deepEqual(h.calls.requests.map(value => value.path), ["one_shot", "story"]);
  }
});

test("AUD-016 Story then One-shot and current inspection still complete", async () => {
  const h = instructionsHarness(); h.state.outputs = [{ authoringPath: "story" }];
  const story = h.context.showInstructions(); await waitForLength(() => h.calls.assembles.length, 1);
  h.controls["#instructions-path"].value = "one_shot";
  const one = h.context.loadInstructions("one_shot"); await waitForLength(() => h.calls.assembles.length, 2);
  h.calls.assembles[0].resolve({ instructions: "old story", warnings: ["old"] });
  h.calls.assembles[1].resolve({ instructions: "current one-shot", warnings: [] });
  await Promise.all([story, one]);
  assert.equal(h.controls["#instructions-output"].textContent, "current one-shot");
  assert.deepEqual(h.calls.warnings.map(value => Array.from(value)), [[]]);
});

test("AUD-016 superseded rejection and success cannot publish errors or warnings", async () => {
  const h = instructionsHarness();
  const old = h.context.showInstructions(); await waitForLength(() => h.calls.assembles.length, 1);
  h.controls["#instructions-path"].value = "story";
  const current = h.context.loadInstructions("story"); await waitForLength(() => h.calls.assembles.length, 2);
  h.calls.assembles[0].reject(new Error("stale failure"));
  h.calls.assembles[1].resolve({ instructions: "story current", warnings: ["story only"] });
  await Promise.all([old, current]);
  assert.deepEqual(h.calls.errors, []); assert.equal(h.controls["#instructions-output"].textContent, "story current");
  assert.deepEqual(h.calls.warnings.map(value => Array.from(value)), [["story only"]]);
});

test("AUD-016 close and same-path reopen invalidates the earlier dialog session", async () => {
  const h = instructionsHarness();
  const old = h.context.showInstructions(); await waitForLength(() => h.calls.assembles.length, 1);
  h.controls["#instructions-dialog"].close();
  const reopened = h.context.showInstructions(); await waitForLength(() => h.calls.assembles.length, 2);
  h.calls.assembles[0].resolve({ instructions: "closed session", warnings: ["stale"] });
  h.calls.assembles[1].resolve({ instructions: "reopened session", warnings: ["current"] });
  await Promise.all([old, reopened]);
  assert.equal(h.controls["#instructions-output"].textContent, "reopened session");
  assert.deepEqual(h.calls.warnings.map(value => Array.from(value)), [["current"]]);
});

test("AUD-016 close while assembly is pending and context navigation reject late results", async () => {
  for (const change of ["close", "generation", "project"]) {
    const h = instructionsHarness();
    const pending = h.context.showInstructions(); await waitForLength(() => h.calls.assembles.length, 1);
    if (change === "close") h.controls["#instructions-dialog"].close();
    else if (change === "generation") { h.state.activeGenerationId = "G2"; h.context.navigationAuthority.begin("P1", "G2"); }
    else { h.state.currentProjectId = "P2"; h.state.activeGenerationId = "G2"; h.context.navigationAuthority.begin("P2", "G2"); }
    h.calls.assembles[0].resolve({ instructions: `stale ${change}`, warnings: [`stale ${change}`] });
    await pending;
    assert.equal(h.controls["#instructions-output"].textContent, "old");
    assert.deepEqual(h.calls.warnings, []);
  }
});

test("AUD-016 supersession during reference sync stops before dialogue prep and assembly", async () => {
  const syncOne = deferred(); let count = 0;
  const h = instructionsHarness({ sync: () => ++count === 1 ? syncOne.promise : Promise.resolve() });
  const old = h.context.showInstructions(); await flush();
  h.controls["#instructions-path"].value = "story";
  const current = h.context.loadInstructions("story"); await waitForLength(() => h.calls.assembles.length, 1);
  syncOne.resolve(); h.calls.assembles[0].resolve({ instructions: "story", warnings: [] }); await Promise.all([old, current]);
  assert.deepEqual(h.calls.requests.map(value => value.path), ["story"]);
  assert.equal(h.calls.assembles.length, 1);
});

test("AUD-016 Project and Generation navigation during preparation prevent assembly", async () => {
  for (const contextChange of ["generation", "project"]) {
    const sync = deferred();
    const h = instructionsHarness({ sync: () => sync.promise });
    const pending = h.context.showInstructions(); await flush();
    if (contextChange === "generation") { h.state.activeGenerationId = "G2"; h.context.navigationAuthority.begin("P1", "G2"); }
    else { h.state.currentProjectId = "P2"; h.state.activeGenerationId = "G2"; h.context.navigationAuthority.begin("P2", "G2"); }
    sync.resolve(); await pending;
    assert.deepEqual(h.calls.requests, []);
    assert.equal(h.calls.assembles.length, 0);
  }
});

test("AUD-016 supersession during async dialogue preparation stops stale follow-up", async () => {
  const firstCheck = deferred(); let checks = 0;
  const h = instructionsHarness({ language: "ja", needsProvider: () => ++checks === 1 ? firstCheck.promise : Promise.resolve(false) });
  h.controls["#dialogue"].value = "Mira: Run.";
  const old = h.context.showInstructions(); await flush();
  h.controls["#instructions-path"].value = "story";
  const current = h.context.loadInstructions("story"); await waitForLength(() => h.calls.assembles.length, 1);
  firstCheck.resolve(true); h.calls.assembles[0].resolve({ instructions: "story", warnings: [] }); await Promise.all([old, current]);
  assert.deepEqual(h.calls.requests.map(value => value.path), ["story"]);
  assert.equal(h.calls.resolutions.length, 0);
});

test("AUD-016 current request reports its genuine failure", async () => {
  const h = instructionsHarness(); const pending = h.context.showInstructions();
  await waitForLength(() => h.calls.assembles.length, 1);
  h.calls.assembles[0].reject(new Error("current assembly failed")); await pending;
  assert.deepEqual(h.calls.errors, ["current assembly failed"]);
});

const sourceDialogue = "Mira: Run.";
function translated(sourceText = sourceDialogue, targetLanguage = "ja") {
  const sourceFingerprint = createHash("sha256").update(["dialogue-resolution-v1", targetLanguage, sourceText].join("\0")).digest("hex");
  return { sourceText, targetLanguage, sourceFingerprint, contractVersion: 1, status: "current", resolvedText: "ミラ：走って。" };
}

test("AUD-016 Story waits for the active One-shot translation and alone assembles", async () => {
  const h = instructionsHarness({ language: "ja" });
  h.controls["#dialogue"].value = sourceDialogue;
  const one = h.context.showInstructions();
  await waitForLength(() => h.calls.resolutions.length, 1);
  const token = h.context.providerActivity.active();
  assert.equal(token.id, "dialogue-translation");
  assert.equal(h.calls.resolutions[0][0].authoringPath, "one_shot");
  h.controls["#instructions-path"].value = "story";
  let storySettled = false;
  const story = h.context.loadInstructions("story").finally(() => { storySettled = true; });
  await flush();
  const wasWaiting = !storySettled;
  assert.equal(h.context.providerActivity.active(), token);
  assert.equal(h.controls["#dialogue-resolution-status"].textContent, "Translating…");
  assert.equal(h.calls.assembles.length, 0);
  const resolution = translated();
  h.calls.resolveDialogueWaits[0].resolve({ resolution });
  await one;
  assert.equal(wasWaiting, true, "Story must wait for translation rather than hit the provider conflict");
  assert.equal(h.state.dialogueResolution, resolution);
  await waitForLength(() => h.calls.assembles.length, 1);
  assert.equal(h.calls.assembleRequests[0].authoringPath, "story");
  h.calls.assembles[0].resolve({ instructions: "Story only", warnings: ["Story warning"] });
  await story;
  assert.equal(h.calls.resolutions.length, 1);
  assert.equal(h.calls.assembles.length, 1);
  assert.equal(h.controls["#instructions-output"].textContent, "Story only");
  assert.deepEqual(h.calls.warnings.map(value => Array.from(value)), [["Story warning"]]);
  assert.deepEqual(h.calls.errors, []);
  assert.equal(h.controls["#dialogue-resolution-status"].textContent, "Current");
  assert.equal(h.context.providerActivity.active(), null);
});

function translationHarness() {
  const h = instructionsHarness({ language: "ja" });
  h.controls["#dialogue"].value = sourceDialogue;
  return h;
}

function selectStory(h) {
  h.controls["#instructions-path"].value = "story";
  return h.context.loadInstructions("story");
}

async function finishAssembly(h, path) {
  await waitForLength(() => h.calls.assembles.length, 1);
  assert.equal(h.calls.assembleRequests[0].authoringPath, path);
  h.calls.assembles[0].resolve({ instructions: path, warnings: [] });
}

test("AUD-016 closing and reopening the same path reuses the still-active translation", async () => {
  const h = translationHarness();
  const first = h.context.showInstructions();
  await waitForLength(() => h.calls.resolutions.length, 1);
  h.controls["#instructions-dialog"].close();
  const reopened = h.context.showInstructions();
  await flush();
  assert.equal(h.calls.assembles.length, 0);
  h.calls.resolveDialogueWaits[0].resolve({ resolution: translated() });
  await finishAssembly(h, "one_shot");
  await Promise.all([first, reopened]);
  assert.equal(h.calls.resolutions.length, 1);
  assert.equal(h.controls["#instructions-output"].textContent, "one_shot");
  assert.equal(h.context.providerActivity.active(), null);
});

test("AUD-016 changed source or target waits, then refreshes only the replacement inputs", async () => {
  for (const change of ["source", "language"]) {
    const h = translationHarness();
    const first = h.context.showInstructions();
    await waitForLength(() => h.calls.resolutions.length, 1);
    if (change === "source") h.controls["#dialogue"].value = "Mira: Stay.";
    else h.state.dialogueLanguage = "fr";
    const story = selectStory(h);
    await flush();
    assert.equal(h.calls.resolutions.length, 1);
    assert.equal(h.calls.assembles.length, 0);
    h.calls.resolveDialogueWaits[0].resolve({ resolution: translated() });
    await waitForLength(() => h.calls.resolutions.length, 2);
    assert.equal(h.state.dialogueResolution, null);
    const request = h.calls.resolutions[1][0];
    assert.equal(request.authoringPath, "story");
    assert.equal(request.workspace.dialogue, h.controls["#dialogue"].value);
    assert.equal(request.workspace.dialogueLanguage, h.state.dialogueLanguage);
    const resolution = translated(request.workspace.dialogue, request.workspace.dialogueLanguage);
    h.calls.resolveDialogueWaits[1].resolve({ resolution });
    await finishAssembly(h, "story");
    await Promise.all([first, story]);
    assert.equal(h.state.dialogueResolution, resolution);
    assert.equal(h.calls.resolutions.length, 2);
    assert.equal(h.context.providerActivity.active(), null);
  }
});

test("AUD-016 source edits during the current inspector's own translation are refreshed", async () => {
  const h = translationHarness();
  const inspection = h.context.showInstructions();
  await waitForLength(() => h.calls.resolutions.length, 1);
  h.controls["#dialogue"].value = "Mira: Stay.";
  h.calls.resolveDialogueWaits[0].resolve({ resolution: translated() });
  await waitForLength(() => h.calls.resolutions.length, 2);
  assert.equal(h.state.dialogueResolution, null);
  assert.equal(h.calls.resolutions[1][0].workspace.dialogue, "Mira: Stay.");
  const resolution = translated("Mira: Stay.");
  h.calls.resolveDialogueWaits[1].resolve({ resolution });
  await finishAssembly(h, "one_shot");
  await inspection;
  assert.equal(h.state.dialogueResolution, resolution);
  assert.equal(h.calls.resolutions.length, 2);
});

test("AUD-016 a late provider result cannot overwrite newer user-edited Spoken Output", async () => {
  const h = translationHarness();
  const first = h.context.showInstructions();
  await waitForLength(() => h.calls.resolutions.length, 1);
  const story = selectStory(h);
  await flush();
  const edit = editedDialogueResolution({ dialogueLanguage: "ja", dialogue: sourceDialogue, resolvedText: "ミラ：急いで。" });
  h.state.dialogueResolution = edit;
  h.context.renderDialogueLanguageUi();
  h.calls.resolveDialogueWaits[0].resolve({ resolution: translated() });
  await finishAssembly(h, "story");
  await Promise.all([first, story]);
  assert.equal(h.state.dialogueResolution, edit);
  assert.equal(h.controls["#resolved-dialogue"].value, edit.resolvedText);
  assert.equal(h.controls["#dialogue-resolution-status"].textContent, "User edited");
  assert.equal(h.calls.resolutions.length, 1);
  assert.equal(h.context.providerActivity.active(), null);
});

test("AUD-016 changed native handoff authority requires revalidation, not reuse of the late response", async () => {
  const h = translationHarness();
  const first = h.context.showInstructions();
  await waitForLength(() => h.calls.resolutions.length, 1);
  assert.equal(h.calls.resolutions[0][0].filesystemProjectId, undefined);
  h.state.visualHandoff = { strategy: "native_i2va_continuation" };
  const story = selectStory(h);
  await flush();
  assert.equal(h.calls.resolutions.length, 1);
  h.calls.resolveDialogueWaits[0].resolve({ resolution: translated() });
  await waitForLength(() => h.calls.resolutions.length, 2);
  assert.equal(h.state.dialogueResolution, null);
  const request = h.calls.resolutions[1][0];
  assert.equal(request.authoringPath, "story");
  assert.equal(request.filesystemProjectId, "P1");
  assert.equal(request.generationId, "G1");
  h.calls.resolveDialogueWaits[1].resolve({ resolution: translated() });
  await finishAssembly(h, "story");
  await Promise.all([first, story]);
  assert.equal(h.calls.resolutions.length, 2);
  assert.equal(h.context.providerActivity.active(), null);
});

test("AUD-016 navigating to another Generation blocks late translation adoption", async () => {
  const h = translationHarness();
  const first = h.context.showInstructions();
  await waitForLength(() => h.calls.resolutions.length, 1);
  const story = selectStory(h);
  await flush();
  h.context.navigationAuthority.begin("P1", "G1");
  h.context.invalidateProviderContext();
  h.state.activeGenerationId = "G2";
  h.context.renderDialogueLanguageUi();
  h.calls.resolveDialogueWaits[0].resolve({ resolution: translated() });
  await Promise.all([first, story]);
  assert.equal(h.state.dialogueResolution, null);
  assert.deepEqual(h.calls.errors, []);
  assert.equal(h.calls.assembles.length, 0);
  assert.equal(h.calls.resolutions.length, 1);
  assert.equal(h.controls["#dialogue-resolution-status"].textContent, "Stale / needs translation");
  assert.equal(h.context.providerActivity.active(), null);
});

test("AUD-016 cancellation releases the token but does not settle the translation or trigger a retry", async () => {
  const h = translationHarness();
  const first = h.context.showInstructions();
  await waitForLength(() => h.calls.resolutions.length, 1);
  h.context.providerActivity.cancelActive();
  assert.equal(h.calls.resolutions[0][1].aborted, true);
  assert.equal(h.context.providerActivity.active(), null);
  assert.equal(h.controls["#dialogue-resolution-status"].textContent, "Translation cancelled.");
  let finished = false;
  const story = selectStory(h).finally(() => { finished = true; });
  await flush();
  assert.equal(finished, false);
  assert.equal(h.calls.resolutions.length, 1);
  h.calls.resolveDialogueWaits[0].resolve({ resolution: translated() });
  await Promise.all([first, story]);
  assert.equal(h.state.dialogueResolution, null);
  assert.equal(h.calls.assembles.length, 0);
  assert.equal(h.calls.resolutions.length, 1);
  assert.deepEqual(h.calls.errors, []);
  assert.equal(h.controls["#dialogue-resolution-status"].textContent, "Translation cancelled.");
});

test("AUD-016 an old cancelled translation cannot clear a newer operation or its status", async () => {
  const h = translationHarness();
  const old = h.context.refreshDialogueResolution();
  await waitForLength(() => h.calls.resolutions.length, 1);
  h.context.providerActivity.cancelActive();
  const recent = h.context.refreshDialogueResolution();
  await waitForLength(() => h.calls.resolutions.length, 2);
  const token = h.context.providerActivity.active();
  h.calls.resolveDialogueWaits[0].resolve({ resolution: translated() });
  await old;
  assert.equal(h.state.dialogueResolution, null);
  assert.equal(h.controls["#dialogue-resolution-status"].textContent, "Translating…");
  assert.equal(h.context.providerActivity.active(), token);
  let finished = false;
  const inspection = h.context.showInstructions().finally(() => { finished = true; });
  await flush();
  assert.equal(finished, false);
  assert.equal(h.controls["#dialogue-resolution-status"].textContent, "Translating…");
  h.calls.resolveDialogueWaits[1].resolve({ resolution: translated() });
  await finishAssembly(h, "one_shot");
  await Promise.all([recent, inspection]);
  assert.equal(h.calls.resolutions.length, 2);
  assert.equal(h.context.providerActivity.active(), null);
});

test("AUD-016 provider rejection is actionable once for the current request without retrying", async () => {
  const h = translationHarness();
  const first = h.context.showInstructions();
  await waitForLength(() => h.calls.resolutions.length, 1);
  const story = selectStory(h);
  await flush();
  h.calls.resolveDialogueWaits[0].reject(new Error("Model unavailable; choose an available model and refresh."));
  await Promise.all([first, story]);
  assert.deepEqual(h.calls.errors, ["Model unavailable; choose an available model and refresh."]);
  assert.equal(h.calls.resolutions.length, 1);
  assert.equal(h.calls.assembles.length, 0);
  assert.deepEqual(h.calls.warnings, []);
  assert.equal(h.controls["#dialogue-resolution-status"].textContent, "Translation failed.");
  assert.equal(h.context.providerActivity.active(), null);
});

test("AUD-016 Instructions neither wait for nor bypass an unrelated provider operation", async () => {
  const h = translationHarness();
  const token = h.context.providerAttempt("other", "Story Plan", () => {}, () => {});
  await h.context.showInstructions();
  assert.equal(h.calls.resolutions.length, 0);
  assert.equal(h.calls.assembles.length, 0);
  assert.match(h.controls["#dialogue-resolution-status"].textContent, /while Story Plan is still running/);
  assert.equal(h.context.providerActivity.active(), token);
  h.context.providerActivity.finish(token);
});

function modeHarness() {
  const html = readFileSync(new URL("../../web/index.html", import.meta.url), "utf8");
  const doc = { activeElement: null, createElement(tag) { return { tagName: tag, children: [], events: {}, attributes: {}, dataset: {}, className: "",
    append(...nodes) { this.children.push(...nodes); }, setAttribute(key, value) { this.attributes[key] = value; },
    addEventListener(name, handler) { (this.events[name] ||= []).push(handler); }, focus() { doc.activeElement = this; },
    classList: { toggle(name, enabled) { const names = new Set(this.owner.className.split(/\s+/).filter(Boolean)); enabled ? names.add(name) : names.delete(name); this.owner.className = [...names].join(" "); } } }; } };
  const root = mountHtml(html, doc); const buttons = domOrder(root).filter(node => node.attributes.role === "radio");
  for (const button of buttons) { button.dataset.mode = button.attributes["data-mode"]; button.classList = { toggle(name, enabled) { const names = new Set(button.className.split(/\s+/).filter(Boolean)); enabled ? names.add(name) : names.delete(name); button.className = [...names].join(" "); } }; }
  const controls = { "#mode-description": { textContent: "" }, "#references-panel": { classList: { toggle() {} } },
    "#reference-labels-wrap": { classList: { toggle() {} } }, "#reference-order-helper": { classList: { toggle() {} } } };
  const state = { assets: [], mode: null }; let dirty = 0;
  const context = { state, modeDescriptions: { T2VA: "Text", I2VA: "Image", FL2VA: "First/last", L2VA: "Last", Ref2VA: "Reference" },
    $: selector => selector === '[data-mode]' ? buttons : controls[selector], $$: selector => selector === '[data-mode]' ? buttons : [],
    renderAssetActions() {}, renderAssets() {}, setDirty() { dirty++; }, document: doc };
  vm.createContext(context);
  vm.runInContext(source.slice(source.indexOf("function setMode("), source.indexOf("function renderAssetActions()")), context);
  vm.runInContext(source.slice(source.indexOf("function bindModeControls()"), source.indexOf("function renderAssetActions()")), context);
  context.setMode("T2VA", false); context.bindModeControls();
  const fire = (button, key) => { let prevented = false; for (const callback of button.events.keydown || []) callback({ key, currentTarget: button, preventDefault() { prevented = true; } }); return prevented; };
  return { buttons, context, doc, fire, dirty: () => dirty };
}

test("AUD-022 mounted H3 radios have one tab stop, synchronized initial ARIA and arrow navigation", () => {
  const h = modeHarness();
  assert.equal(h.buttons.length, 5);
  assert.deepEqual(h.buttons.map(button => button.tabIndex), [0, -1, -1, -1, -1]);
  assert.deepEqual(h.buttons.map(button => button.attributes["aria-checked"]), ["true", "false", "false", "false", "false"]);
  assert.equal(h.buttons.filter(button => button.tabIndex === 0).length, 1);
  assert.equal(h.fire(h.buttons[0], "ArrowRight"), true);
  assert.equal(h.doc.activeElement, h.buttons[1]); assert.equal(h.buttons[1].attributes["aria-checked"], "true");
  h.fire(h.buttons[1], "ArrowDown"); assert.equal(h.doc.activeElement, h.buttons[2]);
  h.fire(h.buttons[2], "ArrowLeft"); assert.equal(h.doc.activeElement, h.buttons[1]);
  h.fire(h.buttons[1], "ArrowUp"); assert.equal(h.doc.activeElement, h.buttons[0]);
  h.fire(h.buttons[0], "ArrowLeft"); assert.equal(h.doc.activeElement, h.buttons[4]);
  h.fire(h.buttons[4], "ArrowRight"); assert.equal(h.doc.activeElement, h.buttons[0]);
});

test("AUD-022 Space and pointer activation change mode once; restoration does not steal focus", () => {
  const h = modeHarness();
  h.doc.activeElement = h.buttons[2];
  const before = h.dirty(); assert.equal(h.fire(h.buttons[2], " "), true);
  assert.equal(h.dirty(), before + 1); assert.equal(h.buttons[2].attributes["aria-checked"], "true");
  const pointerBefore = h.dirty(); for (const callback of h.buttons[4].events.click) callback({ currentTarget: h.buttons[4] });
  assert.equal(h.dirty(), pointerBefore + 1); assert.equal(h.buttons[4].attributes["aria-checked"], "true");
  h.doc.activeElement = h.buttons[1]; h.context.setMode("L2VA", false);
  assert.equal(h.doc.activeElement, h.buttons[1]); assert.equal(h.buttons[3].tabIndex, 0);
  assert.equal(h.buttons.filter(button => button.tabIndex === 0).length, 1);
});