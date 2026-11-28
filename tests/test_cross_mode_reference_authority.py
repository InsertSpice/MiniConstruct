"""Offline reference authority checks across saved and live authoring modes."""
import pytest

from miniconstruct.generation import resolve_narrative_request
from miniconstruct.models.api import GenerationRequest
from miniconstruct.models.workspace import AssetKind, H3Mode
from miniconstruct.project_store import ProjectStore, AssetPayloadError
from test_media_persistence import asset, media_bytes
from test_reference_authority import picture
from test_story_h3_authoring_paths import LLM


def request(project, workspace, path="one_shot"):
    return GenerationRequest(workspace=workspace, llm=LLM, filesystemProjectId=project.project_id,
                             generationId=project.active_generation_id, authoringPath=path)


def resolve(store, project, workspace, path="one_shot"):
    return resolve_narrative_request(request(project, workspace, path), store)


@pytest.mark.parametrize("case", ["unchanged", "metadata", "content", "inactive", "synchronized"])
def test_live_mode_media_authority(tmp_path, workspace_factory, case):
    store = ProjectStore(tmp_path)
    video, audio = asset(store, "video"), asset(store, "audio")
    project = store.create_project(workspace_factory(mode="T2VA", assets=[video, audio]))
    current = store.read_generation(project.project_id, project.active_generation_id).workspace
    live = current.model_copy(deep=True)
    live.mode = H3Mode.REF2VA if case != "inactive" else H3Mode.T2VA
    live.creative_request = "Unsaved authoring is allowed"
    if case in {"metadata", "inactive", "synchronized"}:
        live.assets[0].notes = "Changed reference"
    if case == "content":
        replacement = asset(store, "video", media_bytes("video") + b"different")
        live.assets[0].media_payload = replacement.media_payload
    if case == "synchronized":
        store.sync_reference_assets(project.project_id, project.active_generation_id,
            [a.model_dump(mode="json", by_alias=True) for a in live.assets], live.subjects, project.project_fingerprint)
    if case in {"metadata", "content"}:
        with pytest.raises(AssetPayloadError, match="Reference Assets differ from saved authority"):
            resolve(store, project, live)
    else:
        result = resolve(store, project, live)
        assert result.workspace.creative_request == "Unsaved authoring is allowed"
        assert result.workspace.mode == live.mode


@pytest.mark.parametrize("case", ["first_frame", "picture_content", "ordering", "subject", "same_match", "same_metadata"])
def test_picture_authority(tmp_path, workspace_factory, case):
    store = ProjectStore(tmp_path)
    first, _ = picture("red", "first")
    second, _ = picture("blue", "second")
    second.order = 1
    if case == "first_frame":
        first.role = "first_frame_anchor"
        second.role = "first_frame_anchor"
        assets = [first]
        saved_mode, live_mode = "T2VA", "I2VA"
    else:
        assets = [first, second]
        saved_mode = live_mode = "Ref2VA" if case.startswith("same") else "T2VA"
        if not case.startswith("same"):
            live_mode = "Ref2VA"
    project = store.create_project(workspace_factory(mode=saved_mode, assets=assets))
    live = store.read_generation(project.project_id, project.active_generation_id).workspace.model_copy(deep=True)
    live.mode = H3Mode(live_mode)
    if case == "first_frame":
        live.assets = [second]
    elif case == "picture_content":
        live.assets[0].image = picture("green", "first")[0].image
    elif case == "ordering":
        live.assets[0].order, live.assets[1].order = 2, 0
    elif case == "subject":
        live.subjects[0].number = 2
    elif case == "same_metadata":
        live.assets[0].notes = "Changed"
    if case == "same_match":
        assert resolve(store, project, live).workspace.mode == "Ref2VA"
    else:
        with pytest.raises(AssetPayloadError, match="Reference Assets differ from saved authority"):
            resolve(store, project, live)


