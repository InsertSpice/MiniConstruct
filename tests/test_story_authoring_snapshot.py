"""Interleave real Project commits with the production H3 authority resolver."""
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest

from miniconstruct.generation import resolve_narrative_request, resolve_narrative_request_async
from miniconstruct.h3.builder import assemble_prompt
from miniconstruct.models.api import GenerationRequest
from miniconstruct.models.takes import RendererJobState
from miniconstruct.models.workspace import DialogueLanguage
from miniconstruct.project_store import AssetPayloadError
from miniconstruct.take_store import transaction
from test_h3_subject_identity_policy import LLM, PROFILE, named_project
from test_render_reconciliation import env as renderer_project
from test_visual_handoff import env as handoff_project


def story_request(project):
    return GenerationRequest(workspace=project.workspace, llm=LLM, filesystemProjectId=project.project_id,
                             generationId=project.active_generation_id, authoringPath="story")


def messages(request):
    return assemble_prompt(request.prompt_workspace, True, request.narrative_subjects,
                           request.continuity_context, request.story_context).messages


@pytest.mark.parametrize("asynchronous", [False, True])
async def test_story_save_after_workspace_read(named_project, monkeypatch, asynchronous):
    store, project = named_project

    def save(duration, shots, dialogue, scene, context):
        workspace = project.workspace.model_copy(update={"duration_seconds": duration, "shots": shots,
                                                         "dialogue": dialogue})
        return store.save_project(project.project_id, workspace, planning={"scenePlan": scene, "shotCount": shots},
                                  sequence_context=context)

    old = save(6, 1, "Alice: Wait.", "Alice waits.", "Before the crossing.")
    request = story_request(project)
    before = resolve_narrative_request(request, store)
    original_read = store.read_generation
    read = Event()
    resume = Event()

    def writer():
        assert read.wait(10)
        # Commit immediately when the read is unprotected. If the reader owns
        # the transaction, let it finish capturing before Save acquires the lock.
        lock = transaction()
        acquired = lock.acquire(blocking=False)
        if not acquired:
            resume.set()
        try:
            return save(12, 3, "Bob: Go!", "Bob crosses.", "During the crossing.")
        finally:
            if acquired:
                lock.release()
            resume.set()

    def read_then_race(*args):
        saved = original_read(*args)
        if not read.is_set():
            read.set()
            assert resume.wait(10)
        return saved

    monkeypatch.setattr(store, "read_generation", read_then_race)
    with ThreadPoolExecutor(max_workers=1) as pool:
        commit = pool.submit(writer)
        resolved = (await resolve_narrative_request_async(request, store) if asynchronous
                    else resolve_narrative_request(request, store))
        assert commit.result(timeout=10).workspace.duration_seconds == 12

    current = resolved.story_context["currentGeneration"]
    assert (resolved.workspace.duration_seconds, current["durationSeconds"], current["scenePlan"]) == (6, 6, "Alice waits.")
    assert current["generationId"] == old.active_generation_id
    assert resolved.workspace.shots == current["shotCount"] == 1
    assert resolved.workspace.dialogue == current["dialogue"] == "Alice: Wait."
    assert resolved.continuity_context.sequence_context == resolved.story_context["sequenceContext"] == "Before the crossing."
    assert [s["id"] for s in current["participatingSubjects"]] == [s.id for s in resolved.workspace.subjects]
    assert [s.narrative_name for s in resolved.narrative_subjects] == ["Alice", "Bob"]
    assert resolved.story_context["characterProfiles"][0]["characterProfile"]["personality"] == PROFILE
    assert messages(resolved) == messages(before)


@pytest.mark.parametrize("override", [None, DialogueLanguage.FR])
async def test_sequence_language_save_during_endpoint_extraction(handoff_project, monkeypatch, override):
    store, _, project, *_ = handoff_project
    workspace = project.workspace.model_copy(update={"dialogue": "Wait here."})
    saved = store.save_project(project.project_id, workspace, planning={"scenePlan": "Wait for the train."},
                               dialogue_language=DialogueLanguage.EN)
    request = story_request(saved).model_copy(update={"sequence_dialogue_language": override})
    extract = store._handoff_artifact

    def save_then_extract(*args):
        store.save_project(project.project_id, workspace, dialogue_language=DialogueLanguage.JA)
        return extract(*args)

    monkeypatch.setattr(store, "_handoff_artifact", save_then_extract)
    resolved = await resolve_narrative_request_async(request, store)
    assert resolved._visual_handoff.asset is not None
    assert resolved.workspace.dialogue_language == (override or DialogueLanguage.EN)
    assert resolved.workspace.dialogue == resolved.story_context["currentGeneration"]["dialogue"] == "Wait here."
    assert store.load_project(project.project_id).dialogue_language == DialogueLanguage.JA


@pytest.mark.parametrize("asynchronous", [False, True])
async def test_selected_take_changed_during_auto_endpoint_extraction(handoff_project, monkeypatch, asynchronous):
    store, first, project, *_ = handoff_project
    store.save_project(project.project_id, project.workspace, planning={"scenePlan": "Enter the station."})
    extract = store._handoff_artifact

    def extract_then_deselect(*args):
        artifact = extract(*args)
        store.select_take(project.project_id, first.active_generation_id, None)
        return artifact

    monkeypatch.setattr(store, "_handoff_artifact", extract_then_deselect)
    with pytest.raises(AssetPayloadError, match="source changed during extraction"):
        if asynchronous:
            await resolve_narrative_request_async(story_request(project), store)
        else:
            resolve_narrative_request(story_request(project), store)


def test_unrelated_renderer_poll_keeps_captured_story(renderer_project, monkeypatch):
    store, _, project, submission = renderer_project
    saved = store.save_project(project.project_id, project.workspace, planning={"scenePlan": "Cross the street."})
    request = story_request(saved)
    expected = resolve_narrative_request(request, store)
    handoff = store.visual_handoff

    def poll_before_materializing(*args, **kwargs):
        if kwargs.get("materialize"):
            store.update_render_job(saved.project_id, saved.active_generation_id, submission.id,
                                    RendererJobState(status="running"))
        return handoff(*args, **kwargs)

    monkeypatch.setattr(store, "visual_handoff", poll_before_materializing)
    actual = resolve_narrative_request(request, store)
    assert store.load_project(saved.project_id).project_fingerprint != saved.project_fingerprint
    assert actual.source_fingerprint == expected.source_fingerprint
    assert messages(actual) == messages(expected)


def test_unsaved_browser_authority_depends_on_authoring_path(named_project):
    store, project = named_project
    saved = store.save_project(project.project_id, project.workspace, planning={"scenePlan": "Alice boards the train."})
    browser = saved.workspace.model_copy(update={"creative_request": "Bob leaves the station.", "dialogue": "Goodbye!"})
    raw = story_request(saved).model_copy(update={"workspace": browser})
    story = resolve_narrative_request(raw, store)
    assert story.workspace == saved.workspace
    assert story.story_context["currentGeneration"]["scenePlan"] == "Alice boards the train."
    one_shot = raw.model_copy(update={"authoring_path": "one_shot"})
    resolved = resolve_narrative_request(one_shot, store)
    assert resolved.workspace == browser
    assert resolved.story_context is None
    browser.assets = browser.assets[:1]
    with pytest.raises(AssetPayloadError, match="Reference Assets differ"):
        resolve_narrative_request(one_shot, store)
