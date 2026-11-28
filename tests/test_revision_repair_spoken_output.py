"""Provider-free Revision and Repair Spoken Output authority regressions."""
from copy import deepcopy

import pytest
from fastapi.testclient import TestClient

from miniconstruct.api import routes
from miniconstruct.app import app
from miniconstruct.dialogue_language import dialogue_fingerprint, workspace_for_h3
from miniconstruct.h3.validator import validate_workspace_prompt
from miniconstruct.llm.client import LLMStreamEvent
from miniconstruct.models.workspace import DialogueLanguage
from test_h3_batch_f import audit, base_dialogue, findings
from test_repair import identity_prompt, identity_workspace, repair_request
from test_revision import decode_event, revision_request
from test_visual_handoff import env as handoff_env
from test_i2va_native_continuation import env as native_env


SOURCE = "Kent: Run!"
SPOKEN = "Kent: \u9003\u3052\u3066\uff01"
BLOCK = "<d>[Japanese] \u9003\u3052\u3066\uff01</d>"
PROMPT = base_dialogue(BLOCK)
BROKEN = PROMPT.split("\n\nnon_diegetic_music:")[0]


def resolution(source=SOURCE, spoken=SPOKEN, status="current"):
    return {"sourceText": source, "resolvedText": spoken, "targetLanguage": "ja",
            "status": status, "sourceFingerprint": dialogue_fingerprint(source, DialogueLanguage.JA)}


@pytest.fixture
def translated(workspace_factory):
    return workspace_factory(dialogue=SOURCE, dialogueLanguage="ja", dialogueResolution=resolution())


@pytest.fixture
def provider(monkeypatch):
    class Writer:
        def __init__(self):
            self.calls = []
            self.response = None
            self.constructed = 0

        def factory(self, _):
            self.constructed += 1
            return self

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            pass

        async def generate(self, messages):
            self.calls.append(deepcopy(messages))
            assert self.response is not None
            return self.response

        async def stream_events(self, messages):
            self.calls.append(deepcopy(messages))
            assert self.response is not None
            yield LLMStreamEvent("content", self.response)

    def forbidden(*_, **__):
        pytest.fail("Revision and Repair must not translate dialogue")

    writer = Writer()
    monkeypatch.setattr(routes, "OpenAICompatibleClient", writer.factory)
    monkeypatch.setattr(routes, "resolve_dialogue", forbidden)
    monkeypatch.setattr("miniconstruct.dialogue_language.OpenAICompatibleClient", forbidden)
    monkeypatch.setattr("miniconstruct.generation.resolve_dialogue", forbidden)
    return writer


async def revise(provider, workspace, original, selected, replacement, **updates):
    request = revision_request(workspace, full_prompt=original, selected=selected).model_copy(update=updates)
    provider.response = replacement
    events = [decode_event(raw) async for raw in routes.stream_revision_events(request, provider.factory)]
    assert [event for event, _ in events][-2:] == ["complete", "done"], events
    return next(data for event, data in events if event == "complete")


def test_generation_and_format_audit_accept_current_spoken_output(translated, provider):
    assert validate_workspace_prompt(PROMPT, workspace_for_h3(translated)).valid
    with TestClient(app) as client:
        result = audit(client, PROMPT, dialogue=SOURCE, dialogueLanguage="ja", dialogueResolution=resolution())
    assert result["valid"]
    assert provider.constructed == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("replace_dialogue", [False, True])
async def test_investigation_revision_current_spoken_output(translated, provider, replace_dialogue):
    if replace_dialogue:
        selected, replacement = BLOCK, BLOCK.replace(SPOKEN.split(": ")[1], "Run!")
    else:
        selected, replacement = "a cyclist waits.", "a cyclist pauses."
    before = translated.model_dump()
    result = await revise(provider, translated, PROMPT, selected, replacement)
    assert result["validation"]["valid"] is not replace_dialogue
    assert result["originalValidation"]["valid"]
    assert (("dialogue_changed", "ERROR") in findings(result["validation"])) is replace_dialogue
    assert provider.constructed == len(provider.calls) == 1
    user = provider.calls[0][-1]["content"].split("REVISION REQUEST", 1)[0]
    assert SPOKEN in user and SOURCE not in user
    assert translated.model_dump() == before


