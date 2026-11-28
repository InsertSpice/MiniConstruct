import { adoptSavedMedia, classifyAssetFile, mediaPayloadStatus, readMediaReference } from "../../web/js/media-assets.js";
import assert from "node:assert/strict";
import test from "node:test";
import { readFile } from "node:fs/promises";
import { runInNewContext } from "node:vm";
import { createReferenceAuthority, pictureDigest, replacePicture } from "../../web/js/reference-authority.js";
import { createNavigationAuthority } from "../../web/js/navigation-authority.js";
import { storyGenerationFeedback } from "../../web/js/story-generation-feedback.js";
import { Element } from "./support/dom.mjs";
import * as identityHelpers from "../../web/js/subject-identity.js";
import { subjectIdentityPresentation } from "../../web/js/reference-asset-groups.js";

const dataUrl = bytes => `data:image/jpeg;base64,${Buffer.from(bytes).toString("base64")}`;
const processed = bytes => dataUrl([99, ...bytes]);
const asset = () => ({ id: "slot", kind: "image", filename: "outfit.png", mimeType: "image/jpeg", order: 0,
  role: "environment", notes: "Preserve these notes", options: { custom: true }, comparisonSubjects: ["subject-1", "subject-2"],
  subjectIdentity: { subjectId: "subject-1", focus: "outfit", view: "rear", layout: "reference_sheet" },
  image: { data_url: dataUrl([1, 2, 3]), width: 1, height: 1 } });

test("same filename replacement preserves the whole semantic slot and changes content identity", async () => {
  const old = asset();
  const image = { data_url: dataUrl([4, 5, 6]), width: 8, height: 6 };
  const replacement = replacePicture(old, { name: "outfit.png", type: "image/png" }, image);
  const { filename, mimeType, image: oldImage, ...semantics } = old;
  const { filename: newFilename, mimeType: newMime, image: newImage, ...newSemantics } = replacement;
  assert.deepEqual(newSemantics, semantics);
  assert.equal(newFilename, filename); assert.equal(newMime, mimeType); assert.deepEqual(newImage, image);
  assert.notEqual(await pictureDigest(oldImage.data_url), await pictureDigest(newImage.data_url));
  assert.equal(old.image.data_url, dataUrl([1, 2, 3]));
});

test("reference boundary excludes unrelated Workspace fields, omits canonical pixels, retries failed writes", async () => {
  const context = { saved: true, projectId: "p", generationId: "g", projectFingerprint: "old", creativeRequest: "Unsaved" };
  const references = { assets: [asset()], subjects: [{ id: "subject-1", number: 1 }], nextSubjectNumber: 2 };
  const calls = []; let fail = false;
  const authority = createReferenceAuthority({ getContext: () => context, getReferences: () => references,
    api: { syncReferenceAssets: async (p, g, body) => { calls.push(body); if (fail) throw new Error("Offline");
      return { projectFingerprint: `saved-${calls.length}`, changed: true }; } },
    onMutation: response => { context.projectFingerprint = response.projectFingerprint; } });
  await authority.sync();
  assert.deepEqual(Object.keys(calls[0]).sort(), ["assets", "expectedProjectFingerprint", "subjects"]);
  await authority.sync();
  assert.equal(calls.length, 1, "authoritatively unchanged collection skips the write");
  references.assets[0].notes = "Changed notes";
  await authority.sync();
  assert.equal(calls[1].assets[0].image.data_url, undefined);
  assert.equal(calls[1].assets[0].imageSha256, await pictureDigest(references.assets[0].image.data_url));
  references.assets[0].image.data_url = dataUrl([9, 8, 7]); fail = true;
  await assert.rejects(authority.sync(), /Offline/);
  assert.equal(context.projectFingerprint, "saved-2");
  fail = false; await authority.sync();
  assert.equal(calls[3].assets[0].image.data_url, dataUrl([9, 8, 7]));
  assert.equal(calls[3].expectedProjectFingerprint, "saved-2");
});

test("Reference sync uses a known same-tab mutation receipt adopted while Picture hashing yields", async t => {
  const context = { saved: true, projectId: "p", generationId: "g", projectFingerprint: "F1", projectEditFingerprint: "E1", navigationTicket: { id: 1 } };
  let finish, started;
  const entered = new Promise(resolve => { started = resolve; });
  const late = new Promise(resolve => { finish = resolve; });
  const digest = crypto.subtle.digest.bind(crypto.subtle);
  t.mock.method(crypto.subtle, "digest", async (...args) => { started(); await late; return digest(...args); });
  const calls = [];
  const authority = createReferenceAuthority({ getContext: () => context,
    getReferences: () => ({ assets: [asset()], subjects: [] }),
    api: { syncReferenceAssets: async (p, g, body) => { calls.push(body); return {}; } }, onMutation() {} });
  const pending = authority.sync(); await entered;
  context.projectFingerprint = "F2"; finish(); await pending;
  assert.equal(calls.length, 1);
  assert.equal(calls[0].expectedProjectFingerprint, "F2");
});

test("Reference hashing cannot overwrite a superseding edit-authority snapshot", async t => {
  const context = { saved: true, projectId: "p", generationId: "g", projectFingerprint: "F1", projectEditFingerprint: "E1" };
  let release, started;
  const entered = new Promise(resolve => started = resolve), late = new Promise(resolve => release = resolve);
  const digest = crypto.subtle.digest.bind(crypto.subtle);
  t.mock.method(crypto.subtle, "digest", async (...args) => { started(); await late; return digest(...args); });
  const authority = createReferenceAuthority({ getContext: () => context, getReferences: () => ({ assets: [asset()], subjects: [] }),
    api: { syncReferenceAssets: () => assert.fail("superseded snapshot cannot write") }, onMutation() {} });
  const pending = authority.sync(); await entered;
  context.projectFingerprint = "F2"; context.projectEditFingerprint = "E2"; release();
  await assert.rejects(pending, /Project edits changed/);
});

