"""Exact recorded renderer authority, fake transport only (including API tests)."""
import asyncio
import hashlib
import json
from itertools import count
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient

from miniconstruct.app import app
from miniconstruct.execution import ExecutionStore, ConnectionWrite
from miniconstruct.models.takes import RenderSubmission, TakePromptSnapshot, RendererJobState, RendererOutput
from miniconstruct.native_continuation_models import ContinuationDecision
from miniconstruct.project_store import (
    ProjectStore, ProjectStoreError, RenderSubmissionNotFoundError, StaleProjectSnapshotError,
)
from miniconstruct import render_reconciliation as rr, take_store
from test_takes import select_prompt
from test_native_continuation import env as native_env, choose, send, confirm


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("Real HTTP is forbidden")
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", forbidden)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", forbidden)


@pytest.fixture
def env(tmp_path, monkeypatch, workspace_factory):
    monkeypatch.setenv("MINICONSTRUCT_EXECUTION_ROOT", str(tmp_path / "execution"))
    monkeypatch.setenv("MINICONSTRUCT_PROJECTS_ROOT", str(tmp_path / "projects"))
    store, config = ProjectStore(), ExecutionStore()
    connection = config.save("connections", ConnectionWrite(name="Fake", baseUrl="http://localhost:8188/comfy"))
    project = store.create_project(workspace_factory())
    snapshot = TakePromptSnapshot.capture(select_prompt(store, project))
    submission = RenderSubmission(connectionId=connection.id, workflowProfileId=uuid4(),
        workflowFingerprint="a" * 64, profileFingerprint="b" * 64, comfyPromptId=uuid4(), promptSnapshot=snapshot)
    store.record_render_submission(project.project_id, project.active_generation_id, submission)
    return store, config, project, submission


def video(filename="exact.mp4", **extra):
    return {"filename": filename, "subfolder": "nested/folder", "type": "output", **extra}


def completed(env, outputs=None, **extra):
    return {"id": str(env[3].comfy_prompt_id), "status": "completed", "outputs": outputs if outputs is not None else {"7": {"gifs": [video()]}}, **extra}


async def reconcile(env, handler, **kwargs):
    store, config, p, submission = env
    return await rr.reconcile_submission(p.project_id, p.active_generation_id, submission.id,
        store=store, config=config, transport=httpx.MockTransport(handler), **kwargs)


def test_explicit_recover_route_uses_only_recorded_ids(env, monkeypatch):
    calls = []
    async def fake(project_id, generation_id, submission_id):
        calls.append((project_id, generation_id, submission_id))
        return env[0].generation_outputs(project_id, generation_id)
    monkeypatch.setattr(rr, "reconcile_submission", fake)
    _, _, project, submission = env
    path = (f"/api/projects/{project.project_id}/generations/{project.active_generation_id}"
            f"/render-submissions/{submission.id}/recover")
    with TestClient(app) as client:
        response = client.post(path)
        rejected = client.post(path, json={"comfyPromptId": str(uuid4())})
    assert response.status_code == 200 and response.json()["newJobSubmitted"] is False
    assert response.json()["recoveredSubmissionId"] == str(submission.id)
    assert rejected.status_code == 422
    assert calls == [(str(project.project_id), str(project.active_generation_id), submission.id)]


def transport(env, payload, calls, content=b"exact video bytes"):
    def handle(request):
        calls.append(request)
        if request.url.path == "/comfy/view":
            return httpx.Response(200, content=content, headers={"Content-Type": "video/mp4"})
        assert request.url.path == f"/comfy/api/jobs/{env[3].comfy_prompt_id}"
        assert request.method == "GET"
        return httpx.Response(200, json=payload)
    return handle


@pytest.fixture
def observation_times(monkeypatch):
    ticks = count()
    observations = []

    def timestamp():
        value = f"2026-10-17T01:00:00.{next(ticks):06d}+00:00"
        observations.append(value)
        return value

    monkeypatch.setattr(rr, "timestamp", timestamp)
    return observations


@pytest.fixture
def publications(monkeypatch):
    """Count actual atomic publications after setup, including independent sidecar writes."""
    def track(store):
        writes = []
        original = store._atomic_write
        ticks = count()
        monkeypatch.setattr(store, "_now", lambda: f"2026-10-17T02:00:00.{next(ticks):06d}+00:00")

        def write(path, content):
            original(path, content)
            writes.append((path.name, len(content)))

        monkeypatch.setattr(store, "_atomic_write", write)
        return writes

    return track


async def test_exact_lifecycle_auto_import_provenance_idempotency_and_reopen(env):
    store, _, p, submission = env
    calls = []
    for upstream, expected in [("pending", "queued"), ("in_progress", "running"), ("completed", "completed")]:
        result = await reconcile(env, transport(env, completed(env, status=upstream,
            execution_start_time=1000, execution_end_time=2000), calls))
        assert result["renderSubmissions"][0]["job"]["status"] == expected
        assert len(result["takes"]) == int(expected == "completed")
    assert [r.url.path for r in calls] == [f"/comfy/api/jobs/{submission.comfy_prompt_id}"] * 3 + ["/comfy/view"]
    assert dict(calls[-1].url.params) == {k: video()[k] for k in ("filename", "subfolder", "type")}
    take = result["takes"][0]
    assert take["sourceKind"] == "comfyui_submission" and take["renderSubmissionId"] == str(submission.id)
    assert take["sha256"] == hashlib.sha256(b"exact video bytes").hexdigest()
    assert store.take_detail(p.project_id, p.active_generation_id, take["id"])["promptSnapshot"] == submission.prompt_snapshot.model_dump(mode="json", by_alias=True)
    assert result["selectedTakeId"] is None
    assert result["renderSubmissions"][0]["job"]["outputs"][0]["importedTakeId"] == take["id"]
    again = await reconcile(env, lambda _: pytest.fail("No terminal job or imported output refetch"))
    assert len(again["takes"]) == 1
    assert len(ProjectStore().load_project(p.project_id).outputs["takes"]) == 1
    assert store.take_media(p.project_id, p.active_generation_id, take["id"])[0].read_bytes() == b"exact video bytes"
    store.delete_take(p.project_id, p.active_generation_id, take["id"])
    assert (await reconcile(env, lambda _: pytest.fail("Deleted Take must not resurrect")))["takes"] == []