@pytest.mark.asyncio
@pytest.mark.parametrize("candidate", ["unchanged", "preserved", "substituted"])
async def test_investigation_repair_current_spoken_output(translated, provider, candidate):
    original = PROMPT if candidate == "unchanged" else BROKEN
    provider.response = PROMPT if candidate != "substituted" else PROMPT.replace(SPOKEN.split(": ")[1], "Run!")
    before = translated.model_dump()
    result = await routes.repair(repair_request(translated, original))
    assert result.repair_status == {"unchanged": "unchanged", "preserved": "repaired", "substituted": "unresolved"}[candidate]
    assert result.prompt == (PROMPT if candidate == "preserved" else original)
    expected_calls = int(candidate != "unchanged")
    assert provider.constructed == len(provider.calls) == expected_calls
    if expected_calls:
        user = provider.calls[0][-1]["content"].split("STRUCTURAL FAILURES", 1)[0]
        assert SPOKEN in user and SOURCE not in user
    assert translated.model_dump() == before


@pytest.mark.asyncio
async def test_investigation_local_identity_repair(translated, workspace_factory, image_asset_factory, provider):
    workspace = identity_workspace(workspace_factory, image_asset_factory).model_copy(update={
        "dialogue": translated.dialogue, "dialogue_language": translated.dialogue_language,
        "dialogue_resolution": translated.dialogue_resolution})
    prompt = identity_prompt().replace("waves to", f"says {BLOCK} and waves to")
    provider.response = prompt
    result = await routes.repair(repair_request(workspace, prompt))
    assert result.repair_status == "repaired" and result.validation.valid
    assert "<Picture 1>" in result.prompt and "<Picture 2>" in result.prompt
    assert BLOCK in result.prompt
    assert provider.constructed == len(provider.calls) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["user_edited", "missing", "stale", "stale_fingerprint", "as_written", "empty"])
async def test_authority_compatibility(workspace_factory, provider, status):
    edited = "Kent: \u6025\u3044\u3067\uff01"
    stale = "Kent: \u53e4\u3044\u8a00\u8449"
    sources = {
        "user_edited": (SOURCE, "ja", {**resolution(spoken=edited, status="user_edited"),
                                       "sourceFingerprint": "f" * 64}, edited.split(": ")[1], "Japanese"),
        "missing": (SOURCE, "ja", None, SPOKEN.split(": ")[1], "Japanese"),
        "stale": (SOURCE, "ja", resolution(source="Kent: Old!", spoken=stale), SPOKEN.split(": ")[1], "Japanese"),
        "stale_fingerprint": (SOURCE, "ja", {**resolution(spoken=stale), "sourceFingerprint": "f" * 64},
                              SPOKEN.split(": ")[1], "Japanese"),
        "as_written": (SOURCE, "as_written", None, "Run!", "English"),
        "empty": ("", "ja", None, "", "Japanese"),
    }
    source, language, resolved, speech, tag = sources[status]
    workspace = workspace_factory(dialogue=source, dialogueLanguage=language, dialogueResolution=resolved)
    before = workspace.model_dump(mode="json", by_alias=True)
    prompt = base_dialogue(f"<d>[{tag}] {speech}</d>") if speech else base_dialogue()
    unavailable = status in {"missing", "stale", "stale_fingerprint"}
    expected = ("spoken_output_unavailable", "WARNING")
    revision = await revise(provider, workspace, prompt, "a cyclist waits.", "a cyclist pauses.")
    assert revision["originalValidation"]["valid"] and revision["validation"]["valid"]
    assert (expected in findings(revision["originalValidation"])) is unavailable
    assert (expected in findings(revision["validation"])) is unavailable
    user = provider.calls[0][-1]["content"].split("REVISION REQUEST", 1)[0]
    system = provider.calls[0][0]["content"]
    assert (SOURCE in user) is (status == "as_written")
    assert stale not in user
    assert (edited in user) is (status == "user_edited")
    assert (SPOKEN in user) is False
    if unavailable:
        assert "Do not translate" in system and "Preserve the existing spoken payloads" in system
        assert "[Japanese]" in system
        assert "EXACT RESOLVED SPOKEN OUTPUT" not in user
        assert "resolved Exact Dialogue field is authoritative" not in system
    else:
        assert "missing or stale" not in system
    provider.response = prompt
    unchanged = await routes.repair(repair_request(workspace, prompt))
    assert unchanged.repair_status == "unchanged" and unchanged.validation.valid
    assert (expected in findings(unchanged.validation.model_dump())) is unavailable
    assert provider.constructed == len(provider.calls) == 1
    broken = prompt.split("\n\nnon_diegetic_music:")[0]
    repaired = await routes.repair(repair_request(workspace, broken))
    assert repaired.repair_status == "repaired" and repaired.prompt == prompt
    assert repaired.validation.valid
    assert (expected in findings(repaired.validation.model_dump())) is unavailable
    assert provider.constructed == len(provider.calls) == 2
    user = provider.calls[-1][-1]["content"].split("STRUCTURAL FAILURES", 1)[0]
    assert (SOURCE in user) is (status == "as_written")
    assert stale not in user and SPOKEN not in user
    assert (edited in user) is (status == "user_edited")
    if unavailable:
        assert "EXACT RESOLVED SPOKEN OUTPUT" not in user
        assert "Preserve the existing spoken payloads" in provider.calls[-1][0]["content"]
        assert "spoken_output_unavailable" not in provider.calls[-1][-1]["content"]
    if status == "user_edited":
        block = f"<d>[Japanese] {speech}</d>"
        for invalid_text in ("Run!", SPOKEN.split(": ")[1]):
            changed = block.replace(speech, invalid_text)
            revision = await revise(provider, workspace, prompt, block, changed)
            assert ("dialogue_changed", "ERROR") in findings(revision["validation"])
            provider.response = prompt.replace(block, changed)
            rejected = await routes.repair(repair_request(workspace, broken))
            assert rejected.repair_status == "unresolved" and rejected.prompt == broken
        assert provider.constructed == len(provider.calls) == 6
    assert workspace.model_dump(mode="json", by_alias=True) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["missing", "stale"])