test("Reference sync rejects a same-ID navigation replacement during its request", async () => {
  const context = { saved: true, projectId: "p", generationId: "g", projectFingerprint: "F1", navigationTicket: { id: 1 } };
  let finish, started;
  const entered = new Promise(resolve => { started = resolve; });
  const mutations = [];
  const authority = createReferenceAuthority({ getContext: () => context,
    getReferences: () => ({ assets: [], subjects: [] }),
    api: { syncReferenceAssets: () => { started(); return new Promise(resolve => { finish = resolve; }); } },
    onMutation: response => mutations.push(response) });
  const pending = authority.sync(); await entered;
  context.navigationTicket = { id: 2 }; context.projectFingerprint = "current-reload";
  finish({ projectFingerprint: "old-response" });
  await assert.rejects(pending, /active Generation changed/);
  assert.deepEqual(mutations, []);
  assert.equal(context.projectFingerprint, "current-reload");
});

test("queued Reference sync cannot migrate its intent to a superseding navigation", async () => {
  const context = { saved: true, projectId: "p", generationId: "g", projectFingerprint: "f", navigationTicket: { id: 1 } };
  let release, started;
  const entered = new Promise(resolve => started = resolve), calls = [];
  const authority = createReferenceAuthority({ getContext: () => context, getReferences: () => ({ assets: [], subjects: [] }),
    api: { syncReferenceAssets: async (p, g) => { calls.push([p, g]); started(); return new Promise(resolve => release = resolve); } }, onMutation() {} });
  const first = authority.sync(); await entered;
  const second = authority.sync();
  const rejected = Promise.allSettled([first, second]);
  context.navigationTicket = { id: 2 }; context.generationId = "new";
  release({});
  assert.ok((await rejected).every(result => result.status === "rejected"));
  assert.deepEqual(calls, [["p", "g"]]);
});

async function mountedAssets({ identity = false, holdSync = true } = {}) {
  const app = await readFile(new URL("../../web/js/app.js", import.meta.url), "utf8");
  const doc = { createElement: tag => { const node = new Element(tag, doc); node.dataset = {};
    node.classList = { toggle() {}, add() {} };
    node.insertBefore = (child, before) => { child.parentElement = node; node.children.splice(node.children.indexOf(before), 0, child); };
    if (tag === "canvas") {
      node.getContext = () => ({ drawImage: (source, x, y, width, height) => {
        assert.equal(x, 0); assert.equal(y, 0); assert.equal(width, 1600); assert.equal(height, 1200);
        node.source = source;
      } });
      node.toDataURL = (mime, quality) => {
        assert.equal(mime, "image/jpeg"); assert.equal(quality, .88);
        return processed(node.source.bytes);
      };
    }
    return node; } };
  const list = new Element("div", doc), picker = new Element("input", doc), mainPrompt = new Element("textarea", doc);
  const state = { assets: [asset()], subjects: [], nextSubjectNumber: 1, mode: "Ref2VA", activeProjectType: "filesystem",
    currentProjectId: "p", activeGenerationId: "g", dirty: false, projectFingerprint: "fingerprint",
    outputs: [], sequenceGenerations: [], planningRecommendations: [] };
  if (identity) {
    state.assets[0].role = "subject_identity";
    state.subjects = [{ id: "subject-1", number: 1 }];
    state.projectSequence = { subjects: structuredClone(state.subjects), nextSubjectNumber: 2 };
    state.nextSubjectNumber = 2;
  }
  const navigationAuthority = createNavigationAuthority();
  const calls = [], syncTargets = [], toasts = []; let canonical = structuredClone(state.assets), syncEntered = deferred(), fail = false;
  const switchResponse = deferred();
  const api = {
    activateGeneration: () => switchResponse.promise,
    syncReferenceAssets: async (p, g, body) => {
      calls.push(body); syncTargets.push([p, g]);
      const snapshot = structuredClone(state.assets);
      const subjects = structuredClone(state.projectSequence?.subjects || []);
      for (const subject of body.subjects) {
        if (!subjects.some(existing => existing.id === subject.id)) subjects.push(subject);
      }
      const nextSubjectNumber = Math.max(state.projectSequence?.nextSubjectNumber || 1, ...subjects.map(s => s.number + 1));
      if (holdSync) {
        const response = deferred();
        syncEntered.resolve(response);
        await response.promise;
      }
      if (fail) throw new Error("Save rejected");
      canonical = snapshot;
      return { changed: true, subjects, nextSubjectNumber, ...revision(calls.length) };
    },
  };
  let nextAssetId = 0;
  const scope = { state, document: doc, structuredClone, replacePicture, Blob, mediaPayloadStatus, navigationAuthority,
    classifyAssetFile, readMediaReference, availableSubjects: identityHelpers.availableSubjects,
    api, createReferenceAuthority, adoptSavedMedia,
    providerActivity: { active: () => null },
    storyPlanner: { confirmContextChange: () => true, hasPendingRequest: false, clearDraft() {}, invalidateReferences() {} },
    workflowPreparation: { invalidateReferences: async () => {} }, savedPrompts: null,
    invalidateProviderContext() {}, renderSequenceControls() {}, renderPlanningRecommendations() {},
    markRevisionStale() {}, refreshReferenceManifest: async () => {}, renderOutput() {},
    Option: function(text, value) { const option = new Element("option", doc); option.textContent = text; option.value = value; return option; },
    $: selector => ({ "#asset-file-input": picker, "#creative-request": mainPrompt })[selector] || list,
    $$: () => list.querySelectorAll("button, input, select, textarea"),
    normalizeSubjectsInState: () => {}, isSubjectIdentityAsset: () => false, isComparisonAsset: () => false,
    roleCatalog: { image: [["environment", "Environment"], ["general_visual", "General"]], video: [["general_video", "General Video"]] },
    setDirty: value => { state.dirty = value ?? true; }, toast: value => toasts.push(value), renderAssetActions: () => {},
    uid: () => nextAssetId++ === 0 ? "new-slot" : `new-slot-${nextAssetId}`, defaultSubjectIdentity: () => ({}),
    createImageBitmap: async file => ({ width: 3200, height: 2400, bytes: file.bytes, close() {} }),
    FileReader: class { readAsDataURL(file) { this.result = dataUrl(file.bytes); this.onload(); } },
  };
  if (identity) Object.assign(scope, identityHelpers, {
    subjectIdentityPresentation,
    roleCatalog: { image: [["subject_identity", "Subject identity"], ["environment", "Environment"]] },
    normalizeSubjectsInState: () => Object.assign(state, identityHelpers.normalizeSubjectRegistry(
      state.subjects, state.assets, state.nextSubjectNumber, state.projectSequence)),
  });
  picker.click = () => { picker.clicked = true; };
  scope.renderAssets = () => { list.replaceChildren(scope.assetCard(state.assets[0], "Picture 1")); };
  const start = app.indexOf("let referenceAuthority = null"), end = app.indexOf("async function runConnection(");
  runInNewContext(app.slice(start, end) + "\nfunction pendingMutation() { return referenceMutation; }", scope);
  const contextStart = app.indexOf("function projectMutationContext(");
  const initStart = app.indexOf("async function init()", contextStart);
  const receiptStart = app.indexOf("  const outputMutation =", initStart);
  const receiptEnd = app.indexOf("  renderedTakes = ", receiptStart);
  runInNewContext(app.slice(contextStart, initStart) + app.slice(receiptStart, receiptEnd), scope);
  scope.renderAssets = () => { list.replaceChildren(...state.assets.map(item => scope.assetCard(item, "Picture 1"))); };
  scope.renderAssets();
  const switchStart = app.indexOf("async function switchGeneration(");
  runInNewContext(app.slice(switchStart, app.indexOf("function structuralSequenceReady(", switchStart)), scope);
  return { scope, list, picker, mainPrompt, state, calls, syncTargets, toasts, switchResponse, canonical: () => canonical,
    fail: () => { fail = true; }, syncEntered: () => syncEntered.promise,
    release: async () => {
      const response = await syncEntered.promise;
      syncEntered = deferred();
      response.resolve();
    } };
}