async def test_failed_is_terminal_safe_and_never_imports(env):
    calls = []
    result = await reconcile(env, transport(env, completed(env, status="failed", execution_error={
        "node_id": "7", "exception_message": "SECRET C:/private/ prompt contents", "traceback": ["SECRET"]}), calls))
    assert result["takes"] == []
    assert result["renderSubmissions"][0]["job"]["failedNodeId"] == "7"
    assert "SECRET" not in json.dumps(result)
    assert (await reconcile(env, lambda _: pytest.fail("Terminal failure must not be retried")))["renderSubmissions"][0]["job"]["status"] == "failed"


@pytest.mark.parametrize("unsupported", [404, 405, 501])
async def test_exact_history_fallback_only(env, unsupported):
    calls = []
    def handle(request):
        calls.append(request.url.path)
        if "/api/jobs/" in request.url.path:
            return httpx.Response(unsupported, text="Unsupported")
        if "/history/" in request.url.path:
            return httpx.Response(200, json={str(env[3].comfy_prompt_id): {
                "status": {"completed": True, "status_str": "success"}, "outputs": {"2": {"files": [video()]}}},
                str(uuid4()): {"status": {"completed": True, "status_str": "error"}}})
        assert request.url.path == "/comfy/view"
        return httpx.Response(200, content=b"video", headers={"content-type": "application/octet-stream"})
    result = await reconcile(env, handle)
    assert len(result["takes"]) == 1
    assert calls == [f"/comfy/api/jobs/{env[3].comfy_prompt_id}", f"/comfy/history/{env[3].comfy_prompt_id}", "/comfy/view"]


@pytest.mark.parametrize("history,expected", [({}, "unknown"),
    ({"status": {"status_str": "error", "completed": False}}, "failed"),
    ({"status": {"status_str": "success", "completed": False}}, "unknown")])
async def test_history_missing_or_failed_never_infers_completion(env, history, expected):
    def handle(request):
        if request.url.path == "/comfy/queue":
            return httpx.Response(200, json={"queue_running": [], "queue_pending": []})
        if "/api/jobs/" in request.url.path:
            return httpx.Response(404)
        assert request.url.path == f"/comfy/history/{env[3].comfy_prompt_id}"
        return httpx.Response(200, json={str(env[3].comfy_prompt_id): history} if history else {str(uuid4()): completed(env)})
    result = await reconcile(env, handle)
    assert result["takes"] == []
    assert result["renderSubmissions"][0]["job"]["status"] == expected


async def test_zero_multiple_and_explicit_output_choice(env):
    outputs = {"9": {"custom": {"videos": [video(), video("second.mp4")]}}}
    calls = []
    result = await reconcile(env, transport(env, completed(env, outputs), calls))
    assert len(calls) == 1 and result["takes"] == []
    candidates = result["renderSubmissions"][0]["job"]["outputs"]
    assert len(candidates) == 2 and candidates[0]["nodeId"] == "9"
    for candidate in reversed(candidates):
        result = await reconcile(env, transport(env, {}, calls), output_id=candidate["id"])
    assert len(result["takes"]) == 2 and result["selectedTakeId"] is None
    assert calls[1].url.params["filename"] == "second.mp4"
    invalid = await reconcile(env, lambda _: pytest.fail("Unowned candidate must never download"), output_id="a" * 64)
    assert invalid["reconciliationError"] and len(invalid["takes"]) == 2


async def test_zero_video_completed_without_take(env):
    result = await reconcile(env, transport(env, completed(env, {"3": {"images": [video("frame.png")]}}), []))
    assert result["takes"] == []
    assert result["renderSubmissions"][0]["job"]["status"] == "completed"
    assert result["renderSubmissions"][0]["job"]["outputs"] == []


async def test_input_reference_is_excluded_and_output_is_auto_imported(env):
    mixed = {"some-node": {"video": [
        {"filename": "reference.mp4", "subfolder": "", "type": "input"},
        {"filename": "render.mp4", "subfolder": "", "type": "output"},
    ]}}
    result = await reconcile(env, transport(env, completed(env, mixed), []))
    assert len(result["renderSubmissions"][0]["job"]["outputs"]) == 1
    assert result["renderSubmissions"][0]["job"]["outputs"][0]["filename"] == "render.mp4"
    assert len(result["takes"]) == 1 and result["takes"][0]["originalFilename"] == "render.mp4"


async def test_input_only_terminal_job_cannot_auto_import(env):
    input_only = {"some-node": {"video": [{"filename": "reference.mp4", "subfolder": "", "type": "input"}]}}
    result = await reconcile(env, transport(env, completed(env, input_only), []))
    assert result["renderSubmissions"][0]["job"]["outputs"] == [] and result["takes"] == []


@pytest.mark.parametrize("changes", [{"filename": "../bad.mp4"}, {"filename": "/absolute.mp4"},
    {"filename": "C:\\video.mp4"}, {"filename": "bad%2f.mp4"}, {"filename": "https://evil/video.mp4"},
    {"subfolder": "../bad"}, {"subfolder": "/abs"}, {"subfolder": "C:/abs"},
    {"subfolder": "foo\\..\\bad"}, {"subfolder": "a//b"}, {"subfolder": "a/./b"},
    {"filename": "a\x00.mp4"}, {"type": "evil"}, {"type": []}, {"subfolder": None}, {"filename": []}])
