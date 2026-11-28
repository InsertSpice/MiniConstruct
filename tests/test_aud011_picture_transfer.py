from pathlib import Path
from collections import Counter
import pytest
from miniconstruct.project_store import ProjectStore

@pytest.mark.parametrize('count', [1, 8, 32])
def test_shared_picture_reads(tmp_path, workspace_factory, image_asset_factory, monkeypatch, count):
    store = ProjectStore(tmp_path)
    workspace = workspace_factory(assets=[image_asset_factory()])
    source = store.create_project(workspace)
    for _ in range(count - 1):
        store.create_generation(source.project_id, workspace=workspace)
    source_dir = tmp_path / f'project-{source.project_id}'
    reads = Counter()
    writes = Counter()
    original_read = Path.read_bytes
    original_write = store._atomic_write
    def read(path):
        if 'pictures' in path.parts:
            reads['source' if source_dir in path.parents else 'destination'] += 1
        return original_read(path)
    def write(path, payload):
        if 'pictures' in path.parts:
            writes['picture'] += 1
        return original_write(path, payload)
    monkeypatch.setattr(Path, 'read_bytes', read)
    monkeypatch.setattr(store, '_atomic_write', write)
    store.duplicate_project(source.project_id, 'Copy')
    print(f'count={count} reads={dict(reads)} writes={dict(writes)}')
    assert reads == {'source': 1, 'destination': 1}
    assert writes == {'picture': 1}


def test_verified_picture_bytes_are_published(tmp_path, workspace_factory, image_asset_factory, monkeypatch):
    store = ProjectStore(tmp_path)
    source = store.create_project(workspace_factory(assets=[image_asset_factory()]))
    source_dir = tmp_path / f"project-{source.project_id}"
    picture = next((source_dir / "assets" / "pictures").iterdir())
    verified = picture.read_bytes()
    original = store._reference_payload
    def replace_after_verification(directory, entry):
        result = original(directory, entry)
        if directory == source_dir and entry.kind == "image" and result[0] is None:
            picture.write_bytes(b"replacement")
        return result
    monkeypatch.setattr(store, "_reference_payload", replace_after_verification)
    copied = store.duplicate_project(source.project_id, "Copy")
    destination = tmp_path / f"project-{copied.project_id}" / "assets" / "pictures" / picture.name
    assert destination.read_bytes() == verified
    assert picture.read_bytes() == b"replacement"

@pytest.mark.parametrize("copy_mode", ["full", "fresh"])
@pytest.mark.parametrize("active_first", [True, False])
def test_override_shared_picture_reuses_transfer(tmp_path, workspace_factory, image_asset_factory, monkeypatch, copy_mode, active_first):
    store = ProjectStore(tmp_path)
    workspace = workspace_factory(assets=[image_asset_factory()])
    source = store.create_project(workspace)
    first = source.active_generation_id
    source = store.create_generation(source.project_id, workspace=workspace)
    if active_first:
        source = store.activate_generation(source.project_id, first)
    source_dir = tmp_path / f"project-{source.project_id}"
    original = Path.read_bytes
    reads = []
    def read(path):
        if source_dir in path.parents and "pictures" in path.parts:
            reads.append(path)
        return original(path)
    monkeypatch.setattr(Path, "read_bytes", read)
    result = store.duplicate_project(source.project_id, "Copy", active_workspace=source.workspace, copy_mode=copy_mode)
    assert len(reads) == 1
    assert result.workspace.assets[0].image.data_url == source.workspace.assets[0].image.data_url
    assert len(result.sequence.generations) == 2