function deferred() {
  let resolve, reject;
  const promise = new Promise((yes, no) => { resolve = yes; reject = no; });
  return { promise, resolve, reject };
}

const pictureFile = name => ({ name, type: "image/png", size: 3, bytes: [7, 8, 9] });
const revision = n => ({
  projectFingerprint: `revision-${n}`,
  projectEditFingerprint: `edit-${n}`,
  projectUpdatedAt: new Date(n * 1000).toISOString(),
});

test("a two-Picture drop stops after navigation during the first decode", async () => {
  const s = await mountedAssets({ holdSync: false });
  const gate = deferred(), decoded = [];
  const decode = s.scope.createImageBitmap;
  s.scope.createImageBitmap = async file => {
    decoded.push(file.name);
    if (file.name === "first.png") await gate.promise;
    return decode(file);
  };
  const ingest = s.scope.ingestAssetFiles([pictureFile("first.png"), pictureFile("second.png")], null, null, null, "");
  assert.deepEqual(decoded, ["first.png"]);
  s.scope.navigationAuthority.begin("p", "g");
  s.state.activeGenerationId = "g2";
  s.state.assets = [{ ...asset(), notes: "G2 edit" }];
  s.scope.renderAssets();
  gate.resolve();
  await ingest;
  assert.deepEqual(s.syncTargets, []);
  assert.deepEqual(decoded, ["first.png"]);
  assert.deepEqual(s.state.assets, [{ ...asset(), notes: "G2 edit" }]);
  assert.deepEqual(s.toasts, []);
});

test("returning to the same Generation cannot revive a pending drop", async () => {
  const s = await mountedAssets({ holdSync: false });
  const gate = deferred(), decoded = [];
  const decode = s.scope.createImageBitmap;
  s.scope.createImageBitmap = async file => {
    decoded.push(file.name);
    await gate.promise;
    return decode(file);
  };
  const ingest = s.scope.ingestAssetFiles([pictureFile("first.png"), pictureFile("second.png")], null, null, null, "");
  s.scope.navigationAuthority.begin("p", "g");
  s.state.activeGenerationId = "g2";
  s.scope.navigationAuthority.begin("p", "g2");
  s.state.activeGenerationId = "g";
  s.state.assets = [{ ...asset(), notes: "Edit after returning" }];
  gate.resolve();
  await ingest;
  assert.deepEqual(decoded, ["first.png"]);
  assert.deepEqual(s.syncTargets, []);
  assert.equal(s.state.assets[0].notes, "Edit after returning");
  assert.equal(s.state.assets.length, 1);
  assert.deepEqual(s.toasts, []);
});

async function rejectGenerationSwitch(s) {
  const switching = s.scope.switchGeneration("g2");
  s.switchResponse.reject(new Error("Switch rejected"));
  assert.equal(await switching, false);
  assert.equal(s.state.activeGenerationId, "g");
}