def test_reject_unsafe_descriptors(changes):
    assert rr.extract_outputs({"7": {"files": [video(**changes)]}}, uuid4()) == []


def test_generic_nested_extraction_dedup_and_complete_set_limits():
    sid = uuid4()
    outputs = {"7": {"gifs": [video()], "anything": {"files": [video()]}}, "8": {"videos": [video()]}}
    extracted = rr.extract_outputs(outputs, sid)
    assert len(extracted) == 1
    assert extracted[0].id == rr.extract_outputs({"changed-node": video()}, sid)[0].id
    assert extracted[0].id != rr.extract_outputs(outputs, uuid4())[0].id
    for output in [{"files": [video(f"{i}.mp4") for i in range(129)]}, {"files": [0] * 10001}]:
        with pytest.raises(rr.ReconciliationError): rr.extract_outputs(output, sid)
    deep = video()
    for _ in range(18): deep = [deep]
    with pytest.raises(rr.ReconciliationError): rr.extract_outputs([video(), deep], sid)
    assert {o.filename for o in rr.extract_outputs([video(f"x.{ext}") for ext in take_store.VIDEO_TYPES], sid)} == {f"x.{ext}" for ext in take_store.VIDEO_TYPES}


def test_input_reference_video_is_never_a_renderer_candidate_and_mixed_set_is_unique():
    sid = uuid4()
    input_only = {"some-node": {"video": [{"filename": "reference.mp4", "subfolder": "", "type": "input"}]}}
    assert rr.extract_outputs(input_only, sid) == []
    with pytest.raises(Exception):
        RendererOutput(id="a" * 64, filename="reference.mp4", subfolder="", type="input")
    mixed = {"some-node": {"video": [
        {"filename": "reference.mp4", "subfolder": "", "type": "input"},
        {"filename": "render.mp4", "subfolder": "", "type": "output"},
    ]}}
    candidates = rr.extract_outputs(mixed, sid)
    assert len(candidates) == 1 and candidates[0].filename == "render.mp4" and candidates[0].type == "output"


def test_temp_video_remains_a_renderer_candidate():
    candidate = rr.extract_outputs({"node": {"video": [{"filename": "preview.mp4", "subfolder": "", "type": "temp"}]}}, uuid4())
    assert len(candidate) == 1 and candidate[0].type == "temp"


async def test_discovery_limit_never_auto_imports_partial_unique_set(env):
    result = await reconcile(env, transport(env, completed(env, [video(), [0] * 10001]), []))
    assert result["takes"] == [] and result["renderSubmissions"][0]["job"]["outputs"] == []
    assert "limits" in result["renderSubmissions"][0]["job"]["message"]


@pytest.mark.parametrize("failure", ["large", "redirect", "server", "timeout", "wrong-id", "malformed", "compressed"])
async def test_job_transport_safety_no_global_fallback(env, failure):
    calls = []
    def handle(request):
        calls.append(request)
        if failure == "timeout": raise httpx.ReadTimeout("SECRET")
        return {"large": lambda: httpx.Response(200, content=b" " * (rr.MAX_JOB_BYTES + 1)),
            "redirect": lambda: httpx.Response(302, headers={"location": "http://evil/"}, text="SECRET"),
            "server": lambda: httpx.Response(500, text="SECRET"),
            "wrong-id": lambda: httpx.Response(200, json=completed(env, id=str(uuid4()))),
            "malformed": lambda: httpx.Response(200, content=b"["),
            "compressed": lambda: httpx.Response(200, headers={"content-encoding": "br"})}[failure]()
    result = await reconcile(env, handle)
    assert len(calls) == 1 and result["takes"] == []
    assert result["renderSubmissions"][0]["job"]["status"] == "unknown"
    assert result["reconciliationError"] and "SECRET" not in json.dumps(result)


@pytest.mark.parametrize("failure", ["size-header", "size-stream", "redirect", "timeout", "error", "mime", "truncated", "empty"])
async def test_download_limits_and_cleanup(env, monkeypatch, failure):
    monkeypatch.setattr(take_store, "MAX_TAKE_BYTES", 10)
    calls = []
    def handle(request):
        calls.append(request.url.path)
        if "/api/jobs/" in request.url.path: return httpx.Response(200, json=completed(env))
        assert request.url.path == "/comfy/view"
        if failure == "timeout": raise httpx.ReadTimeout("SECRET")
        return {"size-header": lambda: httpx.Response(200, headers={"content-length": "11"}),
            "size-stream": lambda: httpx.Response(200, content=b"x" * 11, headers={"content-length": "1"}),
            "redirect": lambda: httpx.Response(302, headers={"location": "http://evil/"}),
            "error": lambda: httpx.Response(500, content=b"SECRET"),
            "mime": lambda: httpx.Response(200, content=b"html", headers={"content-type": "text/html"}),
            "truncated": lambda: httpx.Response(200, content=b"x", headers={"content-length": "9"}),
            "empty": lambda: httpx.Response(200, content=b"")}[failure]()
    try:
        result = await reconcile(env, handle)
        assert result["reconciliationError"]
    except ProjectStoreError:
        assert failure in {"size-stream", "empty"}
    store, _, p, _ = env
    state = store.generation_outputs(p.project_id, p.active_generation_id)
    assert state["takes"] == [] and state["renderSubmissions"][0]["job"]["status"] == "completed"
    assert len(calls) == 2
    assert not list(store.root.glob("**/outputs/.imports/*.tmp"))
    assert not list(store.root.glob("**/outputs/media/*"))