async def test_unavailable_keeps_language_and_identity_checks(workspace_factory, image_asset_factory, provider, status):
    workspace = identity_workspace(workspace_factory, image_asset_factory).model_copy(update={
        "dialogue": SOURCE, "dialogue_language": DialogueLanguage.JA,
        "dialogue_resolution": (None if status == "missing" else
                                workspace_factory(dialogue=SOURCE, dialogueLanguage="ja",
                                                  dialogueResolution=resolution(source="Old")).dialogue_resolution)})
    original = identity_prompt("the woman in <Picture 1>", "the man in <Picture 2>").replace(
        "waves to", f"says {BLOCK} and waves to")
    incorrect = original.replace("[Japanese]", "[English]").replace("in <Picture 1>", "at the station")
    revision = await revise(provider, workspace, incorrect, "waves", "gestures")
    expected = {("spoken_output_unavailable", "WARNING"), ("identity_reference_missing", "ERROR"),
                ("dialogue_language_tag_mismatch", "ERROR")}
    assert expected <= findings(revision["originalValidation"])
    assert expected <= findings(revision["validation"])
    assert ("dialogue_changed", "ERROR") not in findings(revision["validation"])
    # Local identity fix can clear all remaining structural issues without a model.
    identity_only = incorrect.replace("[English]", "[Japanese]")
    fixed = await routes.repair(repair_request(workspace, identity_only))
    assert fixed.repair_status == "repaired" and fixed.validation.valid
    assert "<Picture 1>" in fixed.prompt and BLOCK in fixed.prompt
    assert findings(fixed.validation.model_dump()) == {("spoken_output_unavailable", "WARNING")}
    assert provider.constructed == len(provider.calls) == 1
    # With an actual tag error, model-assisted Repair remains available.
    provider.response = original
    fixed = await routes.repair(repair_request(workspace, incorrect))
    assert fixed.repair_status == "repaired" and fixed.validation.valid
    assert BLOCK in fixed.prompt and provider.constructed == len(provider.calls) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["current", "missing", "stale"])
@pytest.mark.parametrize("mutation", ["preserve", "replace", "remove", "duplicate", "reorder", "remove_repeat", "punctuation"])
async def test_structural_repair_protects_ordered_literal_speech(workspace_factory, provider, status, mutation):
    first = "\u9003\u3052\u3066\uff01"
    second = '[literal] "Wait..." \u2026'
    spoken = f"Kent: {first}\nKent: {second}\nKent: {first}"
    source = "Kent: Run!\nKent: Wait.\nKent: Run!"
    resolved = resolution(source, spoken) if status == "current" else (
        None if status == "missing" else resolution("Kent: Old.", "Kent: Old translation."))
    workspace = workspace_factory(dialogue=source, dialogueLanguage="ja", dialogueResolution=resolved)
    blocks = [f"<d>[Japanese] {payload}</d>" for payload in (first, second, first)]
    prompt = base_dialogue(*blocks)
    broken = prompt.split("\n\nnon_diegetic_music:")[0]
    candidates = {
        "preserve": blocks, "replace": [blocks[0], "<d>[Japanese] Other words.</d>", blocks[2]],
        "remove": [blocks[0], blocks[2]], "duplicate": [*blocks, blocks[2]],
        "reorder": [blocks[1], blocks[0], blocks[2]], "remove_repeat": blocks[:2],
        "punctuation": [blocks[0], blocks[1].replace('"', '').replace("...", "."), blocks[2]],
    }
    provider.response = base_dialogue(*candidates[mutation])
    result = await routes.repair(repair_request(workspace, broken))
    assert provider.constructed == len(provider.calls) == 1
    if mutation == "preserve":
        assert result.repair_status == "repaired" and result.validation.valid
        assert result.prompt == provider.response
    else:
        assert result.repair_status == "unresolved" and result.prompt == broken
        assert "spoken payloads" in result.warnings[0]
        assert ("missing_section", "ERROR") in findings(result.validation.model_dump())