def test_story_uses_saved_mode_and_workspace(tmp_path, workspace_factory):
    store = ProjectStore(tmp_path)
    project = store.create_project(workspace_factory(creativeRequest="Saved"))
    store.save_project(project.project_id, project.workspace, planning={"scenePlan": "A cyclist crosses."})
    live = project.workspace.model_copy(update={"mode": H3Mode.REF2VA, "creative_request": "Unsaved"})
    result = resolve(store, project, live, "story")
    assert result.workspace.mode == "T2VA"
    assert result.workspace.creative_request == "Saved"


def test_i2va_to_ref2va_rejects_changed_active_media(tmp_path, workspace_factory):
    store = ProjectStore(tmp_path)
    frame = picture("red", "frame")[0]
    frame.role = "first_frame_anchor"
    video = asset(store, "video")
    project = store.create_project(workspace_factory(mode="I2VA", assets=[frame, video]))
    live = store.read_generation(project.project_id, project.active_generation_id).workspace.model_copy(deep=True)
    live.mode = H3Mode.REF2VA
    live.assets[1].notes = "changed"
    with pytest.raises(AssetPayloadError, match="Reference Assets differ from saved authority"):
        resolve(store, project, live)


@pytest.mark.parametrize("kind", ["video", "audio", "picture"])
def test_empty_canonical_assets_reject_new_active_references(tmp_path, workspace_factory, kind):
    store = ProjectStore(tmp_path)
    project = store.create_project(workspace_factory(mode="T2VA", assets=[]))
    live = store.read_generation(project.project_id, project.active_generation_id).workspace.model_copy(deep=True)
    live.mode = H3Mode.REF2VA
    if kind == "picture":
        image = picture("green", "new frame")[0]
        image.role = "first_frame_anchor"
        live.assets = [image]
    else:
        live.assets = [asset(store, kind)]
    with pytest.raises(AssetPayloadError, match="Reference Assets differ from saved authority"):
        resolve(store, project, live)


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["generation", "revision", "repair", "instructions"])
@pytest.mark.parametrize("changed", [False, True])
async def test_authoring_entry_points_share_reference_authority(tmp_path, monkeypatch, workspace_factory, operation, changed):
    from fastapi import HTTPException
    from miniconstruct.api import routes
    from test_revision import revision_request
    from test_repair import repair_request
    from test_validator import valid_ref_prompt

    monkeypatch.setattr(routes, "OpenAICompatibleClient", lambda _: pytest.fail("provider constructed"))
    monkeypatch.setenv("MINICONSTRUCT_PROJECTS_ROOT", str(tmp_path / "projects"))
    store = ProjectStore()
    image = picture("red", "first")[0]
    project = store.create_project(workspace_factory(mode="T2VA", assets=[image]))
    live = store.read_generation(project.project_id, project.active_generation_id).workspace.model_copy(deep=True)
    live.mode = H3Mode.REF2VA
    if changed:
        live.assets[0].notes = "unsynchronized"
    identifiers = {"filesystem_project_id": project.project_id, "generation_id": project.active_generation_id}
    if operation in {"generation", "instructions"}:
        req = request(project, live)
    elif operation == "revision":
        req = revision_request(live).model_copy(update=identifiers)
    else:
        req = repair_request(live, valid_ref_prompt()).model_copy(update=identifiers)

    async def invoke():
        if operation == "instructions":
            return await routes.assemble(req)
        if operation == "generation":
            stream = routes.stream_generation_events(req)
        elif operation == "revision":
            stream = routes.stream_revision_events(req)
        else:
            return await routes.repair(req)
        try:
            return await anext(stream)
        finally:
            await stream.aclose()

    if changed:
        with pytest.raises(HTTPException, match="Reference Assets differ from saved authority"):
            await invoke()
    else:
        result = await invoke()
        if operation in {"generation", "revision"}:
            assert result.startswith("event: start\ndata: {")
            assert '"warnings"' in result or '"variation"' in result
        elif operation == "instructions":
            assert result["instructions"]
            assert result["manifest"]
        else:
            assert result.repair_status in {"unchanged", "repaired"}
            assert result.validation is not None
