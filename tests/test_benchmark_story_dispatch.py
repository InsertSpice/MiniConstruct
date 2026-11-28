"""Provider-free wire tests for the Story benchmark's single-dispatch contract."""
from __future__ import annotations

import asyncio
import json
from copy import deepcopy

import httpx
import pytest

from miniconstruct.benchmark import story as story_benchmark
from miniconstruct.benchmark.recording import (
    RecordingCaptureError, RecordingClient, SingleAttemptClient, require_single_recorded_request,
)
from miniconstruct.benchmark.runner import BenchmarkRunner
from miniconstruct.llm.client import LLMBackendError, OpenAICompatibleClient
from miniconstruct.models.api import SeedMode
from test_benchmark_story import OfflineStoryClient, QUALITY_STORY_CASE_ID, ROOT, profile
from test_story_longform_stress import OfflineStressClient, _profile


MESSAGES = [{"role": "system", "content": "Canonical system"}, {"role": "user", "content": "Exact user text."}]
RESPONSE_FORMAT = {"type": "json_object"}
USAGE = {"prompt_tokens": 12, "completion_tokens": 8, "total_tokens": 20}


def completion(raw, *, stream, reported_error=False):
    if not stream:
        envelope = {"choices": [{"message": {"content": raw}}], "usage": USAGE}
        if reported_error:
            envelope["error"] = {"message": "SYNTHETIC_PRIVATE: seed is unsupported"}
        return httpx.Response(200, json=envelope)
    data = json.dumps({"choices": [{"delta": {"content": raw}}], "usage": USAGE})
    error = ('data: {"error":{"message":"SYNTHETIC_PRIVATE: seed is unsupported","type":"failure"}}\n\n'
             if reported_error else "")
    return httpx.Response(200, headers={"Content-Type": "text/event-stream"},
                          text=f"data: {data}\n\n{error}data: [DONE]\n\n")


def thinking_profile():
    configured = profile()
    return configured.model_copy(update={"endpoint": configured.endpoint.model_copy(update={
        "base_url": "http://localhost:8888/v1",
    })})