test("a rejected Generation switch and reference write restore only the failed Picture and Subject", async () => {
  const s = await mountedAssets({ identity: true });
  Object.assign(s.state, revision(0));
  const files = ["saved.png", "pending.png", "later.png"].map(pictureFile);
  const ingest = s.scope.ingestAssetFiles(files, "image");
  await s.release(); // Save the first Picture before the next write begins.
  await s.syncEntered();
  const committed = s.canonical();
  const subjects = structuredClone(s.state.projectSequence.subjects);
  assert.deepEqual(committed.map(a => a.filename), ["outfit.png", "saved.png"]);
  assert.equal(s.state.assets.length, 3);
  assert.equal(s.state.subjects.length, 3);
  assert.equal(s.state.nextSubjectNumber, 4);

  await rejectGenerationSwitch(s);
  s.mainPrompt.value = "A concurrent Main Prompt edit";
  s.scope.setDirty();
  s.fail();
  await s.release(); await ingest;

  assert.deepEqual(s.state.assets, committed);
  assert.deepEqual(s.state.subjects, subjects);
  assert.equal(s.state.nextSubjectNumber, 3);
  assert.equal(s.state.projectSequence.nextSubjectNumber, 3);
  for (const [key, value] of Object.entries(revision(1))) assert.equal(s.state[key], value);
  assert.equal(s.state.dirty, true);
  assert.equal(s.mainPrompt.value, "A concurrent Main Prompt edit");
  assert.equal(s.list.querySelectorAll(".asset-card").length, 2);
  assert.deepEqual(s.syncTargets, [["p", "g"], ["p", "g"]]);
  assert.deepEqual(s.toasts, ["Could not switch Generation: Switch rejected", "Could not save Reference Assets: Save rejected"]);
});

test("a successful reference write settles its receipt after the Generation switch fails", async () => {
  const s = await mountedAssets({ identity: true });
  Object.assign(s.state, revision(0));
  const files = ["saved.png", "later.png"].map(pictureFile);
  const ingest = s.scope.ingestAssetFiles(files, "image");
  await s.syncEntered();

  await rejectGenerationSwitch(s);
  await s.release(); await ingest;

  assert.equal(s.state.dirty, false);
  assert.deepEqual(structuredClone(s.state.assets), s.canonical());
  assert.deepEqual(s.state.assets.map(a => a.filename), ["outfit.png", "saved.png"]);
  assert.deepEqual(s.state.subjects, s.state.projectSequence.subjects);
  assert.equal(s.state.nextSubjectNumber, 3);
  assert.equal(s.state.projectSequence.nextSubjectNumber, 3);
  for (const [key, value] of Object.entries(revision(1))) assert.equal(s.state[key], value);
  assert.equal(s.list.querySelectorAll(".asset-card").length, 2);
  assert.deepEqual(s.syncTargets, [["p", "g"]]);
  assert.deepEqual(s.toasts, ["Could not switch Generation: Switch rejected"]);
  s.scope.api.syncReferenceAssets = () => assert.fail("The verified references must not be written again");
  await s.scope.syncReferenceAuthority();
});

test("a refresh failure after an accepted write keeps the saved Picture and asks to reopen", async () => {
  const s = await mountedAssets();
  s.scope.refreshReferenceManifest = async () => { throw new Error("Refresh failed"); };
  const files = ["saved.png", "later.png"].map(pictureFile);
  const ingest = s.scope.ingestAssetFiles(files, null, null, null, "");
  await s.syncEntered();

  await rejectGenerationSwitch(s);
  await s.release(); await ingest;

  assert.deepEqual(structuredClone(s.state.assets), s.canonical());
  assert.equal(s.state.assets[1].filename, "saved.png");
  assert.equal(s.state.projectEditFingerprint, revision(1).projectEditFingerprint);
  assert.deepEqual(s.syncTargets, [["p", "g"]]);
  assert.deepEqual(s.toasts, ["Could not switch Generation: Switch rejected",
    "Reference Assets were saved, but the editor could not refresh. Reopen this Generation to review them."]);
});

test("a late reference write rejection leaves a successfully adopted Generation untouched", async () => {
  const s = await mountedAssets();
  const replacement = { assets: [{ ...asset(), notes: "G2 reference" }],
    subjects: [{ id: "g2-subject", number: 7 }], nextSubjectNumber: 8, dirty: false,
    activeGenerationId: "g2", ...revision(2) };
  s.scope.adoptProjectResponse = response => {
    s.scope.navigationAuthority.invalidate();
    Object.assign(s.state, structuredClone(response));
    s.scope.renderAssets();
  };
  const files = ["pending.png", "later.png"].map(pictureFile);
  const ingest = s.scope.ingestAssetFiles(files, null, null, null, "");
  await s.syncEntered();

  const switching = s.scope.switchGeneration("g2");
  s.switchResponse.resolve(replacement);
  assert.equal(await switching, true);
  s.mainPrompt.value = "G2 Main Prompt edit";
  s.scope.setDirty();
  s.fail();
  await s.release(); await ingest;

  for (const [key, value] of Object.entries({ ...replacement, dirty: true })) assert.deepEqual(s.state[key], value);
  assert.equal(s.mainPrompt.value, "G2 Main Prompt edit");
  assert.equal(s.list.querySelector("textarea").value, "G2 reference");
  assert.deepEqual(s.syncTargets, [["p", "g"]]);
  assert.deepEqual(s.toasts, []);
});