@pytest.mark.asyncio
@pytest.mark.parametrize(("original_block", "corrected_block", "status", "accepted"), [
    ("<d>\u9003\u3052\u3066\uff01</d>", BLOCK, "current", True),
    ("<d>[English] \u9003\u3052\u3066\uff01</d>", BLOCK, "current", True),
    ("<d>[NotALanguage] \u9003\u3052\u3066\uff01</d>", BLOCK, "current", True),
    ("<d>  [Japanese]   \u9003\u3052\u3066\uff01  </d>", BLOCK, "current", True),
    ("\u9003\u3052\u3066\uff01", BLOCK, "current", True),
    ("<d>[English] \u9003\u3052\u3066\uff01</d>", BLOCK, "missing", True),
    ("<d>[NotALanguage] \u9003\u3052\u3066\uff01</d>", BLOCK, "missing", False),
    ("<d>[literal] \u9003\u3052\u3066\uff01</d>",
     "<d>[Japanese] [literal] \u9003\u3052\u3066\uff01</d>", "missing", True),
    ("<d>[Japanese] \u9003\u3052\u3066\uff01", BLOCK, "current", False),
    ("<d>[Japanese] \u9003\u3052\u3066\uff01", BLOCK, "missing", False),
    ("<d>[Japanese] \u9003\u3052\u3066\uff01", "", "missing", False),
    ("<d><d>[Japanese] \u9003\u3052\u3066\uff01</d></d>", BLOCK, "current", False),
    ("<d>[Japanese] \u9003\u3052\u3066\uff01</d", BLOCK, "missing", False),
])
async def test_structural_dialogue_markup_can_change_only_when_payload_is_clear(
    workspace_factory, provider, original_block, corrected_block, status, accepted,
):
    workspace = workspace_factory(dialogue=SOURCE, dialogueLanguage="ja",
                                  dialogueResolution=resolution() if status == "current" else None)
    original = base_dialogue(original_block).split("\n\nnon_diegetic_music:")[0]
    provider.response = base_dialogue(corrected_block)
    result = await routes.repair(repair_request(workspace, original))
    assert provider.constructed == len(provider.calls) == 1
    assert result.repair_status == ("repaired" if accepted else "unresolved")
    assert result.prompt == (provider.response if accepted else original)
    if accepted:
        assert result.validation.valid
    else:
        assert "spoken payloads" in result.warnings[0] or "dialogue boundaries" in result.warnings[0]


@pytest.mark.asyncio
async def test_local_repair_cannot_remove_speech_in_identity_record(workspace_factory, image_asset_factory, provider):
    workspace = identity_workspace(workspace_factory, image_asset_factory)
    original = identity_prompt().replace("summary:", f"<Picture 1> is identity-only. {BLOCK}\n\nsummary:")
    result = await routes.repair(repair_request(workspace, original))
    assert result.repair_status == "unresolved" and result.prompt == original
    assert "spoken payloads" in result.warnings[0]
    assert provider.constructed == len(provider.calls) == 0


@pytest.mark.asyncio
async def test_structural_repair_retains_unrelated_preexisting_shot_count(translated, provider):
    workspace = translated.model_copy(update={"shots": 3})
    provider.response = PROMPT
    result = await routes.repair(repair_request(workspace, BROKEN))
    assert result.repair_status == "repaired" and result.prompt == PROMPT
    assert not result.validation.valid
    assert findings(result.validation.model_dump()) == {("shot_count", "ERROR")}
    assert provider.constructed == len(provider.calls) == 1


# Saved and routed requests exercise the real HTTP handlers (including canonical
# narrative resolution and StreamingResponse), with only provider I/O replaced.
def edit_body(workspace, **values):
    return {"workspace": workspace.model_dump(mode="json", by_alias=True),
            "llm": {"baseUrl": "http://never.test/v1", "model": "offline", "supportsVision": False},
            **values}


def http_revision(client, provider, body, original, selected, replacement):
    provider.response = replacement
    start = original.index(selected)
    response = client.post("/api/revise-stream", json={**body, "outputIndex": 0,
        "instruction": "Adjust the visual action.", "selection": {
            "fullPrompt": original, "beforeSelection": original[:start], "selectedText": selected,
            "afterSelection": original[start + len(selected):]}})
    assert response.status_code == 200, response.text
    events = [decode_event(raw) for raw in response.text.strip().split("\n\n")]
    assert [event for event, _ in events][-2:] == ["complete", "done"], events
    return next(data for event, data in events if event == "complete")