@pytest.mark.parametrize("failure", [None, "http_rejection", "reported_error"])
async def test_production_story_streaming_factory_accounts_for_wire_request(monkeypatch, failure):
    payloads = []
    offline = OfflineStoryClient()

    async def provider(request):
        assert request.url.path == "/v1/chat/completions"
        payload = json.loads(request.content)
        payloads.append(payload)
        if failure == "http_rejection" and len(payloads) == 1:
            return httpx.Response(422, json={"error": "seed is unsupported"})
        # An unintended fallback would get valid structured output.
        raw = await offline.generate(payload["messages"], response_instruction=None)
        return completion(raw, stream=True, reported_error=failure == "reported_error")

    init = SingleAttemptClient.__init__

    def mock_init(self, llm):
        init(self, llm, transport=httpx.MockTransport(provider))

    monkeypatch.setattr(SingleAttemptClient, "__init__", mock_init)
    interactive_cache = {("http://other.test/v1", "other-model")}
    monkeypatch.setattr(OpenAICompatibleClient, "_unsupported_seed_endpoints", interactive_cache)
    result = (await BenchmarkRunner(ROOT).run(thinking_profile(), [QUALITY_STORY_CASE_ID]))["cases"][0]
    assert interactive_cache == {("http://other.test/v1", "other-model")}
    assert len(payloads) == 1
    payload = payloads[0]
    assert payload["stream"] is True
    assert result["generationTransport"] == result["settings"]["transport"] == "streaming"
    assert payload["seed"] == 1
    assert payload["model"] == "planner"
    assert payload["response_format"] == RESPONSE_FORMAT
    assert payload["chat_template_kwargs"] == {"thinking": True, "enable_thinking": True}
    assert payload["stream_options"] == {"include_usage": True}
    assert result["effectiveRequest"] == {k: v for k, v in payload.items() if k != "messages"}
    assert result["modelInput"]["system"] == payload["messages"][0]["content"]
    assert result["modelInput"]["user"] == payload["messages"][1]["content"]
    assert result["requestAccounting"] == {
        "evidence": "http_dispatch", "attemptCount": 1, "logicalInvocationCount": 1,
        "blockedDispatchCount": 0, "requestedSeed": 1,
        "attempts": [{"seedIncluded": True, "requestParameters": result["effectiveRequest"]}],
    }
    assert result["provider"]["generationCompleted"] == (failure is None)
    assert result["provider"]["requestDurationMs"] >= 0
    if failure:
        assert result["status"] == "error"
        is_http = failure == "http_rejection"
        assert result["error"]["category"] == ("provider_http" if is_http else "provider_reported")
        assert result["error"]["upstreamStatus"] == (422 if is_http else None)
        assert result["seed"]["status"] == ("rejected" if is_http else "not_confirmed")
        assert "SYNTHETIC_PRIVATE" not in json.dumps(result)
        assert result["seed"]["effective"] is None
        assert result["rawModelOutput"] is None
    else:
        assert result["status"] == "completed"
        assert result["seed"]["status"] == "accepted_by_provider"
        assert result["seed"]["effective"] == 1
        assert result["provider"]["usage"] == USAGE


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("rejection", [None, "seed is unsupported", "Unsupported parameter chat_template_kwargs"])
async def test_strict_wire_payload_and_warmed_interactive_cache(monkeypatch, stream, rejection):
    settings = BenchmarkRunner(ROOT)._story_settings(thinking_profile())
    key = (settings.endpoint.base_url, settings.selected_model_id)
    unrelated = ("http://other.test/v1", "other-model")
    cache = {key, unrelated}
    monkeypatch.setattr(OpenAICompatibleClient, "_unsupported_seed_endpoints", cache)
    payloads = []

    def provider(request):
        payloads.append(json.loads(request.content))
        if rejection and len(payloads) == 1:
            return httpx.Response(422, json={"error": rejection})
        return completion("{}", stream=stream)

    wrapped = SingleAttemptClient(settings, httpx.MockTransport(provider))
    async with RecordingClient(wrapped, [], settings) as recorder:
        generate = recorder.generate_streamed if stream else recorder.generate
        if rejection:
            with pytest.raises(LLMBackendError) as raised:
                await generate(MESSAGES, response_instruction=None, response_format=RESPONSE_FORMAT)
            assert raised.value.upstream_status == 422
        else:
            assert await generate(MESSAGES, response_instruction=None, response_format=RESPONSE_FORMAT) == "{}"
        assert require_single_recorded_request([recorder]) is recorder
        assert recorder.payload == payloads[0] == {
            "model": "planner", "messages": MESSAGES, "temperature": 0.4, "max_tokens": settings.max_tokens,
            "stream": stream, "response_format": RESPONSE_FORMAT, "seed": 1,
            "chat_template_kwargs": {"thinking": True, "enable_thinking": True},
            **({"stream_options": {"include_usage": True}} if stream else {}),
        }
        wrapped.last_payload["messages"][0]["content"] = "changed later"
        wrapped.last_payload.pop("seed")
        assert recorder.payload == payloads[0]
        assert recorder.payload["messages"] == MESSAGES
        assert len(payloads) == 1
        assert not wrapped.seed_known_unsupported
        assert not wrapped.seed_unsupported
        assert not wrapped.compatibility_fallback
    assert cache == {key, unrelated}


@pytest.mark.parametrize("stream", [False, True])
async def test_unseeded_strict_dispatch_remains_unseeded(stream):
    settings = BenchmarkRunner(ROOT)._story_settings(profile()).model_copy(update={
        "seed_mode": SeedMode.BACKEND_DEFAULT, "fixed_seed": None, "seed": None,
    })

    def provider(request):
        assert "seed" not in json.loads(request.content)
        return completion("{}", stream=stream)

    async with RecordingClient(SingleAttemptClient(settings, httpx.MockTransport(provider)), [], settings) as recorder:
        generate = recorder.generate_streamed if stream else recorder.generate
        await generate(MESSAGES)
        assert "seed" not in require_single_recorded_request([recorder]).payload


async def test_dispatch_gate_distinguishes_construction_serialization_and_multiple_sends():
    settings = BenchmarkRunner(ROOT)._story_settings(profile())
    payloads = []

    def provider(request):
        payloads.append(json.loads(request.content))
        return completion("{}", stream=False)

    def recorder(client_type=SingleAttemptClient):
        return RecordingClient(client_type(settings, httpx.MockTransport(provider)), [], settings)

    async with recorder() as first, recorder() as second:
        with pytest.raises(RecordingCaptureError, match="zero HTTP dispatch attempts"):
            require_single_recorded_request([first, second])
        with pytest.raises(TypeError, match="not JSON serializable"):
            await first.generate([{"role": "user", "content": object()}])
        assert first.logical_invocations == 1
        assert first.wrapped.last_payload is not None
        assert first.payload is None
        assert payloads == []
        with pytest.raises(RecordingCaptureError, match="zero HTTP dispatch attempts"):
            require_single_recorded_request([first, second])
    async with recorder() as first, recorder() as second:
        await first.generate(MESSAGES)
        assert require_single_recorded_request([first, second]) is first
        await second.generate(MESSAGES)
        with pytest.raises(RecordingCaptureError, match="2 HTTP dispatch attempts"):
            require_single_recorded_request([first, second])
        with pytest.raises(RecordingCaptureError, match="blocked a second"):
            await first.generate(MESSAGES)
        assert len(payloads) == 2
        assert first.logical_invocations == 2
        with pytest.raises(RecordingCaptureError, match="blocked a second"):
            require_single_recorded_request([first])


