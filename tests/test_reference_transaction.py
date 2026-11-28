"""Reference publication and recovery at the real ProjectStore write boundaries."""
import pytest

from miniconstruct.execution_routing import AssetRouting, GenerationRouting, effective_references
from miniconstruct.execution_state import RendererSeedSettings, SavedPromptWrite, SelectionWrite
from miniconstruct.project_store import ProjectStore
from test_reference_authority import picture
from test_validator import valid_ref_prompt


@pytest.fixture
def project(tmp_path, workspace_factory):
    store = ProjectStore(tmp_path)
    asset, _ = picture("red")
    workspace = workspace_factory(mode="Ref2VA", assets=[asset], creativeRequest="Original")
    first = store.create_project(workspace)
    p = first.project_id
    second = store.create_generation(p, workspace=workspace)
    for seed, g in enumerate([first.active_generation_id, second.active_generation_id]):
        store.save_prompt(p, g, SavedPromptWrite(prompt=valid_ref_prompt()))
        store.select_execution_prompt(p, g, SelectionWrite(prompt=valid_ref_prompt(),
            sourceFingerprint=store.execution_snapshot(p, g)[1].current_fingerprint,
            referenceMap=effective_references(workspace)))
        store.set_execution_routing(p, g, GenerationRouting(assets={asset.id: AssetRouting()}))
        store.set_renderer_seed_settings(p, g, RendererSeedSettings(mode="fixed", fixedSeed=seed))
    return store, second, tmp_path / f"project-{p}"


def remove_picture(store, doc, operation):
    if operation == "sync":
        return store.sync_reference_assets(doc.project_id, doc.active_generation_id, [], [], doc.project_fingerprint)
    proposed = doc.workspace.model_copy(update={"assets": [], "creative_request": "Proposed"})
    return store.save_project(doc.project_id, proposed, story_idea="Proposed Story",
                              expected_project_fingerprint=doc.project_fingerprint)


def publish_via_route(store, doc, operation, monkeypatch):
    from fastapi.testclient import TestClient
    from miniconstruct.api import routes
    from miniconstruct.app import app

    monkeypatch.setattr(routes, "ProjectStore", lambda: store)
    path = f"/api/projects/{doc.project_id}"
    body = {"expectedProjectFingerprint": doc.project_fingerprint}
    if operation == "sync":
        path += f"/generations/{doc.active_generation_id}/reference-assets"
        body.update(assets=[], subjects=[])
    else:
        raw = doc.workspace.model_dump(mode="json", by_alias=True)
        body["workspace"] = {**raw, "assets": [], "creativeRequest": "Proposed"}
        body["storyIdea"] = "Proposed Story"
    with TestClient(app, raise_server_exceptions=False) as client:
        return client.put(path, json=body)


@pytest.mark.parametrize("operation", ["sync", "save"])
@pytest.mark.parametrize("asgi", [False, True])
def test_failed_publication_restores_exact_sidecar(project, monkeypatch, operation, asgi):
    store, doc, directory = project
    manifest = directory / "project.json"
    sidecar = directory / "execution-state.json"
    original_manifest = manifest.read_bytes()
    original_sidecar = sidecar.read_bytes() + b"\n"
    sidecar.write_bytes(original_sidecar)
    write = store._atomic_write
    attempts = []

    def fail_manifest(path, data):
        if path == manifest:
            attempts.append(path)
            invalidated = store._read_execution_state(directory)
            assert doc.active_generation_id not in invalidated.selections
            assert invalidated.routing[doc.active_generation_id].assets == {}
            raise OSError("injected publication failure")
        write(path, data)

    monkeypatch.setattr(store, "_atomic_write", fail_manifest)
    if asgi:
        result = publish_via_route(store, doc, operation, monkeypatch)
        assert result.status_code == 500
    else:
        with pytest.raises(OSError, match="injected publication failure"):
            remove_picture(store, doc, operation)
    reopened = ProjectStore(store.root)
    loaded = reopened.load_project(doc.project_id)
    assert attempts == [manifest]
    assert manifest.read_bytes() == original_manifest
    assert loaded.workspace == doc.workspace
    assert reopened.execution_snapshot(doc.project_id, doc.active_generation_id)[1].selected is not None
    assert sidecar.read_bytes() == original_sidecar