def http_repair(client, provider, body, original, candidate):
    provider.response = candidate
    response = client.post("/api/repair", json={**body, "prompt": original})
    assert response.status_code == 200, response.text
    return response.json()


@pytest.fixture
def route_client(monkeypatch, provider):
    from functools import partial
    import httpx

    def forbidden(*_, **__):
        pytest.fail("No live provider or renderer HTTP is permitted")

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", forbidden)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", forbidden)
    # The stream's factory parameter is bound at import time; supply the
    # deterministic factory without replacing any resolution/assembly/validation.
    monkeypatch.setattr(routes, "stream_revision_events",
                        partial(routes.stream_revision_events, client_factory=provider.factory))
    with TestClient(app) as client:
        yield client


@pytest.mark.parametrize("path", ["story", "one_shot"])
@pytest.mark.parametrize("status", ["current", "user_edited", "missing", "stale"])
def test_saved_authoring_authority(tmp_path, monkeypatch, workspace_factory, provider, route_client, path, status):
    from miniconstruct.project_store import ProjectStore

    monkeypatch.setenv("MINICONSTRUCT_PROJECTS_ROOT", str(tmp_path / "projects"))
    store = ProjectStore()
    first = store.create_project(workspace_factory(dialogue="Other generation"), dialogue_language=DialogueLanguage.JA)
    saved_spoken = SPOKEN if status != "user_edited" else "Kent: \u6025\u3044\u3067\uff01"
    saved_resolution = (resolution() if status == "current" else
        {**resolution(spoken=saved_spoken, status="user_edited"), "sourceFingerprint": "f" * 64}
        if status == "user_edited" else None if status == "missing" else resolution("Old source", "Old resolution"))
    second = store.create_generation(first.project_id, workspace=workspace_factory(
        dialogue=SOURCE, dialogueLanguage="ja", dialogueResolution=saved_resolution))
    second = store.save_project(second.project_id, second.workspace, planning={"scenePlan": "Kent calls to a friend."})
    store.activate_generation(first.project_id, first.active_generation_id)
    before = store.read_generation(second.project_id, second.active_generation_id).workspace
    project_before = store.load_project(first.project_id)
    # One-shot must retain live source/resolution but use saved Sequence language.
    live_source = "Kent: Hide!"
    live_spoken = "Kent: \u96a0\u308c\u3066\uff01"
    live_resolution = (resolution(live_source, live_spoken) if status == "current" else
        {**resolution(live_source, live_spoken, status="user_edited"), "sourceFingerprint": "e" * 64}
        if status == "user_edited" else None if status == "missing" else resolution("Old live source", "Old resolution"))
    live = before.model_copy(update={"dialogue": live_source, "dialogue_language": DialogueLanguage.AS_WRITTEN,
        "dialogue_resolution": (workspace_factory(dialogue=live_source, dialogueLanguage="ja",
                            dialogueResolution=live_resolution).dialogue_resolution)})
    body = edit_body(live, filesystemProjectId=second.project_id, generationId=second.active_generation_id,
                     authoringPath=path)
    expected_spoken = saved_spoken if path == "story" else live_spoken
    prompt = PROMPT.replace(SPOKEN.split(": ")[1], expected_spoken.split(": ")[1])
    broken = prompt.split("\n\nnon_diegetic_music:")[0]
    revision = http_revision(route_client, provider, body, prompt, "a cyclist waits.", "a cyclist pauses.")
    assert revision["originalValidation"]["valid"] and revision["validation"]["valid"]
    unavailable = status in {"missing", "stale"}
    assert (("spoken_output_unavailable", "WARNING") in findings(revision["validation"])) is unavailable
    assert revision["authoringPath"] == path
    context = provider.calls[-1][-1]["content"].split("REVISION REQUEST", 1)[0]
    assert ("Kent calls to a friend." in context) is (path == "story")
    assert (expected_spoken in context) is not unavailable
    assert SOURCE not in context and live_source not in context and "Old resolution" not in context
    assert "Other generation" not in context
    repaired = http_repair(route_client, provider, body, broken, prompt)
    assert repaired["repairStatus"] == "repaired" and repaired["validation"]["valid"]
    assert (("spoken_output_unavailable", "WARNING") in findings(repaired["validation"])) is unavailable
    context = provider.calls[-1][-1]["content"].split("STRUCTURAL FAILURES", 1)[0]
    assert (expected_spoken in context) is not unavailable
    assert SOURCE not in context and live_source not in context and "Old resolution" not in context
    assert repaired["sourceFingerprint"] == revision["sourceFingerprint"]
    assert provider.constructed == len(provider.calls) == 2
    assert store.read_generation(second.project_id, second.active_generation_id).workspace == before
    assert store.load_project(first.project_id) == project_before