async def test_concurrent_imports_atomic_receipt_and_stale_poll(env, observation_times, publications):
    writes = publications(env[0])
    barrier = asyncio.Event()
    arrivals = 0
    class Bytes(httpx.AsyncByteStream):
        async def __aiter__(self):
            nonlocal arrivals
            arrivals += 1
            if arrivals == 2: barrier.set()
            await barrier.wait()
            yield b"same video"
    def handle(request):
        if "/api/jobs/" in request.url.path: return httpx.Response(200, json=completed(env))
        return httpx.Response(200, stream=Bytes())
    await asyncio.wait_for(asyncio.gather(reconcile(env, handle), reconcile(env, handle)), 5)
    store, _, p, submission = env
    store.update_render_job(p.project_id, p.active_generation_id, submission.id, RendererJobState(status="running"))
    state = store.generation_outputs(p.project_id, p.active_generation_id)
    assert len(state["takes"]) == 1
    assert [name for name, _ in writes] == ["project.json", "project.json"]  # completion, import
    assert state["renderSubmissions"][0]["job"]["lastCheckedAt"] == observation_times[0]
    assert state["renderSubmissions"][0]["job"]["status"] == "completed"
    assert state["renderSubmissions"][0]["job"]["outputs"][0]["importedTakeId"] == state["takes"][0]["id"]


async def test_publication_failure_rolls_back_receipt_and_media(env, monkeypatch):
    calls = []
    await reconcile(env, transport(env, completed(env, {"7": [video(), video("other.mp4")]}), calls))
    store, _, p, submission = env
    candidate = store.render_submission(p.project_id, p.active_generation_id, submission.id).job.outputs[0]
    def fail(*args, **kwargs): raise OSError("injected commit failure")
    with monkeypatch.context() as patch:
        patch.setattr(store, "_commit_sequence", fail)
        with pytest.raises(OSError): await reconcile(env, transport(env, {}, calls), output_id=candidate.id)
    assert store.render_submission(p.project_id, p.active_generation_id, submission.id).job.outputs[0].imported_take_id is None
    assert not list(store.root.glob("**/outputs/media/*"))
    assert not list(store.root.glob("**/outputs/.imports/*.tmp"))
    assert len((await reconcile(env, transport(env, {}, calls), output_id=candidate.id))["takes"]) == 1


def test_id_only_api_and_connection_authority(env, monkeypatch):
    original = rr.ComfyJobClient.__init__
    calls = []
    monkeypatch.setattr(rr.ComfyJobClient, "__init__", lambda self, connection, **kwargs:
        original(self, connection, transport=httpx.MockTransport(transport(env, completed(env), calls))))
    store, config, p, submission = env
    config.save("connections", ConnectionWrite(name="Unrelated", baseUrl="http://unrelated:9999"))
    path = f"/api/projects/{p.project_id}/generations/{p.active_generation_id}/render-submissions/{submission.id}/reconcile"
    client = TestClient(app)
    assert client.post(path, json={"promptId": str(uuid4()), "url": "http://evil"}).status_code == 422
    assert client.post(path + "?filename=evil.mp4").status_code == 422
    assert not calls
    assert client.post(path.replace(str(submission.id), str(uuid4()))).status_code == 422
    response = client.post(path)
    assert response.status_code == 200 and len(response.json()["takes"]) == 1
    assert all(r.url.host == "localhost" and r.url.port == 8188 for r in calls)


async def test_old_submission_defaults_without_schema_bump_or_read_rewrite(env):
    store, _, p, _ = env
    manifest = next(store.root.glob("*/project.json"))
    raw = json.loads(manifest.read_bytes())
    raw["sequence"]["generations"][0]["renderSubmissions"][0].pop("job")
    manifest.write_text(json.dumps(raw), encoding="utf-8")
    before = manifest.read_bytes()
    assert store.load_project(p.project_id).outputs["renderSubmissions"][0]["job"]["status"] == "unknown"
    assert manifest.read_bytes() == before
    await reconcile(env, transport(env, completed(env, {}), []))
    assert json.loads(manifest.read_bytes())["schemaVersion"] == 17


def test_new_render_submission_constructor_starts_queued_and_legacy_json_is_unknown(env):
    store, _, p, submission = env
    assert submission.job.status == "queued"
    raw = submission.model_dump(mode="json", by_alias=True)
    raw.pop("job")
    assert RenderSubmission.model_validate(raw).job.status == "unknown"


async def test_delayed_completed_outputs_are_discovered_once_without_reopening_job(
        env, observation_times, publications):
    writes = publications(env[0])
    first = await reconcile(env, transport(env, completed(env, {}), []))
    assert first["renderSubmissions"][0]["reconciliationRequired"] is True
    assert first["continuationChanged"] is True
    before = env[0].project_revision(env[2].project_id)
    unchanged = await reconcile(env, transport(env, completed(env, {}), []))
    assert unchanged["continuationChanged"] is False
    assert env[0].project_revision(env[2].project_id) == before
    assert [name for name, _ in writes] == ["project.json"]
    calls = []
    recovered = await reconcile(env, transport(env, completed(env), calls))
    assert len(recovered["takes"]) == 1
    assert recovered["renderSubmissions"][0]["reconciliationRequired"] is False
    assert recovered["continuationChanged"] is True
    assert len(calls) == 2
    stable = await reconcile(env, lambda _: pytest.fail("Finalized output must not refetch"))
    assert stable["continuationChanged"] is False
    assert stable["selectedTakeId"] is None
    assert stable["renderSubmissions"][0]["job"]["lastCheckedAt"] == observation_times[2]
    assert [name for name, _ in writes] == ["project.json"] * 3  # completion, descriptors, import


@pytest.mark.parametrize("status", ["pending", "in_progress", "failed", "cancelled", "unknown"])
async def test_delayed_output_lookup_never_downgrades_completed_job(env, status):
    await reconcile(env, transport(env, completed(env, {}), []))
    result = await reconcile(env, transport(env, completed(env, status=status), []))
    assert result["renderSubmissions"][0]["job"]["status"] == "completed"
    assert result["continuationChanged"] is False
    assert result["takes"] == []