@pytest.mark.parametrize("operation", ["sync", "save"])
@pytest.mark.parametrize("asgi", [False, True])
def test_successful_publication(project, operation, monkeypatch, asgi):
    store, doc, directory = project
    expected = store._read_execution_state(directory)
    del expected.selections[doc.active_generation_id]
    expected.routing[doc.active_generation_id].assets.clear()
    if asgi:
        result = publish_via_route(store, doc, operation, monkeypatch)
        assert result.status_code == 200, result.text
        revision = result.json()["projectFingerprint"]
    else:
        result = remove_picture(store, doc, operation)
        revision = result["projectFingerprint"] if operation == "sync" else result.project_fingerprint
    reopened = store.load_project(doc.project_id)
    assert revision == reopened.project_fingerprint != doc.project_fingerprint
    assert reopened.workspace.assets == []
    assert reopened.workspace.creative_request == ("Original" if operation == "sync" else "Proposed")
    assert store._read_execution_state(directory) == expected


@pytest.mark.parametrize("replaced", [False, True])
def test_invalidation_failure_never_publishes_manifest(project, monkeypatch, replaced):
    store, doc, directory = project
    before = (directory / "execution-state.json").read_bytes()
    write = store._atomic_write
    writes = []

    def fail_invalidation(path, data):
        writes.append(path.name)
        if len(writes) == 1:
            if replaced:
                write(path, data)
            raise OSError("injected invalidation failure")
        write(path, data)

    monkeypatch.setattr(store, "_atomic_write", fail_invalidation)
    with pytest.raises(OSError, match="injected invalidation failure"):
        remove_picture(store, doc, "sync")
    assert writes == ["execution-state.json"] * (2 if replaced else 1)
    assert (directory / "execution-state.json").read_bytes() == before
    assert store.load_project(doc.project_id).project_fingerprint == doc.project_fingerprint


@pytest.mark.parametrize("operation", ["sync", "save"])
@pytest.mark.parametrize("failure", ["after_replace", "response"])
def test_failure_after_publication_keeps_invalidation(project, monkeypatch, operation, failure):
    store, doc, directory = project
    publish = store._write_manifest
    committed = False

    def publish_then_fail(*args, **kwargs):
        nonlocal committed
        publish(*args, **kwargs)
        committed = True
        if failure == "after_replace":
            raise OSError("after publication")

    hydrate = store._hydrate_workspace

    def fail_receipt(*args, **kwargs):
        if committed:
            raise OSError("after publication")
        return hydrate(*args, **kwargs)

    monkeypatch.setattr(store, "_write_manifest", publish_then_fail)
    monkeypatch.setattr(store, "_hydrate_workspace", fail_receipt)
    with pytest.raises(OSError, match="after publication"):
        remove_picture(store, doc, operation)
    assert ProjectStore(store.root).load_project(doc.project_id).workspace.assets == []
    state = store._read_execution_state(directory)
    assert doc.active_generation_id not in state.selections
    assert state.routing[doc.active_generation_id].assets == {}