async def test_gate_counts_multiple_actual_payloads_from_one_recorder():
    settings = BenchmarkRunner(ROOT)._story_settings(profile())
    wire = []

    def provider(request):
        wire.append(json.loads(request.content))
        return completion("{}", stream=False)

    async with RecordingClient(SingleAttemptClient(settings, httpx.MockTransport(provider)), [], settings) as recorder:
        await recorder.generate(MESSAGES)
        # Simulate a broken guard, not a new recorder or a new logical operation.
        recorder.capture.budget.attempts = 0
        await recorder.generate(MESSAGES)
        assert len(wire) == 2
        with pytest.raises(RecordingCaptureError, match="2 HTTP dispatch attempts"):
            require_single_recorded_request([recorder])


async def test_capture_detects_noncanonical_wire_payload():
    settings = BenchmarkRunner(ROOT)._story_settings(profile())
    payloads = []

    class NoncanonicalClient(SingleAttemptClient):
        async def _request(self, method, path, **kwargs):
            payload = deepcopy(kwargs["json"])
            del payload["seed"]
            return await super()._request(method, path, json=payload)

    def provider(request):
        payloads.append(json.loads(request.content))
        return completion("{}", stream=False)

    async with RecordingClient(NoncanonicalClient(settings, httpx.MockTransport(provider)), [], settings) as recorder:
        await recorder.generate(MESSAGES)
        assert recorder.payload == payloads[0]
        assert "seed" not in recorder.payload
        with pytest.raises(RecordingCaptureError, match="ambiguous request capture"):
            require_single_recorded_request([recorder])


async def test_strict_dispatch_refuses_to_capture_ahead_of_another_http_hook():
    settings = BenchmarkRunner(ROOT)._story_settings(profile())

    def provider(_request):
        pytest.fail("the request should not reach the transport")

    async def later_hook(_request):
        pytest.fail("a hook after dispatch capture would make the evidence ambiguous")

    wrapped = SingleAttemptClient(settings, httpx.MockTransport(provider))
    wrapped.client.event_hooks["request"].append(later_hook)
    async with RecordingClient(wrapped, [], settings) as recorder:
        with pytest.raises(RecordingCaptureError, match="final HTTP request hook"):
            await recorder.generate(MESSAGES)
        assert recorder.payload is None
        assert not recorder.capture.payloads


async def test_offline_invocations_are_not_http_evidence():
    result = (await BenchmarkRunner(ROOT, OfflineStoryClient()).run(profile(), [QUALITY_STORY_CASE_ID]))["cases"][0]
    assert result["status"] == "completed"
    assert result["requestAccounting"]["evidence"] == "offline_logical"
    assert result["requestAccounting"]["attemptCount"] is None
    assert result["requestAccounting"]["logicalInvocationCount"] == 1

    unobservable = OfflineStoryClient()
    unobservable.benchmark_offline_stub = False
    result = (await BenchmarkRunner(ROOT, unobservable).run(profile(), [QUALITY_STORY_CASE_ID]))["cases"][0]
    assert result["error"]["type"] == "benchmark_instrumentation"
    assert result["requestAccounting"]["evidence"] == "unobservable"
    assert result["requestAccounting"]["attemptCount"] is None
    assert not unobservable.calls


@pytest.mark.parametrize("stream", [False, True])
async def test_strict_transport_failure_counts_once_without_retry(stream):
    settings = BenchmarkRunner(ROOT)._story_settings(profile())
    calls = []

    def provider(request):
        calls.append(request)
        raise httpx.ConnectError("Mock connection failure", request=request)

    wrapped = SingleAttemptClient(settings, httpx.MockTransport(provider))
    async with RecordingClient(wrapped, [], settings) as recorder:
        generate = recorder.generate_streamed if stream else recorder.generate
        with pytest.raises(LLMBackendError) as raised:
            await generate(MESSAGES)
        assert raised.value.category == "provider_connection"
        assert require_single_recorded_request([recorder]) is recorder
        assert recorder.payload["seed"] == 1
        assert not recorder.completed_generation
    assert len(calls) == 1 and wrapped.client.is_closed


