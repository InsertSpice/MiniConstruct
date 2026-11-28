"""ASGI progress and Project publication under deterministic worker barriers."""
import asyncio
from contextlib import asynccontextmanager
import json
import threading
from uuid import uuid4

import httpx
import pytest

from miniconstruct.api import routes
from miniconstruct.app import app
from miniconstruct.project_store import ProjectStore
from miniconstruct.take_store import transaction


TIMEOUT = 10  # Deadlock guard, not a performance assertion.


@pytest.fixture
def project(tmp_path, monkeypatch, workspace_factory):
    store = ProjectStore(tmp_path)
    saved = store.create_project(workspace_factory())
    monkeypatch.setattr(routes, "ProjectStore", lambda: store)
    return store, saved, f"/api/projects/{saved.project_id}"


def client():
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


def save_body(saved, edit):
    workspace = saved.workspace.model_dump(mode="json", by_alias=True)
    return {"workspace": {**workspace, "creativeRequest": edit},
            "expectedProjectFingerprint": saved.project_fingerprint}


class WorkerSignal:
    def __init__(self):
        self.loop = asyncio.get_running_loop()
        self.loop_thread = threading.get_ident()
        self.event = asyncio.Event()

    def mark(self):
        assert threading.get_ident() != self.loop_thread, "Project work ran on the ASGI thread"
        self.loop.call_soon_threadsafe(self.event.set)

    async def wait(self):
        await asyncio.wait_for(self.event.wait(), TIMEOUT)


@asynccontextmanager
async def held_transaction():
    held, release = WorkerSignal(), threading.Event()

    def hold():
        with transaction():
            held.mark()
            assert release.wait(TIMEOUT), "Test did not release the canonical transaction"

    owner = asyncio.create_task(asyncio.to_thread(hold))
    try:
        await held.wait()
        yield
    finally:
        release.set()
        await asyncio.wait_for(owner, TIMEOUT)


async def assert_responsive(http):
    async def heartbeat():
        for _ in range(3):
            await asyncio.sleep(0)

    health, _ = await asyncio.wait_for(asyncio.gather(http.get("/api/health"), heartbeat()), TIMEOUT)
    assert health.status_code == 200
    assert health.json()["status"] == "ok"


def observe_manifest(monkeypatch, store, before_write=lambda: None):
    write = store._write_manifest
    publications = []

    def observe(directory, manifest, blobs):
        before_write()
        write(directory, manifest, blobs)
        publications.append(store._manifest_fingerprint(manifest))

    monkeypatch.setattr(store, "_write_manifest", observe)
    return publications


async def test_save_waits_off_loop_and_publishes_once(project, monkeypatch):
    store, saved, path = project
    started = WorkerSignal()
    save = store.save_project
    publications = observe_manifest(monkeypatch, store)

    def observed_save(*args, **kwargs):
        started.mark()
        return save(*args, **kwargs)

    monkeypatch.setattr(store, "save_project", observed_save)
    async with client() as http:
        request = None
        try:
            async with held_transaction():
                request = asyncio.create_task(http.put(path, json=save_body(saved, "Single Save")))
                await started.wait()
                await assert_responsive(http)
                assert not request.done()
                assert publications == []
        finally:
            if request is not None:
                result = await asyncio.wait_for(request, TIMEOUT)
        assert result.status_code == 200, result.text
        receipt = result.json()
        loaded = await http.get(path)
    assert loaded.json() == receipt
    assert publications == [receipt["projectFingerprint"]]
    assert receipt["workspace"]["creativeRequest"] == "Single Save"


async def test_competing_saves_keep_canonical_serialization_and_one_receipt(project, monkeypatch):
    store, saved, path = project
    first_writing, second_entered = WorkerSignal(), WorkerSignal()
    release = threading.Event()
    save = store.save_project

    def pause_publication():
        first_writing.mark()
        assert release.wait(TIMEOUT), "Test did not release publication"

    publications = observe_manifest(monkeypatch, store, pause_publication)

    def observed_save(project_id, workspace, **kwargs):
        if workspace.creative_request == "Stale":
            second_entered.mark()
        return save(project_id, workspace, **kwargs)

    monkeypatch.setattr(store, "save_project", observed_save)
    async with client() as http:
        first = asyncio.create_task(http.put(path, json=save_body(saved, "Winner")))
        second = None
        try:
            await first_writing.wait()
            second = asyncio.create_task(http.put(path, json=save_body(saved, "Stale")))
            await second_entered.wait()
            await assert_responsive(http)
            assert not first.done() and not second.done()
            assert publications == []
        finally:
            release.set()
            completed = await asyncio.wait_for(asyncio.gather(
                *(task for task in (first, second) if task is not None)), TIMEOUT)
        winner, stale = completed
        loaded = await http.get(path)
    assert winner.status_code == 200
    assert stale.status_code == 409
    receipt = winner.json()
    assert loaded.json() == receipt
    assert receipt["workspace"]["creativeRequest"] == "Winner"
    assert publications == [receipt["projectFingerprint"]]
    assert receipt["projectFingerprint"] != saved.project_fingerprint
    assert receipt["projectEditFingerprint"] != saved.project_edit_fingerprint
    assert len(receipt["sequence"]["generations"]) == 1