def test_failed_picture_write_cleans_staging(tmp_path, workspace_factory, image_asset_factory, monkeypatch):
    store = ProjectStore(tmp_path)
    source = store.create_project(workspace_factory(assets=[image_asset_factory()]))
    source_dir = tmp_path / f"project-{source.project_id}"
    manifest_before = (source_dir / "project.json").read_bytes()
    original = store._atomic_write
    def fail(path, payload):
        if "pictures" in path.parts:
            raise OSError("injected Picture write failure")
        return original(path, payload)
    monkeypatch.setattr(store, "_atomic_write", fail)
    with pytest.raises(OSError, match="injected"):
        store.duplicate_project(source.project_id, "Copy")
    assert (source_dir / "project.json").read_bytes() == manifest_before
    assert list(tmp_path.glob("project-*")) == [source_dir]
    assert not list(tmp_path.glob(".project-*.creating"))


def test_second_copy_rechecks_corrupt_source(tmp_path, workspace_factory, image_asset_factory):
    store = ProjectStore(tmp_path)
    source = store.create_project(workspace_factory(assets=[image_asset_factory()]))
    source_dir = tmp_path / f"project-{source.project_id}"
    picture = next((source_dir / "assets" / "pictures").iterdir())
    store.duplicate_project(source.project_id, "First")
    picture.write_bytes(b"corrupt")
    copy = store.duplicate_project(source.project_id, "Second")
    assert copy.workspace.assets[0].payload_availability == "missing"


def test_legacy_picture_path_reused_without_new_digest(tmp_path, workspace_factory, image_asset_factory, monkeypatch):
    import json
    store = ProjectStore(tmp_path)
    workspace = workspace_factory(assets=[image_asset_factory()])
    source = store.create_project(workspace)
    store.create_generation(source.project_id, workspace=workspace)
    directory = tmp_path / f"project-{source.project_id}"
    manifest_path = directory / "project.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    entries = [generation["assetFiles"][0] for generation in manifest["sequence"]["generations"]]
    old = directory / entries[0]["path"]
    legacy = old.with_name("historical.png")
    old.rename(legacy)
    for entry in entries:
        entry["path"] = "assets/pictures/historical.png"
        entry.pop("contentSha256", None)
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    original = Path.read_bytes
    source_reads = []
    def read(path):
        if path == legacy:
            source_reads.append(path)
        return original(path)
    monkeypatch.setattr(Path, "read_bytes", read)
    copy = store.duplicate_project(source.project_id, "Legacy copy")
    assert len(source_reads) == 1
    copied_manifest = json.loads((tmp_path / f"project-{copy.project_id}" / "project.json").read_text(encoding="utf-8"))
    assert all(g["assetFiles"][0]["path"] == "assets/pictures/historical.png" for g in copied_manifest["sequence"]["generations"])
    assert copy.workspace.assets[0].image is not None


def test_destination_collision_aborts_copy(tmp_path, workspace_factory, image_asset_factory, monkeypatch):
    from miniconstruct.project_store import ProjectStoreError
    store = ProjectStore(tmp_path)
    source = store.create_project(workspace_factory(assets=[image_asset_factory()]))
    original = store._reference_payload
    def collision(directory, entry):
        result = original(directory, entry)
        if entry.kind == "image" and result[0] is None and directory.name == f"project-{source.project_id}":
            staging = next(tmp_path.glob(".project-*.creating"))
            target = staging / entry.path
            target.write_bytes(b"collision")
        return result
    monkeypatch.setattr(store, "_reference_payload", collision)
    with pytest.raises(ProjectStoreError, match="different content"):
        store.duplicate_project(source.project_id, "Collision")
    assert not list(tmp_path.glob(".project-*.creating"))
    assert len(list(tmp_path.glob("project-*"))) == 1


def test_conflicting_digest_is_not_deduplicated(tmp_path, workspace_factory, image_asset_factory, monkeypatch):
    import json
    store = ProjectStore(tmp_path)
    workspace = workspace_factory(assets=[image_asset_factory()])
    source = store.create_project(workspace)
    store.create_generation(source.project_id, workspace=workspace)
    directory = tmp_path / f"project-{source.project_id}"
    path = directory / "project.json"
    manifest = json.loads(path.read_text(encoding="utf-8"))
    manifest["sequence"]["generations"][1]["assetFiles"][0]["contentSha256"] = "0" * 64
    path.write_text(json.dumps(manifest), encoding="utf-8")
    original = store._reference_payload
    outcomes = []
    def verify(root, entry):
        result = original(root, entry)
        if root == directory and entry.kind == "image":
            outcomes.append(result[0])
        return result
    monkeypatch.setattr(store, "_reference_payload", verify)
    copy = store.duplicate_project(source.project_id, "Conflicting")
    assert outcomes == [None, "corrupt"]
    assert copy.workspace.assets[0].payload_availability == "corrupt"