def test_execution_routing_keeps_technical_labels_and_spoken_authority(workspace_factory, image_asset_factory, provider, route_client):
    from miniconstruct.models.api import GenerationRequest
    from test_validator import valid_ref_prompt

    assets = [image_asset_factory("identity", order=12), image_asset_factory("env", role="environment", order=4),
              {"id": "unused", "kind": "video", "role": "general_video", "filename": "unused.mp4", "mimeType": "video/mp4"},
              {"id": "clip", "kind": "video", "role": "general_video", "filename": "clip.mp4", "mimeType": "video/mp4", "order": 1},
              {"id": "voice", "kind": "audio", "role": "general_audio", "filename": "voice.wav", "mimeType": "audio/wav"}]
    workspace = workspace_factory(mode="Ref2VA", assets=assets, dialogue=SOURCE,
                                  dialogueLanguage="ja", dialogueResolution=resolution())
    routing = {"assets": {"unused": {"useFrames": False}, "clip": {"useEmbeddedAudio": True}, "voice": {"useAudio": False}}}
    body = edit_body(workspace, executionRouting=routing)
    compiled = GenerationRequest.model_validate(body).prompt_workspace
    prompt = valid_ref_prompt().replace("<Picture 1>", "<Picture 2>").replace("[English] Ready?", BLOCK[3:-4]).replace(
        "[reference generation]", "[reference generation + audio reference]").replace(
        "Station ambience.", "Station ambience guided by <Audio 1> and <Video 1>.")
    expected = validate_workspace_prompt(prompt, workspace_for_h3(compiled)).model_dump()
    assert expected["valid"]
    revision = http_revision(route_client, provider, body, prompt, "The target uses live action.", "The target uses cinematic live action.")
    assert revision["originalValidation"] == expected and revision["validation"]["valid"]
    assert {r["label"] for r in revision["referenceMap"]} == {"Picture 1", "Picture 2", "Audio 1", "Video 1"}
    assert SPOKEN in provider.calls[-1][-1]["content"] and SOURCE not in provider.calls[-1][-1]["content"]
    wrong = prompt.replace("<Picture 2>", "<Picture 1>").replace("<Video 1>", "<Video 2>").replace("<Audio 1>", "<Audio 2>")
    broken = wrong.split("\n\nnon_diegetic_music:")[0]
    repaired = http_repair(route_client, provider, body, broken, prompt)
    assert repaired["repairStatus"] == "repaired" and repaired["validation"] == expected
    assert repaired["referenceMap"] == revision["referenceMap"]
    assert provider.constructed == len(provider.calls) == 2
    revision = http_revision(route_client, provider, body, wrong, "The target uses live action.", "The target uses cinematic live action.")
    assert {("identity_reference_missing", "ERROR"), ("dangling_asset", "ERROR")} <= findings(revision["validation"])
    assert ("dialogue_changed", "ERROR") not in findings(revision["validation"])
    assert provider.constructed == len(provider.calls) == 3


@pytest.mark.asyncio
async def test_materialized_handoff_keeps_dialogue_and_provenance(handoff_env, monkeypatch, image_asset_factory, provider, route_client):
    from miniconstruct.generation import resolve_narrative_request
    from miniconstruct.models.api import GenerationRequest
    from miniconstruct.models.workspace import SubjectRecord
    from test_validator import valid_ref_prompt

    store, _, project, *_ = handoff_env
    monkeypatch.setenv("MINICONSTRUCT_PROJECTS_ROOT", str(store.root))
    assets = [*project.workspace.assets, image_asset_factory("identity", order=8)]
    store.sync_reference_assets(project.project_id, project.active_generation_id,
        [asset.model_dump(mode="json", by_alias=True) for asset in assets],
        [SubjectRecord(id="subject-1", number=1)], store.load_project(project.project_id).project_fingerprint)
    saved = store.read_generation(project.project_id, project.active_generation_id)
    raw = saved.workspace.model_dump(mode="json", by_alias=True)
    raw.update(dialogue=SOURCE, dialogueLanguage="ja", dialogueResolution=resolution())
    from miniconstruct.models.workspace import Workspace
    project = store.save_project(project.project_id, Workspace.model_validate(raw),
                                 dialogue_language=DialogueLanguage.JA, planning={"scenePlan": "Kent calls out."})
    before = store.read_generation(project.project_id, project.active_generation_id).workspace
    body = edit_body(before, filesystemProjectId=project.project_id, generationId=project.active_generation_id,
                     authoringPath="story")
    compiled = resolve_narrative_request(GenerationRequest.model_validate(body), store).prompt_workspace
    prompt = valid_ref_prompt().replace("<Picture 1>", "<Picture 2>").replace(
        "[reference generation]", "[reference generation + keyframe completion]").replace("[English] Ready?", BLOCK[3:-4])
    expected = validate_workspace_prompt(prompt, workspace_for_h3(compiled)).model_dump()
    assert expected["valid"], expected
    revision = http_revision(route_client, provider, body, prompt, "The target uses live action.", "The target uses cinematic live action.")
    assert revision["originalValidation"] == expected and revision["validation"]["valid"]
    assert {r["label"] for r in revision["referenceMap"]} == {"Picture 1", "Picture 2", "Picture 3"}
    assert SPOKEN in provider.calls[-1][-1]["content"] and SOURCE not in provider.calls[-1][-1]["content"]
    broken = prompt.replace("<Picture 2>", "<Picture 1>")
    repaired = http_repair(route_client, provider, body, broken, prompt)
    assert repaired["repairStatus"] == "repaired" and repaired["validation"] == expected
    assert repaired["referenceMap"] == revision["referenceMap"]
    assert provider.constructed == len(provider.calls) == 1  # Local identity fix.
    assert store.read_generation(project.project_id, project.active_generation_id).workspace == before