@pytest.mark.parametrize(("remote_status", "canonical_status"), [("pending", "queued"), ("in_progress", "running")])
async def test_unchanged_exact_checks_do_not_publish_project(env, remote_status, canonical_status,
                                                            observation_times, publications):
    store, _, p, submission = env
    args = p.project_id, p.active_generation_id, submission.id
    # Representative manifest: three Generations, each with a recorded submission.
    for _ in range(2):
        other = store.create_generation(p.project_id)
        store.record_render_submission(p.project_id, other.active_generation_id,
            submission.model_copy(update={"id": uuid4(), "comfy_prompt_id": uuid4()}))
    baseline_time = "2026-10-17T00:00:00.000000+00:00"
    if canonical_status == "queued":
        store.update_render_job(*args, RendererJobState(status="unknown"))
    store.update_render_job(*args, RendererJobState(status=canonical_status, lastCheckedAt=baseline_time))
    path = next(store.root.glob("*/project.json"))
    before = path.read_bytes()
    revision = store.project_revision(p.project_id)
    writes = publications(store)
    calls = []
    handle = transport(env, completed(env, status=remote_status), calls)
    results = [await reconcile(env, handle) for _ in range(3)]

    assert len(calls) == len(set(observation_times)) == 3
    assert all(result["reconciliationError"] is None and not result["continuationChanged"] for result in results)
    assert all(result["renderSubmissions"][0]["job"]["status"] == canonical_status for result in results)
    assert not writes, (f"{len(calls)} observations; baseline manifest {len(before)} bytes; "
                        f"{len(writes)} writes / {sum(size for _, size in writes)} bytes: {writes}")
    assert path.read_bytes() == before
    assert store.project_revision(p.project_id) == revision
    assert all({key: result[key] for key in revision} == revision for result in results)
    assert all(result["renderSubmissions"][0]["job"]["lastCheckedAt"] == baseline_time for result in results)


async def test_semantic_transitions_publish_observation_time_and_canonical_revision(
        env, observation_times, publications):
    store, _, p, _ = env
    writes = publications(store)
    revision = store.project_revision(p.project_id)
    calls = []
    for index, (status, upstream, fields, job_fields) in enumerate([
        ("running", "in_progress", {"execution_start_time": 100}, {"startedAt": 100}),
        ("running", "in_progress", {"execution_start_time": 200}, {"startedAt": 200}),
        ("completed", "completed", {"execution_end_time": 300}, {"completedAt": 300}),
    ], 1):
        result = await reconcile(env, transport(env, completed(env, {}, status=upstream, **fields), calls))
        job = result["renderSubmissions"][0]["job"]
        assert job["status"] == status and job["lastCheckedAt"] == observation_times[-1]
        assert all(job[key] == value for key, value in job_fields.items())
        assert result["continuationChanged"] is True
        assert result["reconciliationError"] is None
        assert len(writes) == index and writes[-1][0] == "project.json"
        current = store.project_revision(p.project_id)
        assert {key: result[key] for key in current} == current
        assert current["projectUpdatedAt"] != revision["projectUpdatedAt"]
        assert current["projectFingerprint"] != revision["projectFingerprint"]
        assert current["projectEditFingerprint"] == revision["projectEditFingerprint"]
        revision = current
    assert len(calls) == len(observation_times) == len(writes) == 3


async def test_repeated_safe_errors_publish_only_changed_diagnostics(env, observation_times, publications):
    store, _, p, _ = env
    writes = publications(store)
    calls = []

    def fail(request):
        calls.append(request.url.path)
        return httpx.Response(http_status, text="private upstream body")

    last_revision = store.project_revision(p.project_id)
    for http_status, changed in [(503, True), (503, False), (500, True), (500, False)]:
        result = await reconcile(env, fail)
        job = result["renderSubmissions"][0]["job"]
        assert job["status"] == "unknown"
        assert result["reconciliationError"] == job["message"]
        assert job["message"] == f"ComfyUI exact job lookup unavailable (HTTP {http_status})."
        assert result["continuationChanged"] is changed
        assert job["lastCheckedAt"] == observation_times[-(1 if changed else 2)]
        revision = store.project_revision(p.project_id)
        assert {key: result[key] for key in revision} == revision
        assert (last_revision != revision) is changed
        last_revision = revision
    assert len(calls) == len(set(observation_times)) == 4
    assert [name for name, _ in writes] == ["project.json"] * 2


@pytest.mark.parametrize("intervening_change", ["none", "renderer", "project"])
async def test_guarded_save_after_unchanged_polls(env, observation_times, publications, intervening_change):
    store, _, p, _ = env
    revision = store.project_revision(p.project_id)
    fingerprint = revision["projectFingerprint"]
    writes = publications(store)
    for _ in range(2):
        await reconcile(env, transport(env, completed(env, status="pending"), []))
    assert len(set(observation_times)) == 2 and not writes
    assert store.project_revision(p.project_id) == revision
    workspace = p.workspace.model_copy(update={"project_name": "Ordinary guarded Save"})
    if intervening_change == "none":
        saved = store.save_project(p.project_id, workspace, expected_project_fingerprint=fingerprint)
        assert saved.workspace.project_name == workspace.project_name
        assert [name for name, _ in writes] == ["project.json"]
    else:
        if intervening_change == "renderer":
            await reconcile(env, transport(env, completed(env, status="in_progress"), []))
        else:
            store.save_project(p.project_id, p.workspace.model_copy(update={"project_name": "Other edit"}),
                               expected_project_fingerprint=fingerprint)
        with pytest.raises(StaleProjectSnapshotError):
            store.save_project(p.project_id, workspace, expected_project_fingerprint=fingerprint)
        assert [name for name, _ in writes] == ["project.json"]


