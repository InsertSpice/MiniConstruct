from __future__ import annotations

import json
import uuid

import pytest
from fastapi.testclient import TestClient

from miniconstruct.app import app
from miniconstruct.project_store import MalformedProjectError, ProjectStore, StaleProjectSnapshotError


def _manifest_path(root, project_id):
    return root / f"project-{project_id}" / "project.json"


def test_aud008_v10_null_generations_isolated_by_store_and_project_routes(tmp_path, monkeypatch, workspace_factory):
    monkeypatch.setenv("MINICONSTRUCT_PROJECTS_ROOT", str(tmp_path))
    store = ProjectStore(tmp_path)
    healthy = [store.create_project(workspace_factory(projectName=f"Healthy {i}")) for i in range(2)]
    malformed = store.create_project(workspace_factory(projectName="Malformed v10"))
    path = _manifest_path(tmp_path, malformed.project_id)
    raw = json.loads(path.read_text(encoding="utf-8"))
    raw["schemaVersion"] = 10
    raw["sequence"]["generations"] = None
    path.write_text(json.dumps(raw), encoding="utf-8")
    before = path.read_bytes()

    with pytest.raises(MalformedProjectError, match="Malformed project.json"):
        store.load_project(malformed.project_id)
    listed = store.list_projects()
    assert {item.project_id for item in listed} == {item.project_id for item in healthy}
    assert path.read_bytes() == before

    with TestClient(app, raise_server_exceptions=False) as client:
        listing = client.get("/api/projects")
        direct = client.get(f"/api/projects/{malformed.project_id}")
    assert listing.status_code == 200
    assert {item["id"] for item in listing.json()["projects"]} == {item.project_id for item in healthy}
    assert direct.status_code == 400
    assert direct.json()["detail"] == f"Malformed project.json in project-{malformed.project_id}"
    assert path.read_bytes() == before


@pytest.mark.parametrize("version", range(2, 18))
def test_aud008_malformed_generation_collection_is_typed_for_legacy_and_current_versions(
    tmp_path, workspace_factory, version,
):
    store = ProjectStore(tmp_path)
    project = store.create_project(workspace_factory(projectName=f"Malformed v{version}"))
    path = _manifest_path(tmp_path, project.project_id)
    raw = json.loads(path.read_text(encoding="utf-8"))
    raw["schemaVersion"] = version
    raw["sequence"]["generations"] = None
    path.write_text(json.dumps(raw), encoding="utf-8")
    before = path.read_bytes()

    with pytest.raises(MalformedProjectError, match="Malformed project.json"):
        store.load_project(project.project_id)
    assert path.read_bytes() == before


@pytest.mark.parametrize(("collection", "value"), [
    ("generations", [{"not": "a generation"}, None]),
    ("subjects", [None]),
    ("subjects", None),
])
def test_aud008_malformed_collection_elements_are_typed_errors(tmp_path, workspace_factory, collection, value):
    store = ProjectStore(tmp_path)
    project = store.create_project(workspace_factory())
    path = _manifest_path(tmp_path, project.project_id)
    raw = json.loads(path.read_text(encoding="utf-8"))
    raw["sequence"][collection] = value
    path.write_text(json.dumps(raw), encoding="utf-8")
    with pytest.raises(MalformedProjectError, match="Malformed project.json"):
        store.load_project(project.project_id)


@pytest.mark.parametrize("bad_sequence", [None, [], "wrong"])
def test_aud008_non_object_sequence_is_malformed(tmp_path, workspace_factory, bad_sequence):
    store = ProjectStore(tmp_path)
    project = store.create_project(workspace_factory())
    path = _manifest_path(tmp_path, project.project_id)
    raw = json.loads(path.read_text(encoding="utf-8"))
    raw["sequence"] = bad_sequence
    path.write_text(json.dumps(raw), encoding="utf-8")
    with pytest.raises(MalformedProjectError, match="Malformed project.json"):
        store.load_project(project.project_id)


def test_aud008_legacy_subject_profile_is_not_silently_pruned_when_malformed(tmp_path, workspace_factory):
    store = ProjectStore(tmp_path)
    project = store.create_project(workspace_factory())
    path = _manifest_path(tmp_path, project.project_id)
    raw = json.loads(path.read_text(encoding="utf-8"))
    raw["schemaVersion"] = 11
    raw.pop("storyPlanningStyle", None)
    raw["sequence"].pop("dialogueLanguage", None)
    raw["sequence"]["subjects"] = [{
        "id": "alice", "number": 1, "narrativeName": "Alice",
        "narrativeAliases": [], "characterProfile": None,
    }]
    path.write_text(json.dumps(raw), encoding="utf-8")
    with pytest.raises(MalformedProjectError, match="Malformed project.json"):
        store.load_project(project.project_id)