async def test_cancelled_strict_stream_closes_upstream_without_retry():
    settings = BenchmarkRunner(ROOT)._story_settings(profile())
    started = asyncio.Event()
    calls = []
    closed = []

    class WaitingStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            started.set()
            await asyncio.Event().wait()
            yield b""

        async def aclose(self):
            closed.append(True)

    def provider(request):
        calls.append(request)
        return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, stream=WaitingStream())

    wrapped = SingleAttemptClient(settings, httpx.MockTransport(provider))
    async with RecordingClient(wrapped, [], settings) as recorder:
        task = asyncio.create_task(recorder.generate_streamed(MESSAGES))
        await asyncio.wait_for(started.wait(), timeout=3)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert require_single_recorded_request([recorder]) is recorder
        assert not recorder.completed_generation
    assert len(calls) == 1 and closed == [True] and wrapped.client.is_closed


@pytest.mark.parametrize("failure", [None, "rejected", "ambiguous", "reported_error"])
async def test_stress_phase_budgets_precede_fixture_apply(monkeypatch, failure):
    monkeypatch.setattr(OfflineStressClient, "calls", [])
    wire, applied = [], []
    apply = story_benchmark.DeterministicStoryProjectStore.apply_story_plan_next

    def apply_spy(self, project_id, plan):
        applied.append(plan)
        return apply(self, project_id, plan)

    monkeypatch.setattr(story_benchmark.DeterministicStoryProjectStore, "apply_story_plan_next", apply_spy)
    original_plan = story_benchmark.plan_next
    if failure == "ambiguous":
        async def repeat_phase_c(store, project_id, request, factory):
            plan = await original_plan(store, project_id, request, factory)
            if len(wire) == 3:
                # A blocked second attempt invalidates the phase even if the
                # caller catches the instrumentation exception and returns a plan.
                with pytest.raises(RecordingCaptureError, match="blocked a second"):
                    await original_plan(store, project_id, request, factory)
            return plan
        monkeypatch.setattr(story_benchmark, "plan_next", repeat_phase_c)

    async def provider(request):
        payload = json.loads(request.content)
        wire.append(payload)
        if failure == "rejected" and len(wire) == 3:
            return httpx.Response(422, json={"error": "seed is unsupported"})
        stub = OfflineStressClient(None)
        raw = await stub.generate(payload["messages"], response_instruction=None)
        reported_error = failure == "reported_error" and len(wire) == 3
        return completion(raw, stream=payload["stream"], reported_error=reported_error)

    def factory(settings):
        return OpenAICompatibleClient(settings, httpx.MockTransport(provider))

    run = await BenchmarkRunner(ROOT, factory).run(_profile(), ["story-longform-stress"], "story-longform-stress")
    case = run["cases"][0]
    assert all(payload["seed"] == 1 for payload in wire)
    assert all(phase["requestAccounting"]["attemptCount"] == 1 for phase in case["phaseEvidence"])
    if failure is None:
        assert case["status"] == "completed"
        assert len(case["phaseEvidence"]) == len(wire) == 8
        assert len(applied) == 6
    else:
        assert case["status"] == "error"
        assert case["completedPhases"] == ["Phase A", "Phase B"]
        assert case["failedPhase"] == "Phase C"
        assert len(wire) == 3 and len(applied) == 2
        evidence = case["failedPhaseEvidence"]
        assert evidence["requestAccounting"]["attemptCount"] == 1
        assert evidence["requestAccounting"]["blockedDispatchCount"] == (failure == "ambiguous")
        assert evidence["error"]["category"] == {
            "rejected": "provider_http", "ambiguous": "benchmark_instrumentation", "reported_error": "provider_reported",
        }[failure]
        if failure == "reported_error":
            assert evidence["rawModelOutput"] is None
            assert evidence["seed"]["status"] == "not_confirmed"
            assert evidence["effectiveRequest"] == {k: v for k, v in wire[2].items() if k != "messages"}
            assert "SYNTHETIC_PRIVATE" not in json.dumps(case)
        assert case["lastCanonicalGenerationCount"] == 9