@pytest.mark.parametrize("active_first", [True, False])
def test_override_replacement_and_new_picture_preserve_other_generation(tmp_path, workspace_factory, image_asset_factory, active_first):
    from miniconstruct.models.workspace import ImagePayload
    store = ProjectStore(tmp_path)
    original = image_asset_factory("original")
    workspace = workspace_factory(assets=[original])
    source = store.create_project(workspace)
    first = source.active_generation_id
    source = store.create_generation(source.project_id, workspace=workspace)
    if active_first:
        source = store.activate_generation(source.project_id, first)
    replacement = original.model_copy(update={"image": ImagePayload(data_url="data:image/png;base64,Ag==", width=1, height=1)})
    new = image_asset_factory("new").model_copy(update={"image": ImagePayload(data_url="data:image/png;base64,Aw==", width=1, height=1)})
    override = workspace_factory(assets=[replacement, new])
    copy = store.duplicate_project(source.project_id, "Copy", active_workspace=override)
    assert [asset.image.data_url for asset in copy.workspace.assets] == [replacement.image.data_url, new.image.data_url]
    other = next(g.generation_id for g in copy.sequence.generations if g.generation_id != copy.active_generation_id)
    other_copy = store.activate_generation(copy.project_id, other)
    assert other_copy.workspace.assets[0].image.data_url == original.image.data_url
    assert store.load_project(source.project_id).workspace.assets[0].image.data_url == original.image.data_url


def test_source_revision_change_during_copy_aborts_publication(tmp_path, workspace_factory, image_asset_factory, monkeypatch):
    import json
    from miniconstruct.project_store import StaleProjectSnapshotError
    store = ProjectStore(tmp_path)
    source = store.create_project(workspace_factory(assets=[image_asset_factory()]))
    source_dir = tmp_path / f"project-{source.project_id}"
    manifest_path = source_dir / "project.json"
    original = store._reference_payload
    def change_revision(directory, entry):
        result = original(directory, entry)
        if directory == source_dir and entry.kind == "image":
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            manifest["name"] = "Changed during copy"
            manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        return result
    monkeypatch.setattr(store, "_reference_payload", change_revision)
    with pytest.raises(StaleProjectSnapshotError, match="changed during Save As"):
        store.duplicate_project(source.project_id, "Copy", expected_project_fingerprint=source.project_fingerprint)
    assert not list(tmp_path.glob(".project-*.creating"))
    assert len(list(tmp_path.glob("project-*"))) == 1


def test_pending_picture_collision_does_not_overwrite_verified_transfer(tmp_path, workspace_factory, image_asset_factory, monkeypatch):
    from miniconstruct.project_store import ProjectStoreError
    store = ProjectStore(tmp_path)
    workspace = workspace_factory(assets=[image_asset_factory()])
    source = store.create_project(workspace)
    source = store.create_generation(source.project_id, workspace=workspace)
    original = store._externalize_workspace
    def conflicting_pending(directory, *args, **kwargs):
        data, assets, pending, normalized = original(directory, *args, **kwargs)
        pending.append((directory / assets[0].path, b"different pending bytes"))
        return data, assets, pending, normalized
    monkeypatch.setattr(store, "_externalize_workspace", conflicting_pending)
    with pytest.raises(ProjectStoreError, match="different content"):
        store.duplicate_project(source.project_id, "Copy", active_workspace=source.workspace)
    assert not list(tmp_path.glob(".project-*.creating"))
    assert len(list(tmp_path.glob("project-*"))) == 1