@pytest.mark.parametrize("fault", ["manifest_read", "sidecar_restore", "sidecar_unlink", "none"])
def test_recovery_boundaries(project, monkeypatch, fault):
    from miniconstruct.project_store import ReferenceRecoveryError

    store, doc, directory = project
    sidecar = directory / "execution-state.json"
    absent = fault in {"sidecar_unlink", "none"}
    if absent:
        sidecar.unlink()
    attempted = False
    write = store._atomic_write
    read = store._read_manifest
    unlink = type(sidecar).unlink

    def fail_publication(path, data):
        nonlocal attempted
        if path.name == "project.json":
            assert not attempted
            assert sidecar.is_file()
            attempted = True
            raise OSError("injected publication failure")
        if attempted and fault == "sidecar_restore" and path == sidecar:
            raise PermissionError(str(sidecar))
        write(path, data)

    def read_manifest(*args, **kwargs):
        if attempted and fault == "manifest_read":
            raise PermissionError(str(directory))
        return read(*args, **kwargs)

    def remove(path, *args, **kwargs):
        if attempted and fault == "sidecar_unlink" and path == sidecar:
            raise PermissionError(str(path))
        return unlink(path, *args, **kwargs)

    monkeypatch.setattr(store, "_atomic_write", fail_publication)
    monkeypatch.setattr(store, "_read_manifest", read_manifest)
    monkeypatch.setattr(type(sidecar), "unlink", remove)
    if fault == "none":
        with pytest.raises(OSError, match="injected publication failure"):
            remove_picture(store, doc, "sync")
        assert not sidecar.exists()
    else:
        message = "Could not verify Project publication" if fault == "manifest_read" else "Could not restore execution state"
        with pytest.raises(ReferenceRecoveryError, match=message) as error:
            remove_picture(store, doc, "sync")
        assert str(directory) not in str(error.value)
        assert sidecar.is_file()
        state = store._read_execution_state(directory)
        assert doc.active_generation_id not in state.selections
        if not absent:
            assert state.routing[doc.active_generation_id].assets == {}
    assert attempted
    assert ProjectStore(store.root).load_project(doc.project_id).project_fingerprint == doc.project_fingerprint


def test_ordinary_save_skips_sidecar(project, monkeypatch):
    store, doc, directory = project
    before = (directory / "execution-state.json").read_bytes()
    monkeypatch.setattr(store, "_write_execution_state", lambda *_: pytest.fail("Unexpected sidecar write"))
    result = store.save_project(doc.project_id, doc.workspace, story_idea="Ordinary Save")
    assert result.project_fingerprint != doc.project_fingerprint
    assert (directory / "execution-state.json").read_bytes() == before


@pytest.mark.parametrize("unreadable", [False, True])
def test_invalid_sidecar_stops_before_writes(project, monkeypatch, unreadable):
    from miniconstruct.project_store import MalformedProjectError

    store, doc, directory = project
    sidecar = directory / "execution-state.json"
    if unreadable:
        read = type(sidecar).read_bytes

        def deny_sidecar(path):
            if path == sidecar:
                raise PermissionError(str(path))
            return read(path)

        monkeypatch.setattr(type(sidecar), "read_bytes", deny_sidecar)
    else:
        sidecar.write_bytes(b"invalid")
    monkeypatch.setattr(store, "_atomic_write", lambda *_: pytest.fail("Unexpected metadata write"))
    with pytest.raises(MalformedProjectError, match="execution state could not be read"):
        remove_picture(store, doc, "sync")
    assert store._manifest_fingerprint(store._read_manifest(directory)) == doc.project_fingerprint


@pytest.mark.parametrize("operation", ["sync", "save"])
def test_recovery_preserves_unexpected_sidecar_and_returns_bounded_500(project, monkeypatch, operation):
    from fastapi.testclient import TestClient
    from miniconstruct.app import app
    from miniconstruct.api import routes

    store, doc, directory = project
    write = store._atomic_write
    sidecar = directory / "execution-state.json"
    # Simulate a writer outside the Project lock after invalidation.
    independently_written = None

    def fail_publication(path, data):
        nonlocal independently_written
        if path.name == "project.json":
            independently_written = sidecar.read_bytes() + b"\n"
            write(sidecar, independently_written)
            raise OSError(str(path))
        write(path, data)

    monkeypatch.setattr(routes, "ProjectStore", lambda: store)
    monkeypatch.setattr(store, "_atomic_write", fail_publication)
    url = f"/api/projects/{doc.project_id}"
    body = {"expectedProjectFingerprint": doc.project_fingerprint}
    if operation == "sync":
        url += f"/generations/{doc.active_generation_id}/reference-assets"
        body.update(assets=[], subjects=[])
    else:
        workspace = doc.workspace.model_dump(mode="json", by_alias=True)
        body["workspace"] = {**workspace, "assets": []}
    with TestClient(app) as client:
        result = client.put(url, json=body)
    assert result.status_code == 500
    assert result.json() == {"detail": "Execution state changed during reference recovery"}
    assert sidecar.read_bytes() == independently_written
    assert store.load_project(doc.project_id).project_fingerprint == doc.project_fingerprint