test("a rejected Generation switch and reference write restore an ordinary Remove", async () => {
  const s = await mountedAssets({ identity: true });
  Object.assign(s.state, revision(0));
  const before = structuredClone(s.state.assets);
  const subjects = structuredClone(s.state.subjects);
  const remove = s.list.querySelectorAll("button").find(button => button.textContent === "Remove");
  await remove.emit("click");
  const pending = s.scope.pendingMutation();
  await s.syncEntered();
  assert.deepEqual(s.state.assets, []);
  assert.deepEqual(s.state.subjects, []);

  await rejectGenerationSwitch(s);
  s.fail();
  await s.release();
  await assert.rejects(pending, /Save rejected/);

  assert.deepEqual(s.state.assets, before);
  assert.deepEqual(s.state.subjects, subjects);
  assert.equal(s.state.dirty, false);
  assert.equal(s.state.projectFingerprint, revision(0).projectFingerprint);
  assert.equal(s.list.querySelectorAll(".asset-card").length, 1);
  assert.equal(s.list.querySelectorAll("button").find(button => button.textContent === "Remove").disabled, false);
});

test("navigation before dispatch restores a provisional Remove without writing", async () => {
  const s = await mountedAssets();
  const before = structuredClone(s.state.assets);
  const remove = s.list.querySelectorAll("button").find(button => button.textContent === "Remove");
  const click = remove.emit("click");
  const pending = s.scope.pendingMutation();
  assert.equal(s.state.assets.length, 0);

  await rejectGenerationSwitch(s);
  await click; await pending;

  assert.deepEqual(s.state.assets, before);
  assert.equal(s.state.dirty, false);
  assert.equal(s.list.querySelectorAll(".asset-card").length, 1);
  assert.deepEqual(s.syncTargets, []);
});

test("a stale reference sync rejection after returning cannot roll back the reopened Generation", async () => {
  const s = await mountedAssets();
  const ingest = s.scope.ingestAssetFiles([pictureFile("pending.png")], null, null, null, "");
  await s.syncEntered();
  s.fail();
  s.scope.navigationAuthority.begin("p", "g");
  s.state.activeGenerationId = "g2";
  s.scope.navigationAuthority.begin("p", "g2");
  s.state.activeGenerationId = "g";
  s.state.assets = [{ ...asset(), notes: "Edit after returning" }];
  s.scope.renderAssets();
  await s.release(); await ingest;
  assert.deepEqual(s.syncTargets, [["p", "g"]]);
  assert.deepEqual(s.state.assets, [{ ...asset(), notes: "Edit after returning" }]);
  assert.deepEqual(s.toasts, []);
});

test("a successful first attachment remains canonical when navigation supersedes later Pictures", async () => {
  const s = await mountedAssets({ holdSync: false });
  const entered = deferred(), gate = deferred(), decoded = [];
  const decode = s.scope.createImageBitmap;
  s.scope.createImageBitmap = async file => {
    decoded.push(file.name);
    if (file.name === "pending.png") { entered.resolve(); await gate.promise; }
    return decode(file);
  };
  const files = ["saved.png", "pending.png", "remaining.png"].map(pictureFile);
  const ingest = s.scope.ingestAssetFiles(files, null, null, null, "");
  await entered.promise;
  assert.equal(s.canonical()[1].filename, "saved.png");
  assert.deepEqual(s.syncTargets, [["p", "g"]]);
  s.scope.navigationAuthority.begin("p", "g");
  s.state.activeGenerationId = "g2";
  s.state.assets = [];
  gate.resolve(); await ingest;
  assert.equal(s.canonical()[1].filename, "saved.png");
  assert.deepEqual(s.syncTargets, [["p", "g"]]);
  assert.deepEqual(decoded, ["saved.png", "pending.png"]);
  assert.deepEqual(s.state.assets, []);
  assert.deepEqual(s.toasts, []);
});

test("a saved Project drop synchronizes valid Pictures in order around invalid files", async () => {
  const s = await mountedAssets({ holdSync: false });
  const decode = s.scope.createImageBitmap;
  s.scope.createImageBitmap = async file => {
    if (file.name === "damaged.png") throw new Error("Could not read image");
    return decode(file);
  };
  s.scope.FileReader = class { readAsDataURL() { this.onerror(); } };
  const files = [pictureFile("first.png"), { name: "unsupported.xyz", type: "" }, pictureFile("damaged.png"), pictureFile("last.png")];
  await s.scope.ingestAssetFiles(files, null, null, null, "");
  assert.deepEqual(s.syncTargets, [["p", "g"], ["p", "g"]]);
  assert.deepEqual(s.canonical().slice(1).map(({ filename, order }) => [filename, order]), [["first.png", 1], ["last.png", 2]]);
  assert.deepEqual(s.toasts, ["Could not save Reference Assets: Could not read image.",
    "2 reference assets added", "Unsupported or incompatible: unsupported.xyz, damaged.png"]);
});

test("a multi-file picker adds ordered Pictures to an unsaved workspace without syncing", async () => {
  const s = await mountedAssets({ identity: true });
  s.state.activeProjectType = "unsaved";
  s.state.currentProjectId = null;
  s.scope.chooseAsset("image");
  assert.equal(s.picker.multiple, true);
  await s.scope.ingestPickedAssetFiles({ target: { files: [pictureFile("first.png"), pictureFile("second.png")] } });
  assert.deepEqual(s.state.assets.slice(1).map(({ filename, order }) => [filename, order]), [["first.png", 1], ["second.png", 2]]);
  assert.deepEqual(s.syncTargets, []);
  assert.equal(s.state.dirty, true);
  assert.deepEqual(s.toasts, ["2 reference assets added"]);
});