def test_native_i2va_dialogue_projection(native_env, workspace_factory, image_asset_factory, provider, route_client):
    from miniconstruct.generation import resolve_narrative_request
    from miniconstruct.models.api import GenerationRequest
    from test_picture_free_i2va import initial, successor, successor_draft

    store, config, _ = native_env
    # All native setup transport in these existing fixtures is mocked.
    first, _, _ = initial(native_env, workspace_factory, image_asset_factory)
    profile = config.save("profiles", successor_draft())
    second = successor(native_env, first, workspace_factory, profile)
    translated = workspace_factory(dialogue=SOURCE, dialogueLanguage="ja", dialogueResolution=resolution())
    saved = store.save_project(second.project_id, second.workspace.model_copy(update={
        "dialogue": translated.dialogue, "dialogue_resolution": translated.dialogue_resolution}),
        dialogue_language=DialogueLanguage.JA)
    before = store.read_generation(saved.project_id, saved.active_generation_id).workspace
    body = edit_body(before, filesystemProjectId=saved.project_id, generationId=saved.active_generation_id,
                     authoringPath="story")
    compiled = resolve_narrative_request(GenerationRequest.model_validate(body), store).prompt_workspace
    assert compiled._native_i2va and not compiled.assets
    expected = validate_workspace_prompt(PROMPT, workspace_for_h3(compiled)).model_dump()
    assert expected["valid"]
    revision = http_revision(route_client, provider, body, PROMPT, "a cyclist waits.", "a cyclist pauses.")
    assert revision["originalValidation"] == expected and revision["validation"]["valid"]
    assert not revision["referenceMap"]
    assert SPOKEN in provider.calls[-1][-1]["content"] and SOURCE not in provider.calls[-1][-1]["content"]
    repaired = http_repair(route_client, provider, body, BROKEN, PROMPT)
    assert repaired["repairStatus"] == "repaired" and repaired["validation"] == expected
    assert not repaired["referenceMap"]
    assert provider.constructed == len(provider.calls) == 2
    invalid = PROMPT.replace("a cyclist waits.", "a cyclist waits beside <Picture 1>.")
    revision = http_revision(route_client, provider, body, invalid, "a cyclist waits", "a cyclist stops")
    assert {("native_i2va_media", "ERROR"), ("dangling_asset", "ERROR")} <= findings(revision["validation"])
    assert provider.constructed == len(provider.calls) == 3
    assert store.read_generation(saved.project_id, saved.active_generation_id).workspace == before


def test_live_one_shot_reference_authority_is_preserved(tmp_path, monkeypatch, workspace_factory,
                                                        image_asset_factory, provider, route_client):
    from miniconstruct.project_store import ProjectStore
    from test_validator import valid_ref_prompt

    monkeypatch.setenv("MINICONSTRUCT_PROJECTS_ROOT", str(tmp_path / "projects"))
    store = ProjectStore()
    saved = store.create_project(workspace_factory(mode="Ref2VA", assets=[image_asset_factory()],
        dialogue=SOURCE, dialogueLanguage="ja", dialogueResolution=resolution()), dialogue_language=DialogueLanguage.JA)
    body = edit_body(saved.workspace, filesystemProjectId=saved.project_id, generationId=saved.active_generation_id)
    prompt = valid_ref_prompt().replace("[English] Ready?", BLOCK[3:-4])
    live = deepcopy(body)
    live["workspace"]["durationSeconds"] = 6
    live["workspace"]["shots"] = 2
    revision = http_revision(route_client, provider, live, prompt, "The target uses live action.", "The target uses cinematic live action.")
    assert findings(revision["validation"]) == {("shot_count", "ERROR")}
    assert "6-second" in provider.calls[-1][0]["content"]
    mismatched = deepcopy(body)
    mismatched["workspace"]["assets"][0]["filename"] = "different.png"
    response = route_client.post("/api/repair", json={**mismatched, "prompt": prompt})
    assert response.status_code == 400 and "Reference Assets differ from saved authority" in response.text
    selected = "The target uses live action."
    start = prompt.index(selected)
    response = route_client.post("/api/revise-stream", json={**mismatched, "outputIndex": 0,
        "instruction": "Change style.", "selection": {"fullPrompt": prompt, "beforeSelection": prompt[:start],
        "selectedText": selected, "afterSelection": prompt[start + len(selected):]}})
    assert response.status_code == 400 and "Reference Assets differ from saved authority" in response.text
    assert provider.constructed == len(provider.calls) == 1
    assert store.load_project(saved.project_id) == saved


