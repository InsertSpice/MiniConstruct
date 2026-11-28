"""Provider-free H3 validation and Instructions route contracts."""
import pytest
from fastapi.testclient import TestClient

from miniconstruct.api import routes
from miniconstruct.app import app
from miniconstruct.dialogue_language import dialogue_fingerprint, workspace_for_h3
from miniconstruct.h3.validator import validate_prompt, validate_workspace_prompt
from miniconstruct.models.workspace import DialogueLanguage, H3Mode
from miniconstruct.project_store import ProjectStore
from test_validator import VALID_BASE, valid_ref_prompt


LLM = {"modelId": "offline", "endpoint": {
    "id": "offline", "displayName": "Offline", "baseUrl": "http://never.test/v1"}}
SOURCE = "Kent: Run!"
SPOKEN = "Kent: Nigete!"


def resolution(source=SOURCE, spoken=SPOKEN, status="current"):
    return {"sourceText": source, "resolvedText": spoken, "targetLanguage": "ja",
            "status": status, "sourceFingerprint": dialogue_fingerprint(source, DialogueLanguage.JA)}


def base_dialogue(*blocks):
    return VALID_BASE.replace("a cyclist waits.", "a cyclist waits. " + " ".join(blocks))


def findings(body):
    return {(f["code"], f["severity"]) for f in body["findings"]}


def audit(client, prompt, **values):
    response = client.post("/api/validate", json={
        "prompt": prompt, "mode": "T2VA", "durationSeconds": 8, **values})
    assert response.status_code == 200, response.text
    return response.json()


def test_aud006_format_audit_and_generation_reject_wrong_language(workspace_factory):
    workspace = workspace_factory(dialogue=SOURCE, dialogueLanguage="ja", dialogueResolution=resolution())
    prompt = base_dialogue("<d>[English] Nigete!</d>")
    generated = validate_workspace_prompt(prompt, workspace_for_h3(workspace))
    with TestClient(app) as client:
        audited = audit(client, prompt, dialogue=SOURCE, dialogueLanguage="ja", dialogueResolution=resolution())
    expected = ("dialogue_language_tag_mismatch", "ERROR")
    assert expected in findings(generated.model_dump()) and not generated.valid
    assert expected in findings(audited) and not audited["valid"]


def test_aud006_format_audit_and_generation_reject_missing_identity(tmp_path, monkeypatch,
                                                                 workspace_factory, image_asset_factory):
    monkeypatch.setenv("MINICONSTRUCT_PROJECTS_ROOT", str(tmp_path / "projects"))
    saved = ProjectStore().create_project(workspace_factory(mode="Ref2VA", assets=[image_asset_factory()]))
    prompt = valid_ref_prompt().replace("the woman in <Picture 1>", "a woman")
    generated = validate_workspace_prompt(prompt, workspace_for_h3(saved.workspace))
    expected = ("identity_reference_missing", "ERROR")
    assert expected in findings(generated.model_dump()) and not generated.valid
    with TestClient(app) as client:
        audited = audit(client, prompt, filesystemProjectId=saved.project_id,
                        generationId=saved.active_generation_id, authoringPath="story")
    assert expected in findings(audited) and not audited["valid"]


@pytest.mark.parametrize(("dialogue", "blocks"), [
    ("Kent: Run!\nSubject 2: Run!", ["<d>[English] Run!</d>"]),
    ("Kent: Run!\nSubject 2: Hide!", ["<d>[English] Hide!</d>", "<d>[English] Run!</d>"]),
])
def test_aud014_exact_dialogue_requires_distinct_ordered_occurrences(dialogue, blocks):
    result = validate_prompt(base_dialogue(*blocks), H3Mode.T2VA, 8, dialogue=dialogue)
    assert ("dialogue_changed", "ERROR") in findings(result.model_dump())
    assert not result.valid


@pytest.mark.parametrize("spoken_output", [None, resolution(source="Kent: Old source.")])
def test_aud015_unresolved_preview_returns_safe_conflict_without_resolver(monkeypatch, spoken_output):
    calls = []

    async def resolve(*args):
        calls.append(args)

    monkeypatch.setattr(routes, "resolve_dialogue", resolve)
    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.post("/api/assemble", json={"workspace": {"creativeRequest": "Run.",
            "dialogue": SOURCE, "dialogueLanguage": "ja", "dialogueResolution": spoken_output}, "llm": LLM})
    assert not calls
    assert response.status_code == 409, response.text
    assert response.json() == {"detail": "Translate or refresh Spoken Output before generating an H3 prompt."}