def test_active_only_outputs_need_no_native_sidecar_read(env, monkeypatch):
    store, _, p, _ = env
    monkeypatch.setattr(store, "_read_execution_state", lambda *_: pytest.fail("Active jobs already require reconciliation"))
    assert store.generation_outputs(p.project_id, p.active_generation_id)["renderSubmissions"][0]["reconciliationRequired"]


def test_fifty_finalized_records_and_recovery_hints_are_authoritative_read_only(env):
    store, _, p, original = env
    directory, manifest, generations, active, generation = store._output_context(p.project_id, p.active_generation_id)
    output = RendererOutput(id="c" * 64, filename="done.mp4", subfolder="", type="output", importedTakeId=uuid4())
    statuses = ["completed", "failed", "cancelled"]
    generation.render_submissions = [original.model_copy(update={"id": uuid4(),
        "job": RendererJobState(status=statuses[i % 3], outputs=[output] if i % 3 == 0 else [])}, deep=True)
        for i in range(50)]
    store._commit_sequence(directory, manifest, generations, active, hydrate_result=False)
    before = (directory / "project.json").read_bytes()
    rows = store.generation_outputs(p.project_id, p.active_generation_id)["renderSubmissions"]
    assert len(rows) == 50 and not any(row["reconciliationRequired"] for row in rows)
    assert (directory / "project.json").read_bytes() == before
    for status, outputs, required in [("queued", [], True), ("running", [], True), ("unknown", [], True),
            ("completed", [], True), ("completed", [output.model_copy(update={"imported_take_id": None})], True),
            ("completed", [output, output.model_copy(update={"id": "d" * 64, "imported_take_id": None})], False)]:
        generation.render_submissions[0] = original.model_copy(update={"job": RendererJobState(status=status, outputs=outputs)}, deep=True)
        store._commit_sequence(directory, manifest, generations, active, hydrate_result=False)
        assert store.generation_outputs(p.project_id, p.active_generation_id)["renderSubmissions"][0]["reconciliationRequired"] is required


@pytest.mark.parametrize(("renderer_status", "native_status"), [("failed", "unavailable"), ("completed", "available")])
async def test_restart_repairs_terminal_native_sidecar_without_manifest_publication(
        native_env, renderer_status, native_status, observation_times, publications):
    store, config, _, _, project = native_env
    choose(store, project)
    receipt, _ = send(native_env)
    store.update_render_job(project.project_id, project.active_generation_id, receipt.render_submission_id,
        RendererJobState(status=renderer_status))
    store = ProjectStore()  # New application instance, terminal Project + pending sidecar.
    assert store.generation_outputs(project.project_id, project.active_generation_id)["renderSubmissions"][0]["reconciliationRequired"]
    revision = store.project_revision(project.project_id)
    writes = publications(store)
    calls = []

    submission = store.render_submission(project.project_id, project.active_generation_id, receipt.render_submission_id)

    async def recover():
        def handle(request):
            assert renderer_status == "completed"  # failed terminal repair needs no network
            assert "/api/jobs/" in request.url.path
            calls.append(request.url.path)
            return httpx.Response(200, json={"id": str(submission.comfy_prompt_id), "status": "completed"})

        return await rr.reconcile_submission(project.project_id, project.active_generation_id,
            receipt.render_submission_id, store=store, config=config, transport=httpx.MockTransport(handle))

    result = await recover()
    assert result["continuationChanged"] is True
    assert result["reconciliationError"] is None
    assert result["renderSubmissions"][0]["job"]["lastCheckedAt"] is None
    assert (await recover())["continuationChanged"] is False
    assert len(calls) == len(observation_times) == (2 if renderer_status == "completed" else 0)
    assert store.project_revision(project.project_id) == revision
    assert [name for name, _ in writes] == ["execution-state.json"]
    status = store.continuation_status(project.project_id, project.active_generation_id)
    assert status["executions"][0].status == native_status
    assert status["acceptedId"] is None


async def test_restart_recovers_unknown_submission_without_resubmitting(env):
    store, config, p, submission = env
    store.update_render_job(p.project_id, p.active_generation_id, submission.id, RendererJobState(status="unknown"))
    reopened = (ProjectStore(), config, p, submission)
    calls = []
    result = await reconcile(reopened, transport(reopened, completed(reopened), calls))
    assert len(result["takes"]) == 1 and result["continuationChanged"]
    assert all(request.method == "GET" for request in calls)


async def test_native_exact_failure_and_success_keep_accepted_authority(native_env):
    store, config, _, _, p = native_env
    choose(store, p)
    accepted, _ = send(native_env)
    confirm(native_env, p, accepted)
    for state, expected in [("failed", "unavailable"), ("cancelled", "unavailable"), ("completed", "available")]:
        receipt, _ = send(native_env)
        def handle(request):
            assert request.url.path == f"/api/jobs/{receipt.prompt_id}"
            return httpx.Response(200, json={"id": str(receipt.prompt_id), "status": state, "outputs": {}})
        await rr.reconcile_submission(p.project_id, p.active_generation_id, receipt.render_submission_id,
            store=store, config=config, transport=httpx.MockTransport(handle))
        status = store.continuation_status(p.project_id, p.active_generation_id)
        assert next(r for r in status["executions"] if r.id == receipt.continuation_execution_id).status == expected
        assert status["acceptedId"] == accepted.continuation_execution_id