@pytest.mark.parametrize(("dialogue", "unwrapped", "wrapped", "safe"), [
    ("Kent: Please Run!\nKent: Run!", "Please Run!",
     "<d>[English] Please Run!</d> <d>[English] Run!</d>", False),
    ("Kent: Run\nKent: Run away!", "Run away!",
     "<d>[English] Run</d> <d>[English] Run away!</d>", False),
    ("Kent: Please Run!\nKent: Run!", "Please Run! Then Run!",
     "<d>[English] Please Run!</d> Then <d>[English] Run!</d>", False),
    ("Kent: Left!\nKent: Right!", "Left! Then Right!",
     "<d>[English] Left!</d> Then <d>[English] Right!</d>", True),
    ("Kent: Run!\nKent: Run!", "Run! Then Run!",
     "<d>[English] Run!</d> Then <d>[English] Run!</d>", True),
    ("Kent: Run!\nKent: Run!", "Run!",
     "<d>[English] Run!</d> <d>[English] Run!</d>", False),
    ('Kent: [literal] "Wait..." \u2026', '[literal] "Wait..." \u2026',
     '<d>[English] [literal] "Wait..." \u2026</d>', True),
    ("Kent: Run!", "Run!\u2026", "<d>[English] Run!</d>\u2026", False),
    ("Kent: Run!", "Run!...", "<d>[English] Run!</d>...", False),
    ("Kent: a a\nKent: a a", "a a a",
     "<d>[English] a a</d> <d>[English] a a</d>", False),
])
def test_overlap_recovery_requires_unambiguous_distinct_spans(workspace_factory, dialogue, unwrapped, wrapped, safe):
    from miniconstruct.h3.repair import _spoken_occurrences, repair_spoken_payload_error

    workspace = workspace_factory(dialogue=dialogue)
    original = base_dialogue(f"Kent says {unwrapped}")
    candidate = base_dialogue(f"Kent says {wrapped}")
    error = repair_spoken_payload_error(original, candidate, workspace)
    assert (error is None) is safe
    if safe:
        assert _spoken_occurrences(original, workspace) == _spoken_occurrences(candidate, workspace)
    else:
        assert error and ("dialogue boundaries" in error or "spoken payloads" in error)


@pytest.mark.asyncio
async def test_overlap_recovery_route_rejects_new_utterance(workspace_factory, provider):
    from miniconstruct.h3.repair import _spoken_occurrences

    workspace = workspace_factory(dialogue="Kent: Please Run!\nKent: Run!")
    original = base_dialogue("Kent says Please Run!").split("\n\nnon_diegetic_music:")[0]
    candidate = base_dialogue("Kent says <d>[English] Please Run!</d> <d>[English] Run!</d>")
    assert _spoken_occurrences(candidate, workspace) == ["Please Run!", "Run!"]
    provider.response = candidate
    result = await routes.repair(repair_request(workspace, original))
    assert result.repair_status == "unresolved"
    assert result.prompt == original
    assert "dialogue boundaries" in result.warnings[0] and "manually" in result.warnings[0]
    assert provider.constructed == len(provider.calls) == 1


def test_overlap_recovery_cannot_use_masked_dialogue_as_whitespace(workspace_factory):
    from miniconstruct.h3.repair import _spoken_occurrences, repair_spoken_payload_error

    block = "<d>[English] Hi!</d>"
    literal = "A " + " " * len(block) + " B"
    workspace = workspace_factory(dialogue=f"Kent: {literal}")
    original = base_dialogue(f"Kent says A {block} B")
    candidate = base_dialogue(f"Kent says {block} <d>[English] {literal}</d>")
    assert _spoken_occurrences(original, workspace) is None
    assert "dialogue boundaries" in repair_spoken_payload_error(original, candidate, workspace)