def asset_json(assets):
    return [asset.model_dump(mode="json", by_alias=True) for asset in assets]


def test_aud006_unsaved_and_saved_one_shot_use_live_technical_inputs(
    tmp_path, monkeypatch, workspace_factory, image_asset_factory,
):
    monkeypatch.setenv("MINICONSTRUCT_PROJECTS_ROOT", str(tmp_path / "projects"))
    store = ProjectStore()
    saved = store.create_project(workspace_factory(durationSeconds=4, shots=2,
        dialogue=SOURCE, dialogueResolution=resolution()), dialogue_language=DialogueLanguage.JA)
    portrait = image_asset_factory("portrait", order=9)
    environment = image_asset_factory("env", role="environment", order=3)
    subjects = [{"id": "subject-1", "number": 7}]
    prompt = valid_ref_prompt().replace("<Subject 1>", "<Subject 7>").replace("<Picture 1>", "<Picture 2>")
    prompt = prompt.replace("[English] Ready?", "[Japanese] Nigete!")
    body = {"mode": "Ref2VA", "durationSeconds": 9, "shots": 1,
            "assets": asset_json([portrait, environment]), "subjects": subjects}
    ids = {"filesystemProjectId": saved.project_id, "generationId": saved.active_generation_id}
    with TestClient(app) as client:
        assert audit(client, prompt, **body)["valid"]
        assert audit(client, prompt, **body, **ids, dialogue="Browser value", dialogueLanguage="en")["valid"]
        wrong = audit(client, prompt.replace("<Picture 2>", "<Picture 1>").replace("[Japanese]", "[English]"),
                      **{**body, "shots": 2}, **ids)
        assert {("identity_reference_missing", "ERROR"), ("dialogue_language_tag_mismatch", "ERROR"),
                ("shot_count", "ERROR")} <= findings(wrong)
        legacy = audit(client, prompt, **{key: value for key, value in body.items() if key != "subjects"})
        assert legacy["valid"]
        assert ("identity_subject_registry_unavailable", "WARNING") in findings(legacy)
        assert not any(code == "identity_reference_missing" for code, _ in findings(legacy))


@pytest.mark.parametrize("legacy", [False, True])
def test_aud006_checks_standalone_identity_entries_even_without_mapping(image_asset_factory, legacy):
    prompt = valid_ref_prompt().replace("summary:", "<Picture 1> is a standalone person.\n\nsummary:")
    prompt = prompt.replace("retention_analysis:", "retention_analysis:\n<Picture 1>: fully_preserved - identity.")
    body = {"mode": "Ref2VA", "assets": asset_json([image_asset_factory()])}
    if not legacy:
        body["subjects"] = [{"id": "subject-1", "number": 1}]
    with TestClient(app) as client:
        result = audit(client, prompt, **body)
        assert {("identity_picture_definition", "ERROR"), ("identity_picture_retention", "ERROR")} <= findings(result)
        literal = valid_ref_prompt().replace("identity is retained.",
            'says <d>[English] Read this:\n<Picture 1> is a phrase.</d>.')
        clean = audit(client, literal, **body)
        assert clean["valid"], clean
        # In a base mode the same inactive Picture does not create provenance checks.
        assert audit(client, VALID_BASE, assets=body["assets"])["valid"]


