"""AUD-018: isolated temporary browser media ownership, never live Projects."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
import threading
import hashlib
import json
import os
from pathlib import Path
import stat
import sys
import time
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
import httpx

from miniconstruct import temporary_media
from miniconstruct.app import app
from miniconstruct.api.routes import router
from miniconstruct.project_store import AssetPayloadError, ProjectStore
from test_media_persistence import asset, manifest, media_bytes, upload


@pytest.fixture
def store(tmp_path):
    return ProjectStore(tmp_path / "projects")


def stage(store):
    return store.root / ".media-uploads"


def pair(store, receipt):
    token = receipt.upload_id
    return stage(store) / token, stage(store) / f"{token}.json"


def age(*paths):
    old = time.time() - 25 * 60 * 60
    for path in paths:
        os.utime(path, (old, old))


def redirected_directory(link, target, method="native"):
    if method == "native" and os.name == "nt":
        import _winapi
        _winapi.CreateJunction(str(target), str(link))
        assert link.is_junction() and not link.is_symlink()
    else:
        symlink(link, target, directory=True)


def symlink(link, target, *, directory=False):
    try:
        link.symlink_to(target, target_is_directory=directory)
    except OSError as exc:
        if getattr(exc, "winerror", None) == 1314:
            pytest.skip("Windows symbolic-link privilege unavailable; real junction and simulated reparse tests are separate")
        raise


@pytest.mark.parametrize("kind", ["audio", "video"])
def test_upload_receipt_recovers_in_fresh_store(store, kind, workspace_factory):
    a = asset(store, kind)
    staged, metadata = pair(store, a.media_payload)
    expected = media_bytes(kind)
    receipt = {"kind": kind, "mimeType": a.mime_type, "byteLength": len(expected),
               "sha256": hashlib.sha256(expected).hexdigest()}
    assert json.loads(metadata.read_bytes()) == receipt
    assert staged.read_bytes() == expected

    reopened = ProjectStore(store.root)
    result = reopened.create_project(workspace_factory(mode="Ref2VA", assets=[a]))
    entry = manifest(reopened, result)["sequence"]["generations"][0]["assetFiles"][0]
    canonical = reopened.root / f"project-{result.project_id}" / entry["path"]
    assert canonical.read_bytes() == expected
    assert (entry["contentSha256"], entry["byteLength"], entry["mimeType"]) == (
        receipt["sha256"], receipt["byteLength"], receipt["mimeType"])
    assert result.workspace.assets[0].media_payload.upload_id is None


def test_expiry_requires_both_old_entries_and_a_valid_content_pair(store):
    expired = pair(store, upload(store, "audio"))
    fresh_receipt = upload(store, "video")
    fresh = pair(store, fresh_receipt)
    one_fresh = pair(store, upload(store, "audio"))
    malformed = pair(store, upload(store, "audio"))
    size_mismatch = pair(store, upload(store, "audio"))
    same_size_corruption = pair(store, upload(store, "audio"))
    metadata_orphan = pair(store, upload(store, "audio"))
    orphan, orphan_record = pair(store, upload(store, "audio"))
    orphan_record.unlink()
    metadata_orphan[0].unlink()
    malformed[1].write_bytes(b"{broken")
    size_mismatch[0].write_bytes(b"shorter")
    same_size_corruption[0].write_bytes(b"x" * same_size_corruption[0].stat().st_size)
    unrelated = stage(store) / "unrelated.txt"
    unrelated.write_bytes(b"not an upload")
    invalid_token = stage(store) / ("G" * 32)
    invalid_token.write_bytes(expired[0].read_bytes())
    invalid_metadata = invalid_token.with_suffix(".json")
    invalid_metadata.write_bytes(expired[1].read_bytes())
    unpublished_record = stage(store) / f".{expired[1].name}.{'b' * 32}.tmp"
    unpublished_record.write_bytes(expired[1].read_bytes())
    old_preserved = (orphan, metadata_orphan[1], unrelated, invalid_token, invalid_metadata, unpublished_record,
                     *malformed, *size_mismatch, *same_size_corruption, one_fresh[0])
    age(*expired, *old_preserved)
    contents = {p: p.read_bytes() for p in (*old_preserved, one_fresh[1], *fresh)}

    upload(store, "audio")

    assert not any(p.exists() for p in expired)
    assert {p: p.read_bytes() for p in contents} == contents
    reopened = ProjectStore(store.root)
    source = reopened._media_source_identity(fresh_receipt, "video", "video/mp4")
    with source.open() as stream:
        assert stream.read() == media_bytes("video")


@pytest.mark.parametrize("method", ["native", "symlink"], ids=["junction-or-posix-symlink", "explicit-symlink"])
def test_redirected_stage_rejects_upload_expiry_and_recovery(store, tmp_path, monkeypatch, method):
    receipt = upload(store, "audio")
    outside = tmp_path / "unrelated"
    stage(store).rename(outside)
    sentinel = outside / "old-user-file"
    sentinel.write_bytes(b"untouched")
    age(*outside.iterdir())
    redirected_directory(stage(store), outside, method)
    contents = {p.name: p.read_bytes() for p in outside.iterdir()}

    with pytest.raises(AssetPayloadError, match="staging directory unavailable or unsafe"):
        upload(store, "audio")
    with pytest.raises(AssetPayloadError, match="upload unavailable"):
        store._media_source_identity(receipt, "audio", "audio/wav")
    monkeypatch.setenv("MINICONSTRUCT_PROJECTS_ROOT", str(store.root))
    with TestClient(app) as client:
        result = client.post("/api/media/audio", content=b"original bytes", headers={"content-type": "audio/wav"})
    assert result.status_code == 400
    assert result.json() == {"detail": "Media staging directory unavailable or unsafe."}
    assert {p.name: p.read_bytes() for p in outside.iterdir()} == contents


@pytest.mark.parametrize("entry", ["payload", "metadata"])
@pytest.mark.parametrize("mode", ["directory", "junction-or-directory-link", "hardlink", "file-symlink", "reparse-metadata"])
def test_unsafe_entries_not_read_or_expired(store, tmp_path, monkeypatch, entry, mode):
    receipt = upload(store, "audio")
    payload, metadata = pair(store, receipt)
    suspect, other = (payload, metadata) if entry == "payload" else (metadata, payload)
    contents = suspect.read_bytes()
    age(payload, metadata)
    target = tmp_path / "unrelated"
    if mode == "reparse-metadata":
        patch_reparse(monkeypatch, suspect)
    elif mode == "hardlink":
        os.link(suspect, target)
    else:
        suspect.unlink()
        if mode == "directory":
            suspect.mkdir()
        elif mode == "junction-or-directory-link":
            target.mkdir()
            (target / "sentinel").write_bytes(contents)
            redirected_directory(suspect, target)
        else:
            target.write_bytes(contents)
            age(target)
            symlink(suspect, target)

    with pytest.raises(AssetPayloadError, match="upload unavailable"):
        store._media_source_identity(receipt, "audio", "audio/wav")
    upload(store, "video")
    assert other.exists()
    assert suspect.exists()
    if mode == "file-symlink":
        assert suspect.is_symlink() and target.read_bytes() == contents
    elif mode == "junction-or-directory-link":
        assert (target / "sentinel").read_bytes() == contents
    elif mode == "hardlink":
        assert suspect.stat().st_nlink == 2 and target.read_bytes() == contents


def patch_reparse(monkeypatch, target):
    """Simulate reparse metadata on an otherwise ordinary path, not an OS redirect."""
    original = Path.lstat

    def lstat(path):
        info = original(path)
        if path != target:
            return info
        fields = {name: getattr(info, name) for name in dir(info) if name.startswith("st_")}
        fields["st_file_attributes"] = fields.get("st_file_attributes", 0) | stat.FILE_ATTRIBUTE_REPARSE_POINT
        return SimpleNamespace(**fields)

    monkeypatch.setattr(Path, "lstat", lstat)


@pytest.mark.parametrize("condition", ["missing", "file", "permission", "reparse-metadata", "scan-error"])
def test_invalid_upload_directory_is_bounded(store, monkeypatch, condition):
    receipt = upload(store, "audio")
    directory = stage(store)
    if condition in {"missing", "file"}:
        directory.rename(directory.with_name("original"))
        if condition == "file":
            directory.write_bytes(b"unrelated file")
    elif condition == "permission":
        orig = Path.lstat

        def deny(path):
            if path == directory:
                raise PermissionError("injected inability to read directory metadata")
            return orig(path)

        monkeypatch.setattr(Path, "lstat", deny)
    elif condition == "scan-error":
        orig = Path.iterdir

        def deny(path):
            if path == directory:
                raise OSError("injected scan failure")
            return orig(path)

        monkeypatch.setattr(Path, "iterdir", deny)
    else:
        patch_reparse(monkeypatch, directory)

    if condition != "scan-error":
        with pytest.raises(AssetPayloadError, match="upload unavailable"):
            store._media_source_identity(receipt, "audio", "audio/wav")
    if condition == "missing":
        assert upload(store, "video").upload_id
    else:
        with pytest.raises(AssetPayloadError, match="staging directory unavailable or unsafe"):
            upload(store, "video")
    if condition == "file":
        assert directory.read_bytes() == b"unrelated file"
    elif condition != "missing":
        assert {p.name for p in os.scandir(directory)} == {receipt.upload_id, f"{receipt.upload_id}.json"}


@pytest.mark.parametrize("problem", ["syntax", "duplicate", "oversized", "digest", "length", "kind", "mime", "numeric-type"])
def test_invalid_metadata_cannot_authorize_attachment(store, workspace_factory, problem):
    a = asset(store, "audio")
    _, metadata = pair(store, a.media_payload)
    record = json.loads(metadata.read_bytes())
    if problem == "syntax":
        content = b"{"
    elif problem == "duplicate":
        content = json.dumps(record).replace("{", '{"kind":"audio", ', 1).encode()
    elif problem == "oversized":
        content = b" " * 4097 + metadata.read_bytes()
    else:
        updates = {"digest": {"sha256": "0" * 64}, "length": {"byteLength": record["byteLength"] + 1},
                   "kind": {"kind": "video", "mimeType": "video/mp4"}, "mime": {"mimeType": "audio/mpeg"},
                   "numeric-type": {"byteLength": float(record["byteLength"])}}
        content = json.dumps(record | updates[problem]).encode()
    metadata.write_bytes(content)
    with pytest.raises(AssetPayloadError, match="upload (unavailable|identity mismatch)"):
        store.create_project(workspace_factory(mode="Ref2VA", assets=[a]))
    assert not list(store.root.glob("project-*"))


def test_invalid_token_even_if_model_validation_was_bypassed(store):
    receipt = upload(store, "audio").model_copy(update={"upload_id": "../outside"})
    with pytest.raises(AssetPayloadError, match="Invalid media upload authority"):
        store._media_source_identity(receipt, "audio", "audio/wav")


@pytest.mark.parametrize("destination_exists", [False, True])
def test_same_size_corruption_rejected_at_copy_even_for_existing_destination(store, tmp_path, destination_exists):
    receipt = upload(store, "audio")
    path, _ = pair(store, receipt)
    original = path.read_bytes()
    path.write_bytes(b"x" * len(original))
    source = store._media_source_identity(receipt, "audio", "audio/wav")
    destination = tmp_path / "canonical" / "new.bin"
    if destination_exists:
        destination.parent.mkdir()
        destination.write_bytes(original)
    with pytest.raises(AssetPayloadError, match="content verification failed"):
        store._copy_media(source, destination, digest=receipt.sha256, size=receipt.byte_length)
    if destination_exists:
        assert destination.read_bytes() == original
    else:
        assert not destination.exists()


def test_directory_swap_after_descriptor_check_is_rejected_at_copy(store, tmp_path):
    receipt = upload(store, "audio")
    source = store._media_source_identity(receipt, "audio", "audio/wav")
    directory = stage(store)
    outside = tmp_path / "old-stage"
    directory.rename(outside)
    redirected_directory(directory, outside)
    destination = tmp_path / "canonical" / "new.bin"
    with pytest.raises(AssetPayloadError, match="upload unavailable"):
        store._copy_media(source, destination, digest=receipt.sha256, size=receipt.byte_length)
    assert not destination.exists()
    assert (outside / receipt.upload_id).read_bytes() == media_bytes("audio")


@pytest.mark.skipif(not (os.name == "nt" or sys.platform.startswith("linux")), reason="Windows/Linux resolved handle path")
def test_opened_payload_handle_must_match_expected_path(store, tmp_path, monkeypatch):
    receipt = upload(store, "audio")
    source = store._media_source_identity(receipt, "audio", "audio/wav")
    outside = tmp_path / "sentinel"
    outside.write_bytes(b"ordinary sentinel")
    monkeypatch.setattr(temporary_media, "opened_path", lambda stream: outside)
    destination = tmp_path / "canonical" / "new.bin"
    with pytest.raises(AssetPayloadError, match="upload unavailable"):
        store._copy_media(source, destination, digest=receipt.sha256, size=receipt.byte_length)
    assert not destination.exists()
    assert outside.read_bytes() == b"ordinary sentinel"


@pytest.mark.parametrize("outcome", ["success", "body-failure", "cancellation"])
@pytest.mark.asyncio
async def test_overlapping_uploads_preserve_active_writer_and_clean_only_own_failure(store, monkeypatch, outcome):
    directory = stage(store)
    reached = asyncio.Event()
    finish = asyncio.Event()
    first_chunk = b"a" * 16384

    async def paused():
        yield first_chunk
        reached.set()
        await finish.wait()
        if outcome == "body-failure":
            raise RuntimeError("body disconnected")
        yield b"tail"

    task = asyncio.create_task(store.ingest_media(paused(), "audio", "audio/wav"))
    try:
        await asyncio.wait_for(reached.wait(), timeout=5)
        active, = directory.iterdir()
        metadata = active.with_suffix(".json")
        sentinel = directory / "independent-user-file"
        sentinel.write_bytes(b"unrelated")
        age(sentinel)
        assert active.read_bytes() == first_chunk
        # A synthetic valid pair during an in-flight write tests reservation
        # directly, not just incidental orphan retention or Windows sharing.
        metadata.write_text(json.dumps({"kind": "audio", "mimeType": "audio/wav",
            "sha256": hashlib.sha256(first_chunk).hexdigest(), "byteLength": len(first_chunk)}))
        age(active, metadata)
        original_record = temporary_media.UploadDirectory.record

        def record(self, name, info, limits):
            assert name != metadata.name, "expiry inspected an active upload"
            return original_record(self, name, info, limits)

        monkeypatch.setattr(temporary_media.UploadDirectory, "record", record)

        async def other_body():
            yield b"other upload"

        other = await asyncio.wait_for(ProjectStore(store.root).ingest_media(other_body(), "video", "video/mp4"), timeout=5)
        assert active.exists() and metadata.exists()
        metadata.unlink()  # Remove the synthetic receipt before allowing the owner to publish.
        if outcome == "cancellation":
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            finish.set()
            if outcome == "success":
                receipt = await task
                assert receipt.upload_id == active.name and metadata.exists()
                assert active.read_bytes() == first_chunk + b"tail"
            else:
                with pytest.raises(RuntimeError, match="body disconnected"):
                    await task
        if outcome != "success":
            assert not active.exists() and not metadata.exists()
        assert pair(store, other)[0].read_bytes() == b"other upload"
        assert pair(store, other)[1].exists()
        assert sentinel.read_bytes() == b"unrelated"
    finally:
        if not task.done():
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task


def test_metadata_publication_failure_cleans_payload_and_owned_temp(store, monkeypatch):
    first = upload(store, "audio")
    original_replace = os.replace

    def fail(source, destination):
        if destination.parent == stage(store) and destination.suffix == ".json":
            raise OSError("injected metadata publication failure")
        return original_replace(source, destination)

    monkeypatch.setattr(os, "replace", fail)
    with pytest.raises(AssetPayloadError, match="staging directory unavailable or unsafe"):
        upload(store, "video")
    assert set(stage(store).iterdir()) == set(pair(store, first))


def test_failure_cleanup_does_not_follow_replaced_directory(store, tmp_path, monkeypatch):
    outside, original = tmp_path / "unrelated", tmp_path / "original-stage"
    outside.mkdir()

    def redirect(self, name, content, owned):
        self.path.rename(original)
        token = name.removesuffix(".json")
        (outside / token).write_bytes(b"unrelated payload")
        (outside / name).write_bytes(b"unrelated metadata")
        redirected_directory(self.path, outside)
        raise OSError("injected staging replacement")

    monkeypatch.setattr(temporary_media.UploadDirectory, "publish", redirect)
    with pytest.raises(AssetPayloadError, match="staging directory unavailable or unsafe"):
        upload(store, "audio")
    assert sorted(p.read_bytes() for p in outside.iterdir()) == [b"unrelated metadata", b"unrelated payload"]
    assert [p.read_bytes() for p in original.iterdir()] == [media_bytes("audio")]


def test_configured_root_alias_is_allowed_but_staging_is_not_redirected(tmp_path):
    target = tmp_path / "chosen-location"
    target.mkdir()
    alias = tmp_path / "configured-projects"
    redirected_directory(alias, target)
    store = ProjectStore(alias)
    assert store.root == target.resolve()
    receipt = upload(store, "audio")
    assert (target / ".media-uploads" / receipt.upload_id).read_bytes() == media_bytes("audio")


def test_active_token_is_protected_until_published_receipt_returns(store, monkeypatch):
    original_publish = temporary_media.UploadDirectory.publish
    nested_receipts = []

    def publish(self, name, content, owned):
        original_publish(self, name, content, owned)
        if json.loads(content)["kind"] != "audio":
            return
        paths = (self.path / name.removesuffix(".json"), self.path / name)
        age(*paths)
        # This second ingestion runs in a different thread while the first
        # operation has a complete on-disk pair but has not returned a receipt.
        with ThreadPoolExecutor(max_workers=1) as pool:
            nested = pool.submit(upload, ProjectStore(store.root), "video").result(timeout=5)
        nested_receipts.append(nested)
        assert all(p.exists() for p in paths)

    monkeypatch.setattr(temporary_media.UploadDirectory, "publish", publish)
    receipt = upload(store, "audio")
    assert pair(store, receipt)[0].read_bytes() == media_bytes("audio")
    assert pair(store, nested_receipts[0])[0].read_bytes() == media_bytes("video")
    upload(store, "video")  # Once ownership is released the old pair is eligible.
    assert not any(p.exists() for p in pair(store, receipt))


@pytest.mark.parametrize("collision", ["payload", "metadata"])
def test_exclusive_creation_never_discards_a_preexisting_entry(store, monkeypatch, collision):
    stage(store).mkdir(parents=True)
    token = "a" * 32
    existing = stage(store) / (token if collision == "payload" else f"{token}.json")
    existing.write_bytes(b"preexisting unrelated bytes")
    monkeypatch.setattr(temporary_media.uuid, "uuid4", lambda: SimpleNamespace(hex=token))
    with pytest.raises(AssetPayloadError, match="staging directory unavailable or unsafe"):
        upload(store, "audio")
    assert list(stage(store).iterdir()) == [existing]
    assert existing.read_bytes() == b"preexisting unrelated bytes"
import asyncio
import threading


@pytest.mark.asyncio
async def test_media_route_stays_responsive_during_expiry(store, monkeypatch):
    old = pair(store, await asyncio.to_thread(upload, store, "video"))
    age(*old)
    entered, release = threading.Event(), threading.Event()
    original = temporary_media.UploadDirectory.record

    def paused(self, name, info, limits):
        entered.set()
        assert release.wait(5)
        return original(self, name, info, limits)

    monkeypatch.setattr(temporary_media.UploadDirectory, "record", paused)
    monkeypatch.setattr("miniconstruct.api.routes.ProjectStore", lambda: store)
    app = FastAPI()
    app.include_router(router)
    transport = httpx.ASGITransport(app=app)

    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        upload_task = asyncio.create_task(client.post("/api/media/audio",
            content=b"new audio", headers={"content-type": "audio/wav"}))
        try:
            assert await asyncio.to_thread(entered.wait, 5)
            # Explicit loop heartbeat plus actual independent health request.
            heartbeat = asyncio.Event()
            asyncio.get_running_loop().call_soon(heartbeat.set)
            await asyncio.wait_for(heartbeat.wait(), 1)
            health = await asyncio.wait_for(client.get("/api/health"), 1)
            assert health.status_code == 200
            assert not upload_task.done()
        finally:
            release.set()
        response = await asyncio.wait_for(upload_task, 5)
    assert response.status_code == 200
    assert not any(p.exists() for p in old)
    receipt = response.json()
    token = receipt["uploadId"]
    payload, metadata = pair(store, type("Receipt", (), {"upload_id": token})())
    assert payload.read_bytes() == b"new audio"
    record = json.loads(metadata.read_bytes())
    assert record == {"kind": "audio", "mimeType": "audio/wav",
                      "sha256": hashlib.sha256(b"new audio").hexdigest(), "byteLength": 9}
    assert receipt["sha256"] == record["sha256"] and receipt["byteLength"] == 9
    assert {p.name for p in stage(store).iterdir()} == {token, f"{token}.json"}


@pytest.mark.asyncio
async def test_cancelled_route_waits_for_expiry_worker_then_does_not_upload(store, monkeypatch):
    old = pair(store, await asyncio.to_thread(upload, store, "video"))
    age(*old)
    unrelated = stage(store) / "unrelated"
    unrelated.write_bytes(b"keep")
    age(unrelated)
    entered, release, finished = threading.Event(), threading.Event(), threading.Event()
    original = temporary_media.UploadDirectory.expire
    calls = []

    def paused(self, limits):
        calls.append(1)
        entered.set()
        assert release.wait(5)
        result = original(self, limits)
        finished.set()
        return result

    monkeypatch.setattr(temporary_media.UploadDirectory, "expire", paused)
    monkeypatch.setattr("miniconstruct.api.routes.ProjectStore", lambda: store)
    app = FastAPI()
    app.include_router(router)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        task = asyncio.create_task(client.post("/api/media/audio",
            content=b"must not publish", headers={"content-type": "audio/wav"}))
        try:
            assert await asyncio.to_thread(entered.wait, 5)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        finally:
            release.set()
        assert await asyncio.to_thread(finished.wait, 5)
    assert finished.is_set()
    assert len(calls) == 1
    assert not list(stage(store).glob("[0-9a-f]" * 32))
    assert not any(p.exists() for p in old)
    assert unrelated.read_bytes() == b"keep"
    calls.clear()
    monkeypatch.setattr(temporary_media.UploadDirectory, "expire", original)
    next_receipt = await asyncio.to_thread(upload, store, "audio")
    assert pair(store, next_receipt)[0].read_bytes() == media_bytes("audio")
    assert unrelated.read_bytes() == b"keep"