test("importing over an unsaved workspace supersedes its pending drop even with the same null IDs", async () => {
  const s = await mountedAssets({ holdSync: false });
  Object.assign(s.state, { activeProjectType: "unsaved", currentProjectId: null, activeGenerationId: null });
  const gate = deferred(), decoded = [];
  const decode = s.scope.createImageBitmap;
  s.scope.createImageBitmap = async file => {
    decoded.push(file.name);
    await gate.promise;
    return decode(file);
  };
  const ingest = s.scope.ingestAssetFiles([pictureFile("first.png"), pictureFile("second.png")], null, null, null, "");
  const imported = { workspace: { projectName: "Imported", assets: [{ ...asset(), notes: "Imported reference" }] } };
  Object.assign(s.scope, {
    metadataOnlyWorkspace: workspace => workspace,
    api: { validateProject: async () => imported },
    storyPlanner: { confirmContextChange: () => true, resetProjectContext() {}, restoreStoryIdea() {},
      restoreStoryCreativeDirection() {}, restoreStoryPlanningStyle() {} },
    invalidateProviderContext() {}, rememberProjectLocation() {}, setEphemeralSequence() {}, resetUnsavedProjectState() {},
    importedSequenceMetadata: () => ({}), prepareImportedWorkspace: workspace => workspace,
    restoreWorkspace: workspace => { s.state.assets = workspace.assets; },
    saveProject: async () => ({ saved: false }),
  });
  const app = await readFile(new URL("../../web/js/app.js", import.meta.url), "utf8");
  runInNewContext(app.slice(app.indexOf("async function importProject("), app.indexOf("function updateCharCount(")), s.scope);
  await s.scope.importProject(new File([JSON.stringify(imported)], "import.json"));
  gate.resolve(); await ingest;
  assert.deepEqual(decoded, ["first.png"]);
  assert.deepEqual(s.state.assets, imported.workspace.assets);
  assert.equal(s.state.assets.length, 1);
  assert.deepEqual(s.syncTargets, []);
  assert.deepEqual(s.toasts, ["Project imported but not saved; choose a different name."]);
});

test("a picker opened before navigation cannot attach its selection to the new Generation", async () => {
  const s = await mountedAssets({ holdSync: false });
  s.scope.chooseAsset("image");
  s.scope.navigationAuthority.invalidate();
  s.state.activeGenerationId = "g2";
  await s.scope.ingestPickedAssetFiles({ target: { files: [pictureFile("picked.png")] } });
  assert.deepEqual(s.syncTargets, []);
  assert.equal(s.state.assets.length, 1);
  assert.deepEqual(s.toasts, []);
});

test("a pending Subject picker cannot restore a removed Subject or attach to its neighbour", async () => {
  const s = await mountedAssets({ identity: true, holdSync: false });
  s.state.projectSequence.subjects.push({ id: "subject-2", number: 2 });
  const gate = deferred(), decoded = [];
  const decode = s.scope.createImageBitmap;
  s.scope.createImageBitmap = async file => {
    decoded.push(file.name);
    await gate.promise;
    return decode(file);
  };
  s.scope.chooseAsset("image", null, "subject-1");
  const ingest = s.scope.ingestPickedAssetFiles({ target: { files: [pictureFile("first.png"), pictureFile("second.png")] } });
  s.state.projectSequence.subjects.shift();
  s.state.subjects = [{ id: "subject-2", number: 2 }];
  s.state.assets = [];
  gate.resolve(); await ingest;
  assert.deepEqual(decoded, ["first.png"]);
  assert.deepEqual(s.syncTargets, []);
  assert.deepEqual(s.state.assets, []);
  assert.deepEqual(s.state.subjects, [{ id: "subject-2", number: 2 }]);
  assert.deepEqual(s.toasts, ["The reference attachment target is no longer available."]);
});

test("an upload that completes after navigation cannot attach media or start the next file", async () => {
  const s = await mountedAssets({ holdSync: false });
  const response = deferred(), uploads = [];
  const original = globalThis.fetch;
  globalThis.fetch = (url, options) => {
    uploads.push([url, options.body]);
    return response.promise;
  };
  try {
    s.scope.readDuration = () => assert.fail("stale upload should skip duration probing");
    const clip = new File(["clip bytes"], "clip.mp4", { type: "video/mp4" });
    const ingest = s.scope.ingestAssetFiles([clip, pictureFile("later.png")], null, null, null, "");
    assert.deepEqual(uploads, [["/api/media/video", clip]]);
    s.scope.navigationAuthority.invalidate();
    s.state.activeGenerationId = "g2";
    s.state.assets = [];
    response.resolve({ ok: true, json: async () => ({ uploadId: "temporary" }) });
    await ingest;
    assert.deepEqual(s.syncTargets, []);
    assert.deepEqual(s.state.assets, []);
    assert.deepEqual(s.toasts, []);
  } finally {
    globalThis.fetch = original;
  }
});

test("the Video picker rejects an Audio MIME and saves a generic MP4 with its upload MIME", async () => {
  const s = await mountedAssets({ holdSync: false });
  const generic = new File(["clip bytes"], "generic.mp4", { type: "application/octet-stream" });
  const conflict = new File(["audio bytes"], "conflict.mp4", { type: "audio/mpeg" });
  const payload = { uploadId: "staged", byteLength: generic.size };
  const requests = [];
  const original = globalThis.fetch;
  globalThis.fetch = async (url, { body, headers }) => {
    requests.push([url, body, headers["Content-Type"]]);
    return { ok: true, json: async () => payload };
  };
  try {
    s.scope.readDuration = async () => 2;
    s.scope.chooseAsset("video");
    await s.scope.ingestPickedAssetFiles({ target: { files: [conflict, generic] } });
    assert.deepEqual(requests, [["/api/media/video", generic, "video/mp4"]]);
    assert.deepEqual(s.syncTargets, [["p", "g"]]);
    const saved = s.calls[0].assets[1];
    assert.equal(saved.filename, "generic.mp4");
    assert.equal(saved.mimeType, "video/mp4");
    assert.deepEqual(saved.mediaPayload, payload);
    assert.deepEqual(s.toasts, ["generic.mp4 added", "Unsupported or incompatible: conflict.mp4"]);
  } finally {
    globalThis.fetch = original;
  }
});