@pytest.mark.parametrize("status", ["current", "user_edited", "stale", "missing", "as_written"])
def test_aud006_spoken_output_never_calls_provider_or_hides_other_errors(monkeypatch, image_asset_factory, status):
    def forbidden(*_, **__):
        pytest.fail("Format Audit must not resolve dialogue or construct a provider")
    monkeypatch.setattr(routes, "resolve_dialogue", forbidden)
    monkeypatch.setattr("miniconstruct.dialogue_language.OpenAICompatibleClient", forbidden)
    language = "as_written" if status == "as_written" else "ja"
    exact_text, tag = ("Run!", "English") if status == "as_written" else ("Nigete!", "Japanese")
    spoken = {"current": resolution(), "user_edited": {**resolution(status="user_edited"),
        "sourceFingerprint": "f" * 64}, "stale": resolution(source="Older"), "missing": None, "as_written": None}[status]
    body = {"mode": "Ref2VA", "assets": asset_json([image_asset_factory()]),
            "subjects": [{"id": "subject-1", "number": 1}], "dialogue": SOURCE,
            "dialogueLanguage": language, "dialogueResolution": spoken}
    prompt = valid_ref_prompt().replace("[English] Ready?", f"[{tag}] {exact_text}")
    with TestClient(app) as client:
        valid = audit(client, prompt, **body)
        assert valid["valid"]
        wrong = prompt.replace(f"[{tag}] {exact_text}", "[English] Something else.")
        wrong = wrong.replace("the woman in <Picture 1>", "a woman") + " <Audio 99>"
        codes = findings(audit(client, wrong, **body))
    assert {("identity_reference_missing", "ERROR"), ("dangling_asset", "ERROR")} <= codes
    unavailable = status in {"stale", "missing"}
    assert (("spoken_output_unavailable", "WARNING") in codes) is unavailable
    assert (("dialogue_changed", "ERROR") in codes) is not unavailable
    assert (("dialogue_language_tag_mismatch", "ERROR") in codes) is unavailable


def test_aud006_saved_story_uses_requested_generation_not_active_or_live(
    tmp_path, monkeypatch, workspace_factory, image_asset_factory,
):
    monkeypatch.setenv("MINICONSTRUCT_PROJECTS_ROOT", str(tmp_path / "projects"))
    store = ProjectStore()
    first = store.create_project(workspace_factory(durationSeconds=4, shots=2), dialogue_language=DialogueLanguage.JA)
    second = store.create_generation(first.project_id, workspace=workspace_factory(
        mode="Ref2VA", durationSeconds=9, shots=1, assets=[image_asset_factory()],
        subjects=[{"id": "subject-1", "number": 1}], dialogue=SOURCE, dialogueResolution=resolution()))
    store.save_project(second.project_id, second.workspace, planning={"scenePlan": "Kent calls out."})
    store.activate_generation(first.project_id, first.active_generation_id)
    ids = {"filesystemProjectId": first.project_id, "generationId": second.active_generation_id, "authoringPath": "story"}
    prompt = valid_ref_prompt().replace("[English] Ready?", "[Japanese] Nigete!")
    with TestClient(app) as client:
        body = {"mode": "T2VA", "durationSeconds": 4, "shots": 3,
                "assets": [], "subjects": [{"id": "subject-1", "number": 5}],
                "dialogue": "Wrong", "dialogueLanguage": "en", **ids}
        assert audit(client, prompt, **body)["valid"]
        wrong = audit(client, prompt.replace("<Picture 1>", "her reference").replace("[Japanese]", "[English]"), **body)
        assert {("identity_reference_missing", "ERROR"), ("dialogue_language_tag_mismatch", "ERROR")} <= findings(wrong)


@pytest.mark.parametrize(("dialogue", "blocks", "valid"), [
    ("Kent: Run!\nSubject 2: Run!", ["<d>[English] Run!</d>"] * 2, True),
    ("Kent: Run!\nSubject 2: Hide!", ["<d>[English] Run!</d>", "<d>[English] Hide!</d>"], True),
    ("Kent: Run!\nSubject 2: Run!\nKent: Run!", ["<d>[English] Run!</d>"] * 2, False),
    ("Kent: Run!\nSubject 2: Hide!", ["<d>[English] Run!</d>", "<d>[English] Unrelated!</d>"], False),
    ("Kent: Run!\nSubject 2: Run!", ["<d>[English] Run!</d>", "Run!"], False),
    ("Kent: Run!\nSubject 2: Hide!", ["<d>[English] Run!</d>", "<d>Extra untagged line.</d>", "<d>[English] Hide!</d>"], True),
    ('Subject 2: "[Now] I said "wait..."!"',
     ['<d>[English] [Now] I said "wait..."!</d>'], True),
])
def test_aud014_exact_dialogue_validates_occurrences_without_splitting_utterances(dialogue, blocks, valid):
    result = validate_prompt(base_dialogue(*blocks), H3Mode.T2VA, 8, dialogue=dialogue)
    assert result.valid is valid, result
    if not valid:
        assert ("dialogue_changed", "ERROR") in findings(result.model_dump())