@pytest.mark.parametrize("renderer_status,native_status", [
    ("pending", "pending"), ("in_progress", "pending"), ("mystery", "pending"),
    ("completed", "available"), ("failed", "unavailable"), ("cancelled", "unavailable"),
])
async def test_native_pending_follows_only_exact_renderer_terminal_state(native_env, renderer_status, native_status):
    store, config, _, _, project = native_env
    choose(store, project)
    receipt, _ = send(native_env)
    def handle(request):
        assert request.url.path == f"/api/jobs/{receipt.prompt_id}"
        return httpx.Response(200, json={"id": str(receipt.prompt_id), "status": renderer_status, "outputs": {}})
    for _ in range(2):
        await rr.reconcile_submission(project.project_id, project.active_generation_id, receipt.render_submission_id,
            store=store, config=config, transport=httpx.MockTransport(handle))
        state = store.continuation_status(project.project_id, project.active_generation_id)
        assert next(record for record in state["executions"] if record.id == receipt.continuation_execution_id).status == native_status
        assert state["acceptedId"] is None


async def test_native_explicit_unavailable_stays_unavailable_after_completion(native_env):
    store, config, _, _, project = native_env
    choose(store, project)
    receipt, _ = send(native_env)
    store.decide_continuation(project.project_id, project.active_generation_id, receipt.continuation_execution_id,
        ContinuationDecision(status="unavailable"))
    def handle(request):
        return httpx.Response(200, json={"id": str(receipt.prompt_id), "status": "completed", "outputs": {}})
    await rr.reconcile_submission(project.project_id, project.active_generation_id, receipt.render_submission_id,
        store=store, config=config, transport=httpx.MockTransport(handle))
    state = store.continuation_status(project.project_id, project.active_generation_id)
    assert state["executions"][0].status == "unavailable"
    assert state["acceptedId"] is None


@pytest.mark.parametrize("output_mode", ["download_error", "multiple"])
async def test_native_completion_is_available_without_automatic_take_import(native_env, output_mode):
    store, config, _, _, project = native_env
    choose(store, project)
    receipt, _ = send(native_env)
    outputs = {"7": {"gifs": [video("one.mp4")]}}
    if output_mode == "multiple":
        outputs["7"]["gifs"].append(video("two.mp4"))
    def handle(request):
        if request.url.path == "/view":
            return httpx.Response(503)
        return httpx.Response(200, json={"id": str(receipt.prompt_id), "status": "completed", "outputs": outputs})
    result = await rr.reconcile_submission(project.project_id, project.active_generation_id, receipt.render_submission_id,
        store=store, config=config, transport=httpx.MockTransport(handle))
    state = store.continuation_status(project.project_id, project.active_generation_id)
    assert state["executions"][0].status == "available"
    assert state["acceptedId"] is None
    assert result["takes"] == []
    assert bool(result["reconciliationError"]) == (output_mode == "download_error")


async def test_native_completion_does_not_promote_another_submission_or_override_acceptance(native_env):
    store, config, _, _, project = native_env
    choose(store, project)
    accepted, _ = send(native_env)
    confirm(native_env, project, accepted)
    completed, _ = send(native_env)
    other, _ = send(native_env)
    def handle(request):
        return httpx.Response(200, json={"id": str(completed.prompt_id), "status": "completed", "outputs": {}})
    await rr.reconcile_submission(project.project_id, project.active_generation_id, completed.render_submission_id,
        store=store, config=config, transport=httpx.MockTransport(handle))
    state = store.continuation_status(project.project_id, project.active_generation_id)
    statuses = {record.id: record.status for record in state["executions"]}
    assert statuses == {accepted.continuation_execution_id: "available",
                        completed.continuation_execution_id: "available",
                        other.continuation_execution_id: "pending"}
    assert state["acceptedId"] == accepted.continuation_execution_id


def test_native_reconciliation_requires_recorded_connection(native_env):
    store, _, _, _, project = native_env
    choose(store, project)
    receipt, _ = send(native_env)
    submission = store.render_submission(project.project_id, project.active_generation_id, receipt.render_submission_id)
    changed_connection = submission.model_copy(deep=True, update={"connection_id": uuid4(),
        "job": RendererJobState(status="completed")})
    store.reconcile_native_status(project.project_id, project.active_generation_id, changed_connection)
    state = store.continuation_status(project.project_id, project.active_generation_id)
    assert state["executions"][0].status == "pending"


def test_native_renderer_summary_uses_persisted_output_filenames(native_env):
    store, _, _, _, project = native_env
    choose(store, project)
    receipt, _ = send(native_env)
    outputs = [RendererOutput(id=f"{index:064x}", filename=name, subfolder="", type="output")
               for index, name in enumerate(["one.mp4", "one.mp4", "two.mp4", "three.mp4", "four.mp4"], 1)]
    store.update_render_job(project.project_id, project.active_generation_id, receipt.render_submission_id,
        RendererJobState(status="completed", outputs=outputs))
    summary = store.continuation_status(project.project_id, project.active_generation_id, renderer_summary=True)
    submission = summary["executions"][0]["renderSubmission"]
    assert submission["jobStatus"] == "completed"
    assert submission["outputFilenames"] == ["one.mp4", "two.mp4", "three.mp4", "four.mp4"]
    assert "subfolder" not in submission and "nodeId" not in submission