test("mounted Remove waits for canonical success; failure restores card and reports error", async () => {
  for (const failing of [false, true]) {
    const s = await mountedAssets();
    if (failing) s.fail();
    const remove = s.list.querySelectorAll("button").find(button => button.textContent === "Remove");
    await remove.emit("click");
    assert.equal(remove.disabled, true);
    assert.equal(s.list.querySelectorAll(".asset-card").length, 1, "old canonical card remains until success");
    const pending = s.scope.pendingMutation(); await s.release();
    if (failing) await assert.rejects(pending, /Save rejected/); else await pending;
    assert.equal(s.list.querySelectorAll(".asset-card").length, failing ? 1 : 0);
    assert.equal(s.canonical().length, failing ? 1 : 0);
    assert.equal(s.state.dirty, false);
    if (failing) assert.match(s.toasts[0], /Save rejected/);
  }
});

test("mounted Replace uses the normal single-file picker and adopts pixels only after canonical success", async () => {
  for (const failing of [false, true]) {
    const s = await mountedAssets();
    if (failing) s.fail();
    const replace = s.list.querySelectorAll("button").find(button => button.textContent === "Replace Picture");
    await replace.emit("click");
    assert.equal(s.picker.accept, "image/*"); assert.equal(s.picker.multiple, false); assert.equal(s.picker.clicked, true);
    const ingest = s.scope.ingestAssetFiles([{ name: "outfit.png", type: "image/png", size: 3, bytes: [7, 8, 9] }], "image", "slot");
    assert.equal(s.list.querySelector("img").src, dataUrl([1, 2, 3]));
    await s.release(); await ingest;
    const expected = failing ? dataUrl([1, 2, 3]) : processed([7, 8, 9]);
    assert.equal(s.list.querySelector("img").src, expected);
    assert.equal(s.state.assets[0].id, "slot"); assert.equal(s.state.assets[0].notes, "Preserve these notes");
    assert.equal(s.state.assets[0].image.width, failing ? 1 : 1600); assert.equal(s.state.dirty, false);
    assert.equal(s.canonical()[0].image.data_url, expected);
    if (!failing) {
      assert.equal(s.state.assets[0].mimeType, "image/jpeg");
      assert.notEqual(await pictureDigest(expected), await pictureDigest(dataUrl([1, 2, 3])));
      assert.notEqual(expected, dataUrl([7, 8, 9]), "processed evidence differs from source bytes");
    }
    if (failing) assert.match(s.toasts[0], /Save rejected/);
  }
});

test("mounted Add saves reference bytes without saving unrelated dirty authoring", async () => {
  const s = await mountedAssets(); s.state.dirty = true;
  const ingest = s.scope.ingestAssetFiles([{ name: "outfit.png", type: "image/png", size: 3, bytes: [7, 8, 9] }], "image");
  await s.release(); await ingest;
  assert.equal(s.canonical().length, 2);
  assert.equal(s.canonical()[1].id, "new-slot");
  assert.equal(s.canonical()[1].image.data_url, processed([7, 8, 9]));
  assert.equal(s.state.dirty, true);
  assert.deepEqual(Object.keys(s.calls[0]).sort(), ["assets", "expectedProjectFingerprint", "subjects"]);
});

test("mounted Fresh-copy Picture removal retains dormant identity; new and attach actions stay distinct", async () => {
  for (const attach of [false, true]) {
    const s = await mountedAssets({ identity: true });
    const remove = s.list.querySelectorAll("button").find(button => button.textContent === "Remove");
    await remove.emit("click");
    const pending = s.scope.pendingMutation(); await s.release(); await pending;
    assert.deepEqual(s.state.subjects, []);
    assert.deepEqual(s.state.projectSequence, { subjects: [{ id: "subject-1", number: 1 }], nextSubjectNumber: 2 });
    assert.deepEqual(s.calls[0].assets, []);
    assert.deepEqual(s.calls[0].subjects, []);
    s.scope.chooseAsset("image", null, attach ? "subject-1" : null);
    assert.equal(s.state.pendingAssetPicker.subjectId, attach ? "subject-1" : null);
    const added = s.scope.ingestPickedAssetFiles({ target: { files: [pictureFile("character.png")] } });
    await s.release(); await added;
    const subject = s.state.subjects[0];
    assert.equal(subject.number, attach ? 1 : 2);
    assert.equal(subject.id === "subject-1", attach);
    assert.equal(s.state.assets[0].subjectIdentity.subjectId, subject.id);
    assert.equal(s.calls[1].subjects[0].number, subject.number);
    assert.equal(s.state.projectSequence.subjects[0].id, "subject-1");
    assert.equal(s.state.projectSequence.nextSubjectNumber, attach ? 2 : 3);
    assert.equal(s.state.pendingAssetPicker, null);
  }
});