@pytest.mark.parametrize(("extra", "code"), [
    ("<d>Run!</d>", "dialogue_language_tag_missing"),
    ("<d>[Klingon] Run!</d>", "dialogue_language_tag_invalid"),
    ("<d>[English] Run!</d>", "dialogue_language_tag_mismatch"),
])
def test_aud014_malformed_repeated_payload_tag_cannot_be_hidden_by_consumption(extra, code):
    right = "<d>[Japanese] Run!</d>"
    prompt = base_dialogue(right, right, extra)
    result = validate_prompt(prompt, H3Mode.T2VA, 8, dialogue="Kent: Run!\nSubject 2: Run!", dialogue_language="ja")
    assert not result.valid
    assert (code, "ERROR") in findings(result.model_dump())
    assert not any(f.code == "dialogue_changed" for f in result.findings)


@pytest.mark.parametrize(("blocks", "valid"), [
    (["Nigete!", "Nigete!", "Kakurete!"], True),
    (["Nigete!", "Kakurete!"], False),
    (["Kakurete!", "Nigete!", "Nigete!"], False),
])
def test_aud014_resolved_dialogue_retains_multiplicity_and_order(workspace_factory, blocks, valid):
    source = "Kent: Run!\nSubject 2: Run!\nKent: Hide!"
    spoken = "Kent: Nigete!\nSubject 2: Nigete!\nKent: Kakurete!"
    workspace = workspace_factory(dialogue=source, dialogueLanguage="ja",
                                  dialogueResolution=resolution(source, spoken))
    prompt = base_dialogue(*(f"<d>[Japanese] {block}</d>" for block in blocks))
    assert validate_workspace_prompt(prompt, workspace_for_h3(workspace)).valid is valid



@pytest.fixture
def preview_without_provider(monkeypatch):
    calls = []
    def forbidden(*_, **__):
        calls.append("provider")
        pytest.fail("Instructions must not construct a provider")
    async def resolve(*_):
        calls.append("resolver")
        pytest.fail("Instructions must not call the resolver")
    monkeypatch.setattr(routes, "resolve_dialogue", resolve)
    monkeypatch.setattr("miniconstruct.dialogue_language.OpenAICompatibleClient", forbidden)
    return calls


@pytest.mark.parametrize(("language", "source", "spoken", "expected"), [
    ("ja", SOURCE, resolution(), SPOKEN),
    ("ja", SOURCE, {**resolution(spoken="Kent: Hayaku!", status="user_edited"), "sourceFingerprint": "f" * 64}, "Kent: Hayaku!"),
    ("as_written", SOURCE, None, SOURCE),
    ("ja", "", None, None),
    ("ja", " \n ", None, None),
])
def test_aud015_inspects_existing_dialogue_without_resolution(preview_without_provider, language, source, spoken, expected):
    body = {"workspace": {"creativeRequest": "Run.", "dialogue": source,
                          "dialogueLanguage": language, "dialogueResolution": spoken}, "llm": LLM}
    with TestClient(app) as client:
        response = client.post("/api/assemble", json=body)
    assert response.status_code == 200, response.text
    data = response.json()
    instructions = data["instructions"]
    if expected is None:
        assert "EXACT RESOLVED SPOKEN OUTPUT" not in instructions
    else:
        assert "EXACT RESOLVED SPOKEN OUTPUT" in instructions and expected in instructions
        if language == "ja":
            assert "DIALOGUE LANGUAGE: Japanese" in instructions and SOURCE not in instructions
    assert "estimatedInputTokens" in data["capacity"]
    assert body["workspace"]["dialogue"] == source
    assert preview_without_provider == []


def test_aud015_preview_capacity_rejection_preserves_safe_preflight(monkeypatch, preview_without_provider):
    monkeypatch.setattr("miniconstruct.context_capacity.estimate_request_tokens", lambda _: (48_000, 0, 16_000))
    body = {"workspace": {"creativeRequest": "Run.", "dialogue": SOURCE,
        "dialogueLanguage": "ja", "dialogueResolution": resolution()}, "llm": {**LLM, "contextWindow": 8192}}
    with TestClient(app) as client:
        response = client.post("/api/assemble", json=body)
    assert response.status_code == 400, response.text
    assert "backend context capacity is too small" in response.json()["detail"]
    assert preview_without_provider == []