@pytest.mark.parametrize(("version", "mutate"), [
    (10, lambda raw: raw.update(storyCreativeDirection=None)),
    (16, lambda raw: raw.update(storyPlanningStyle=None)),
    (11, lambda raw: raw["sequence"].update(dialogueLanguage=None)),
    (14, lambda raw: raw["sequence"]["generations"][0]["planning"].update(visualHandoff=None)),
    (15, lambda raw: raw["sequence"]["generations"][0]["planning"].update(scenePlan=None)),
    (13, lambda raw: raw["sequence"]["generations"][0].update(takeObservations=None)),
    (12, lambda raw: raw["sequence"]["generations"][0].update(takes=[None])),
    (12, lambda raw: raw["sequence"]["generations"][0].update(selectedTakeId="not-a-uuid")),
])
def test_aud008_legacy_pruned_values_are_validated_before_discard(
    tmp_path, workspace_factory, version, mutate,
):
    store = ProjectStore(tmp_path)
    project = store.create_project(workspace_factory())
    path = _manifest_path(tmp_path, project.project_id)
    raw = json.loads(path.read_text(encoding="utf-8"))
    raw["schemaVersion"] = version
    raw.pop("storyPlanningStyle", None)
    raw["sequence"].pop("dialogueLanguage", None)
    mutate(raw)
    path.write_text(json.dumps(raw), encoding="utf-8")

    with pytest.raises(MalformedProjectError, match="Malformed project.json"):
        store.load_project(project.project_id)


def test_aud008_legacy_generation_pruned_collections_must_be_well_formed(tmp_path, workspace_factory):
    store = ProjectStore(tmp_path)
    project = store.create_project(workspace_factory())
    path = _manifest_path(tmp_path, project.project_id)
    raw = json.loads(path.read_text(encoding="utf-8"))
    raw["schemaVersion"] = 12
    raw.pop("storyPlanningStyle", None)
    raw["sequence"].pop("dialogueLanguage", None)
    raw["sequence"]["generations"][0]["renderSubmissions"] = [None]
    path.write_text(json.dumps(raw), encoding="utf-8")
    with pytest.raises(MalformedProjectError, match="Malformed project.json"):
        store.load_project(project.project_id)


def test_aud024_execution_setup_stale_conflicts_and_legacy_duration_status(tmp_path, monkeypatch, workspace_factory):
    monkeypatch.setenv("MINICONSTRUCT_PROJECTS_ROOT", str(tmp_path / "projects"))
    store = ProjectStore()
    project = store.create_project(workspace_factory(durationSeconds=6))
    generation_id = project.active_generation_id
    setup_url = f"/api/execution/projects/{project.project_id}/generations/{generation_id}/execution-setup"
    duration_url = f"/api/execution/projects/{project.project_id}/generations/{generation_id}/execution-duration"
    setup_body = {
        "durationSeconds": 8, "aspectRatio": "4:3",
        "expectedProjectFingerprint": project.project_fingerprint,
        "expectedProjectEditFingerprint": project.project_edit_fingerprint,
    }
    with TestClient(app) as client:
        success = client.put(setup_url, json=setup_body)
        assert success.status_code == 200
        canonical = _manifest_path(store.root, project.project_id)
        before_stale = canonical.read_bytes()
        stale_project = client.put(setup_url, json={**setup_body, "aspectRatio": "9:16"})
        assert stale_project.status_code == 409
        assert stale_project.json()["detail"] == "Project changed since loading; reload before preparing"
        stale_edit = client.put(setup_url, json={
            **setup_body,
            "expectedProjectFingerprint": "e" * 64,
            "expectedProjectEditFingerprint": "f" * 64,
        })
        assert stale_edit.status_code == 409
        assert canonical.read_bytes() == before_stale
        invalid_ratio = client.put(setup_url, json={**setup_body, "expectedProjectFingerprint": success.json()["projectFingerprint"], "aspectRatio": ""})
        invalid_duration = client.put(setup_url, json={**setup_body, "expectedProjectFingerprint": success.json()["projectFingerprint"], "durationSeconds": 16})
        missing_project = client.put(setup_url.replace(project.project_id, str(uuid.uuid4())), json=setup_body)
        missing_generation = client.put(setup_url.replace(generation_id, str(uuid.uuid4())), json={
            **setup_body, "expectedProjectFingerprint": success.json()["projectFingerprint"],
        })
        stale_duration = client.put(duration_url, json={
            "durationSeconds": 9, "expectedProjectFingerprint": project.project_fingerprint,
        })
    assert invalid_ratio.status_code == 422
    assert invalid_duration.status_code == 422
    assert missing_project.status_code == 404
    assert missing_generation.status_code == 404
    assert stale_duration.status_code == 409


def test_aud024_execution_route_keeps_categorized_stale_conflict_shape(tmp_path, monkeypatch, workspace_factory):
    monkeypatch.setenv("MINICONSTRUCT_PROJECTS_ROOT", str(tmp_path))
    project = ProjectStore().create_project(workspace_factory())
    from miniconstruct.project_store import ProjectStore as StoreClass

    def categorized(*_args, **_kwargs):
        raise StaleProjectSnapshotError("Project changed since loading", category="project_snapshot_stale")

    monkeypatch.setattr(StoreClass, "sync_execution_setup", categorized)
    url = f"/api/execution/projects/{project.project_id}/generations/{project.active_generation_id}/execution-setup"
    response = TestClient(app).put(url, json={
        "durationSeconds": 8, "aspectRatio": "16:9", "expectedProjectFingerprint": "a" * 64,
    })
    assert response.status_code == 409
    assert response.json()["detail"] == {
        "category": "project_snapshot_stale", "message": "Project changed since loading",
    }