async function storyGate(s) {
  const app = await readFile(new URL("../../web/js/app.js", import.meta.url), "utf8");
  const feedback = {};
  const noop = () => {};
  Object.assign(s.scope, {
    AbortController, storyGenerationFeedback,
    $: () => feedback,
    providerActivity: { active: () => null, finish: noop }, providerAttempt: () => ({}),
    generationClickIntent: () => "start", providerContextEpoch: 0,
    markRevisionStale: noop, persistSettings: noop,
    // Stop after actual eligibility + reference synchronization, before any writer call.
    ensureDialogueResolution: async () => { throw new Error("Passed Story gate"); },
  });
  s.state.scenePlan = s.state.savedScenePlan = "Saved scene";
  runInNewContext(app.slice(app.indexOf("async function generate(authoringPath"), app.indexOf("function renderWarnings(")), s.scope);
  const pending = s.scope.generate("story");
  if (!s.state.dirty && s.state.activeProjectType === "filesystem") await s.release();
  await pending;
  return s.toasts.at(-1);
}

test("saved Notes remain clean, persist, and pass the actual Story H3 gate", async () => {
  const s = await mountedAssets();
  const notes = s.list.querySelector("textarea");
  notes.value = "New reference facts"; await notes.emit("input");
  assert.equal(s.state.assets[0].notes, notes.value);
  assert.equal(s.state.dirty, false);
  await notes.emit("change"); const pending = s.scope.pendingMutation();
  await s.release(); await pending;
  assert.equal(s.canonical()[0].notes, "New reference facts");
  assert.equal(s.state.dirty, false);
  const latestNotes = s.list.querySelector("textarea");
  latestNotes.value = "Latest facts before field completion"; await latestNotes.emit("input");
  assert.equal(await storyGate(s), "Passed Story gate");
  assert.equal(s.canonical()[0].notes, "Latest facts before field completion");
  assert.equal(s.state.dirty, false);
});

test("Notes preserve unrelated authoring dirtiness and the Story save gate", async () => {
  const s = await mountedAssets(); s.state.dirty = true;
  const notes = s.list.querySelector("textarea");
  notes.value = "Reference edit"; await notes.emit("input"); await notes.emit("change");
  const pending = s.scope.pendingMutation(); await s.release(); await pending;
  assert.equal(s.canonical()[0].notes, "Reference edit");
  assert.equal(s.state.dirty, true);
  assert.match(await storyGate(s), /Save the current Scene Plan/);
});

test("unsaved Notes mark the local Project dirty without a filesystem write", async () => {
  const s = await mountedAssets(); s.state.activeProjectType = "local";
  const notes = s.list.querySelector("textarea");
  notes.value = "Local reference edit"; await notes.emit("input");
  assert.equal(s.state.dirty, true);
  await notes.emit("change"); await s.scope.pendingMutation();
  assert.equal(s.state.assets[0].notes, "Local reference edit"); assert.equal(s.calls.length, 0);
});

test("failed Notes save retains retryable local text, reports error, and marks unsaved", async () => {
  const s = await mountedAssets(); s.fail();
  const notes = s.list.querySelector("textarea");
  notes.value = "Retry these facts"; await notes.emit("input"); await notes.emit("change");
  const pending = s.scope.pendingMutation(); await s.release(); await assert.rejects(pending, /Save rejected/);
  assert.equal(s.state.assets[0].notes, "Retry these facts");
  assert.equal(s.canonical()[0].notes, "Preserve these notes");
  assert.equal(s.state.dirty, true); assert.match(s.toasts[0], /Could not save Reference Assets: Save rejected/);
});


test("unavailable Picture sync carries historical digest without pixels; Replace restores explicit pixels", async () => {
  const broken = { ...asset(), image: null, payloadAvailability: "corrupt", payloadSha256: "a".repeat(64) };
  const calls = [];
  const refs = { assets: [broken], subjects: [] };
  const authority = createReferenceAuthority({
    getContext: () => ({ saved: true, projectId: "p", generationId: "g", projectFingerprint: "current" }),
    getReferences: () => refs, onMutation: () => {},
    api: { syncReferenceAssets: async (_p, _g, body) => { calls.push(body); return {}; } },
  });
  await authority.sync();
  assert.equal(calls[0].assets[0].image, null);
  assert.equal(calls[0].assets[0].imageSha256, broken.payloadSha256);
  refs.assets[0] = replacePicture(broken, { name: "replacement.png" }, asset().image);
  await authority.sync();
  assert.equal(calls[1].assets[0].image.data_url, asset().image.data_url);
  assert.equal(calls[1].assets[0].payloadAvailability, null);
});


test("mounted unavailable Picture retains recovery controls without fabricated preview pixels", async () => {
  for (const damage of ["missing", "corrupt"]) {
    for (const operation of ["remove", "replace"]) {
      const s = await mountedAssets();
      Object.assign(s.state.assets[0], { payloadSha256: await pictureDigest(s.state.assets[0].image.data_url),
        image: null, attached: false, payloadAvailability: damage });
      s.scope.renderAssets();
      assert.equal(s.list.querySelector("img"), null);
      assert.equal(s.list.querySelector(".asset-preview").textContent, "Picture unavailable");
      assert.ok(s.list.querySelectorAll("button").some(button => button.textContent === "Replace Picture"));
      const remove = s.list.querySelectorAll("button").find(button => button.textContent === "Remove");
      if (operation === "remove") {
        await remove.emit("click");
        const pending = s.scope.pendingMutation(); await s.release(); await pending;
        assert.equal(s.state.assets.length, 0);
      } else {
        const pending = s.scope.ingestAssetFiles([{ name: "new.png", type: "image/png", size: 3, bytes: [7, 8, 9] }], "image", "slot");
        assert.equal(s.list.querySelector("img"), null);
        await s.release(); await pending;
        assert.equal(s.list.querySelector("img").src, processed([7, 8, 9]));
        assert.equal(s.state.assets[0].payloadAvailability, null);
      }
    }
  }
});