@pytest.mark.parametrize("phase", ["job", "download"])
async def test_total_deadlines_close_streams_and_remove_staging(env, monkeypatch, phase):
    monkeypatch.setattr(rr, "JOB_TIMEOUT" if phase == "job" else "DOWNLOAD_TIMEOUT", 0.02)
    closed = []
    class Slow(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b"first bytes"
            await asyncio.Event().wait()
        async def aclose(self): closed.append(True)
    def handle(request):
        if phase == "download" and "/api/jobs/" in request.url.path:
            return httpx.Response(200, json=completed(env))
        return httpx.Response(200, stream=Slow())
    result = await reconcile(env, handle)
    assert closed and "timed out" in result["reconciliationError"]
    assert result["takes"] == []
    assert not list(env[0].root.glob("**/outputs/.imports/*.tmp"))


def test_transport_explicitly_disables_proxy_redirects_and_bounds_timeout(env, monkeypatch):
    original, options = httpx.AsyncClient, []
    def capture(**kwargs):
        options.append(kwargs)
        return original(**kwargs)
    monkeypatch.setattr(httpx, "AsyncClient", capture)
    monkeypatch.setenv("HTTP_PROXY", "http://untrusted.invalid:8080")
    asyncio.run(reconcile(env, transport(env, completed(env, {}), [])))
    assert options[0]["trust_env"] is False and options[0]["follow_redirects"] is False
    assert options[0]["timeout"].connect == 10 and options[0]["timeout"].read == 30


async def test_wrong_generation_or_project_never_contacts_renderer(env, workspace_factory):
    store, config, p, submission = env
    other_generation = store.create_generation(p.project_id, workspace=workspace_factory())
    other_project = store.create_project(workspace_factory())
    for target in (other_generation, other_project):
        with pytest.raises(ProjectStoreError):
            await rr.reconcile_submission(target.project_id, target.active_generation_id, submission.id,
                store=store, config=config, transport=httpx.MockTransport(lambda _: pytest.fail("Ownership first")))


async def test_rejected_connection_never_uses_another_saved_connection(env, monkeypatch):
    from miniconstruct.execution import ConfigNotFound
    def missing(kind, record_id):
        assert record_id == env[3].connection_id
        raise ConfigNotFound()
    monkeypatch.setattr(env[1], "get", missing)
    result = await reconcile(env, lambda _: pytest.fail("No substitute connection"))
    assert result["renderSubmissions"][0]["job"]["status"] == "unknown"
    assert result["reconciliationError"] and result["takes"] == []


@pytest.mark.parametrize("running", [True, False])
async def test_legacy_exact_queue_identity_recovers_running_and_queued_status(env, running):
    prompt = str(env[3].comfy_prompt_id)
    def handle(request):
        assert request.method == "GET"
        if "/api/jobs/" in request.url.path:
            return httpx.Response(404)
        if "/history/" in request.url.path:
            return httpx.Response(200, json={str(uuid4()): {"status": {"status_str": "success", "completed": True}}})
        assert request.url.path == "/comfy/queue"
        return httpx.Response(200, json={"queue_running": [[0, prompt]] if running else [[0, str(uuid4())]],
                                        "queue_pending": [] if running else [[1, prompt]]})
    result = await reconcile(env, handle)
    assert result["renderSubmissions"][0]["job"]["status"] == ("running" if running else "queued")
    assert result["takes"] == [] and result["reconciliationError"] is None


@pytest.mark.parametrize(("older_status", "newer_status", "final_status", "write_count", "committed_tick"), [
    ("pending", "in_progress", "running", 1, 0),
    ("in_progress", "completed", "completed", 1, 0),
    ("in_progress", "pending", "running", 1, 1),
    ("pending", "pending", "queued", 0, None),
    ("in_progress", "in_progress", "running", 1, 0),
    ("in_progress", "clear", None, 1, None),
])
async def test_overlapping_exact_polls_follow_canonical_authority(
        env, observation_times, publications, older_status, newer_status, final_status, write_count, committed_tick):
    store, _, p, submission = env
    revision = store.project_revision(p.project_id)
    writes = publications(store)
    entered, release = asyncio.Event(), asyncio.Event()

    async def older(request):
        assert request.url.path == f"/comfy/api/jobs/{submission.comfy_prompt_id}"
        entered.set()
        await release.wait()
        return httpx.Response(200, json=completed(env, {}, status=older_status))

    pending = asyncio.create_task(reconcile(env, older))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        if newer_status == "clear":
            store.clear_generated_state(p.project_id, revision["projectFingerprint"])
        else:
            result = await reconcile(env, transport(env, completed(env, {}, status=newer_status), []))
            assert result["continuationChanged"] is (newer_status != "pending")
            if newer_status == "pending":
                # A newer timestamp-only observation does not acquire durable authority.
                assert store.project_revision(p.project_id) == revision and not writes
    finally:
        release.set()
        outcome, = await asyncio.wait_for(asyncio.gather(pending, return_exceptions=True), 5)

    if newer_status == "clear":
        assert [name for name, _ in writes] == ["execution-state.json", "project.json"]
        assert isinstance(outcome, RenderSubmissionNotFoundError)
        assert store.generation_outputs(p.project_id, p.active_generation_id)["renderSubmissions"] == []
        return
    assert [name for name, _ in writes] == ["project.json"] * write_count
    if isinstance(outcome, BaseException):
        raise outcome
    assert len(set(observation_times)) == 2
    canonical = store.render_submission(p.project_id, p.active_generation_id, submission.id).job
    assert canonical.status == final_status
    assert canonical.last_checked_at == (observation_times[committed_tick] if committed_tick is not None else None)
    assert outcome["renderSubmissions"][0]["job"] == canonical.model_dump(mode="json", by_alias=True)
    assert outcome["reconciliationError"] is None


def test_expected_job_guard_still_uses_full_canonical_equality(env, publications):
    store, _, p, submission = env
    args = p.project_id, p.active_generation_id, submission.id
    writes = publications(store)
    wrong_snapshot = submission.job.model_copy(update={"last_checked_at": "2026-10-17T00:00:00Z"})
    result = store.update_render_job(*args, RendererJobState(status="running"), expected_job=wrong_snapshot)
    assert result.job == store.render_submission(*args).job == submission.job
    assert not writes


async def test_late_nonterminal_http_response_cannot_regress_a_newer_exact_status(env):
    store, _, project, submission = env
    def handle(request):
        store.update_render_job(project.project_id, project.active_generation_id, submission.id,
                                RendererJobState(status="running", lastCheckedAt="2026-10-17T01:00:00Z"))
        return httpx.Response(200, json={"id": str(submission.comfy_prompt_id), "status": "pending"})
    result = await reconcile(env, handle)
    assert result["renderSubmissions"][0]["job"]["status"] == "running"