def test_aud015_saved_story_and_one_shot_use_their_existing_spoken_authority(
    tmp_path, monkeypatch, workspace_factory, preview_without_provider,
):
    monkeypatch.setenv("MINICONSTRUCT_PROJECTS_ROOT", str(tmp_path / "projects"))
    store = ProjectStore()
    project = store.create_project(workspace_factory(dialogue=SOURCE, dialogueResolution=resolution()),
                                   dialogue_language=DialogueLanguage.JA, story_idea="Kent tries to escape.")
    saved = store.save_project(project.project_id, project.workspace, planning={"scenePlan": "Kent calls to a friend."})
    generation_id = saved.active_generation_id
    before = store.read_generation(saved.project_id, generation_id).workspace
    body = {"filesystemProjectId": saved.project_id, "generationId": generation_id,
            "workspace": {**before.model_dump(mode="json", by_alias=True), "dialogue": "Kent: Hide!"},
            "llm": LLM}
    with TestClient(app) as client:
        story = client.post("/api/assemble", json={**body, "authoringPath": "story"})
        assert story.status_code == 200, story.text
        assert "Kent calls to a friend." in story.json()["instructions"]
        assert SPOKEN in story.json()["instructions"] and "Kent: Hide!" not in story.json()["instructions"]
        stale = client.post("/api/assemble", json={**body, "authoringPath": "one_shot"})
        assert stale.status_code == 409, stale.text
        body["workspace"]["dialogueResolution"] = resolution("Kent: Hide!", "Kent: Kakurete!")
        one_shot = client.post("/api/assemble", json={**body, "authoringPath": "one_shot"})
        assert one_shot.status_code == 200, one_shot.text
        assert "Kent: Kakurete!" in one_shot.json()["instructions"] and SPOKEN not in one_shot.json()["instructions"]
    assert store.read_generation(saved.project_id, generation_id).workspace == before
    assert preview_without_provider == []



def test_aud006_routing_uses_compiled_media_labels_and_identity_picture_order(workspace_factory, image_asset_factory):
    from miniconstruct.models.api import GenerationRequest

    assets = [image_asset_factory("identity", order=12), image_asset_factory("env", role="environment", order=4),
              {"id": "unused", "kind": "video", "role": "general_video", "filename": "unused.mp4", "mimeType": "video/mp4"},
              {"id": "clip", "kind": "video", "role": "general_video", "filename": "clip.mp4", "mimeType": "video/mp4", "order": 1},
              {"id": "voice", "kind": "audio", "role": "general_audio", "filename": "voice.wav", "mimeType": "audio/wav"}]
    workspace = workspace_factory(mode="Ref2VA", assets=assets)
    routing = {"assets": {"unused": {"useFrames": False}, "clip": {"useEmbeddedAudio": True},
                          "voice": {"useAudio": False}}}
    compiled = GenerationRequest(workspace=workspace, llm=LLM, executionRouting=routing).prompt_workspace
    body = {"mode": "Ref2VA", "assets": asset_json(workspace.assets), "subjects": asset_json(workspace.subjects),
            "executionRouting": routing}
    prompt = valid_ref_prompt().replace("<Picture 1>", "<Picture 2>").replace(
        "[reference generation]", "[reference generation + audio reference]").replace(
        "Station ambience.", "Station ambience guided by <Audio 1> and <Video 1>.")
    with TestClient(app) as client:
        assert validate_workspace_prompt(prompt, compiled).valid and audit(client, prompt, **body)["valid"]
        wrong = prompt.replace("<Picture 2>", "<Picture 1>").replace("<Video 1>", "<Video 2>").replace("<Audio 1>", "<Audio 2>")
        actual = audit(client, wrong, **body)
    expected = validate_workspace_prompt(wrong, compiled).model_dump()
    assert not actual["valid"] and not expected["valid"]
    assert {("dangling_asset", "ERROR"), ("identity_reference_missing", "ERROR")} <= findings(actual)
    assert findings(actual) == findings(expected)