@pytest.mark.parametrize("termination", ["disconnect", "cancel"])
async def test_started_save_survives_loss_of_http_caller(project, monkeypatch, termination):
    store, saved, path = project
    writing, finished = WorkerSignal(), WorkerSignal()
    release = threading.Event()
    save = store.save_project
    calls = []

    def pause_publication():
        writing.mark()
        assert release.wait(TIMEOUT), "Test did not release publication"

    publications = observe_manifest(monkeypatch, store, pause_publication)

    def observed_save(*args, **kwargs):
        calls.append(threading.get_ident())
        try:
            return save(*args, **kwargs)
        finally:
            finished.mark()

    monkeypatch.setattr(store, "save_project", observed_save)
    # Exercise the production app with a controllable ASGI receive channel.
    messages = asyncio.Queue()
    messages.put_nowait({"type": "http.request", "body": json.dumps(save_body(saved, "Still saved")).encode()})
    scope = {"type": "http", "asgi": {"version": "3.0", "spec_version": "2.4"}, "method": "PUT",
             "scheme": "http", "path": path, "raw_path": path.encode(), "query_string": b"",
             "headers": [(b"content-type", b"application/json")], "client": ("test", 1), "server": ("test", 80)}
    disconnected = False

    async def send(message):
        if disconnected:
            raise OSError("client is gone")

    async with client() as http:
        request = asyncio.create_task(app(scope, messages.get, send))
        try:
            await writing.wait()
            if termination == "cancel":
                request.cancel()
            else:
                disconnected = True
                messages.put_nowait({"type": "http.disconnect"})
            await assert_responsive(http)
            assert not finished.event.is_set()
            assert publications == []
        finally:
            release.set()
            outcomes = await asyncio.wait_for(asyncio.gather(request, return_exceptions=True), TIMEOUT)
            await finished.wait()
        if termination == "cancel":
            assert isinstance(outcomes[0], asyncio.CancelledError)
        else:
            assert isinstance(outcomes[0], OSError)
        # A fresh mutation acquires the same lock and publishes normally.
        loaded = (await http.get(path)).json()
        assert loaded["workspace"]["creativeRequest"] == "Still saved"
        assert publications == [loaded["projectFingerprint"]]
        assert len(calls) == 1
        next_save = await asyncio.wait_for(http.put(path, json={
            "workspace": {**loaded["workspace"], "creativeRequest": "Next Save"},
            "expectedProjectFingerprint": loaded["projectFingerprint"],
        }), TIMEOUT)
        assert next_save.status_code == 200
        assert publications == [loaded["projectFingerprint"], next_save.json()["projectFingerprint"]]
        assert len(calls) == 2


async def test_uncontended_project_contracts_and_error_mapping(project):
    store, saved, path = project
    async with client() as http:
        listed = await http.get("/api/projects")
        assert listed.status_code == 200 and listed.json()["projects"][0]["id"] == saved.project_id
        missing = f"/api/projects/{uuid4()}"
        assert (await http.get(missing)).status_code == 404
        assert (await http.put(path, json={"expectedProjectFingerprint": "invalid"})).status_code == 422
        assert (await http.put(f"{path}/active-generation/{uuid4()}")).status_code == 404

        created = await http.post("/api/projects", json=save_body(saved, "Another Project"))
        assert created.status_code == 201
        copied = await http.post(f"{path}/save-as", json={"name": "Copy"})
        assert copied.status_code == 201 and copied.json()["id"] != saved.project_id
        generation = await http.post(f"{path}/generations", json={})
        assert generation.status_code == 200
        new_id = generation.json()["sequence"]["activeGenerationId"]
        assert new_id != saved.active_generation_id
        opened = await http.put(f"{path}/active-generation/{saved.active_generation_id}")
        assert opened.status_code == 200
        assert opened.json()["sequence"]["activeGenerationId"] == saved.active_generation_id

        directory = store._project_directory(saved.project_id, must_exist=True)
        manifest = directory / "project.json"
        raw = json.loads(manifest.read_bytes())
        raw["schemaVersion"] = 999
        manifest.write_text(json.dumps(raw), encoding="utf-8")
        unsupported = await http.get(path)
        assert unsupported.status_code == 422
        assert "schema" in unsupported.json()["detail"].lower()
        copied_path = "/api/projects/" + copied.json()["id"]
        assert (await http.delete(copied_path)).status_code == 204
        assert (await http.get(copied_path)).status_code == 404


async def test_cached_foreground_read_waits_off_loop(project, monkeypatch):
    store, _, path = project
    started = WorkerSignal()
    foreground = store.foreground_renders

    def observed_read(*args, **kwargs):
        started.mark()
        return foreground(*args, **kwargs)

    monkeypatch.setattr(store, "foreground_renders", observed_read)
    async with client() as http:
        request = None
        try:
            async with held_transaction():
                request = asyncio.create_task(http.get(f"{path}/foreground-renders"))
                await started.wait()
                await assert_responsive(http)
                assert not request.done()
        finally:
            if request is not None:
                result = await asyncio.wait_for(request, TIMEOUT)
    assert result.status_code == 200
    assert result.json()["candidate"] is None


async def test_saved_validation_read_runs_off_loop(project, monkeypatch):
    from test_validator import VALID_BASE

    store, saved, _ = project
    reading = WorkerSignal()
    release = threading.Event()
    original_read = store.read_generation

    def read(*args):
        reading.mark()
        assert release.wait(TIMEOUT), "Test did not release the Generation read"
        return original_read(*args)

    monkeypatch.setattr(store, "read_generation", read)
    async with client() as http:
        request = asyncio.create_task(http.post("/api/validate", json={
            "mode": "T2VA", "durationSeconds": 8, "prompt": VALID_BASE,
            "filesystemProjectId": saved.project_id, "generationId": saved.active_generation_id,
        }))
        try:
            await reading.wait()
            await assert_responsive(http)
            assert not request.done()
        finally:
            release.set()
            result = await asyncio.wait_for(request, TIMEOUT)
    assert result.status_code == 200
    assert result.json()["valid"]
