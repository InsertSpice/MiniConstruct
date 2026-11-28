from __future__ import annotations

import asyncio
import base64
from io import BytesIO
import json

import httpx
import pytest
from PIL import Image
from fastapi.testclient import TestClient

from miniconstruct.app import app
from miniconstruct.api.routes import stream_generation_events
from miniconstruct.llm.client import LLMBackendError, OpenAICompatibleClient
from miniconstruct.llm.client import LLMStreamEvent
from miniconstruct.models.api import GenerationRequest


def request_for(workspace, variations: int = 1) -> GenerationRequest:
    workspace = workspace.model_copy(update={"variations": variations})
    return GenerationRequest.model_validate({
        "workspace": workspace.model_dump(mode="json", by_alias=True),
        "llm": {"baseUrl": "http://local.test/v1", "model": "writer"},
    })


def decode_event(raw: str) -> tuple[str, dict]:
    lines = raw.strip().splitlines()
    return lines[0].split(":", 1)[1].strip(), json.loads(lines[1].split(":", 1)[1].strip())


class FakeClient:
    def __init__(self, _, scripts=None) -> None:
        self.scripts = scripts or [["subject_", "definitions:"]]
        self.calls = 0
        self.closed = False

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        self.closed = True

    async def stream_generate(self, _):
        script = self.scripts[self.calls]
        self.calls += 1
        for item in script:
            if isinstance(item, Exception):
                raise item
            yield item


@pytest.mark.asyncio
async def test_start_diagnostics_show_canonical_and_transmitted_picture_sizes(workspace_factory, image_asset_factory):
    asset = image_asset_factory(role="general_visual")
    source = BytesIO()
    Image.new("RGB", (1536, 1536), (20, 40, 60)).save(source, "PNG")
    asset.image.data_url = "data:image/png;base64," + base64.b64encode(source.getvalue()).decode()
    asset.image.width = asset.image.height = 1536
    request = request_for(workspace_factory(mode="Ref2VA", assets=[asset]))
    request.llm.supports_vision = True
    events = [decode_event(raw) async for raw in stream_generation_events(request, lambda _: FakeClient(None))]
    diagnostics = next(data["diagnostics"] for event, data in events if event == "start")
    assert diagnostics["imageDimensions"] == [{"width": 1536, "height": 1536}]
    assert diagnostics["sentVisionImages"][0]["width"] == 768
    assert diagnostics["sentVisionImages"][0]["height"] == 768
    assert diagnostics["sentVisionEncodedBytes"] == diagnostics["sentVisionImages"][0]["encodedBytes"]
    assert diagnostics["sentVisionEncodedBytes"] < len(source.getvalue())
    assert len(diagnostics["fingerprint"]) == 64


@pytest.mark.asyncio
async def test_route_distinguishes_variations_and_validates_completions(workspace_factory):
    fake = FakeClient(None, [["one"], ["two", "!"]])
    events = [decode_event(raw) async for raw in stream_generation_events(
        request_for(workspace_factory(), 2), lambda _: fake
    )]
    deltas = [data for event, data in events if event == "delta"]
    completes = [data for event, data in events if event == "complete"]
    assert deltas == [
        {"variation": 0, "text": "one"},
        {"variation": 1, "text": "two"},
        {"variation": 1, "text": "!"},
    ]
    assert [item["prompt"] for item in completes] == ["one", "two!"]
    assert all("validation" in item for item in completes)
    assert events[-1] == ("done", {"variations": 2})
    assert fake.closed


@pytest.mark.asyncio
async def test_route_preserves_partial_and_does_not_complete_on_error(workspace_factory):
    fake = FakeClient(None, [["partial", LLMBackendError("lost stream")]])
    events = [decode_event(raw) async for raw in stream_generation_events(
        request_for(workspace_factory()), lambda _: fake
    )]
    assert any(event == "delta" and data["text"] == "partial" for event, data in events)
    assert any(event == "error" and data["partial"] for event, data in events)
    assert not any(event in {"complete", "done"} for event, _ in events)
    assert fake.closed


@pytest.mark.asyncio
async def test_http_backend_error_before_content_is_not_validated_as_empty(workspace_factory):
    transport = httpx.MockTransport(lambda request: httpx.Response(
        500, text="SYNTHETIC_PRIVATE: System message must be at the beginning.", request=request,
    ))
    events = [decode_event(raw) async for raw in stream_generation_events(
        request_for(workspace_factory()), lambda settings: OpenAICompatibleClient(settings, transport),
    )]
    errors = [data for event, data in events if event == "error"]
    assert errors and errors[0]["message"] == "LLM endpoint returned HTTP 500."
    assert "SYNTHETIC_PRIVATE" not in json.dumps(events)
    assert not errors[0]["partial"]
    assert not any(event == "complete" for event, _ in events)
    assert not any(data.get("validation", {}).get("findings", [{}])[0].get("code") == "empty" for event, data in events if event == "complete")


class CancellableClient(FakeClient):
    async def stream_generate(self, _):
        self.calls += 1
        try:
            yield "partial"
            await asyncio.Event().wait()
        finally:
            self.upstream_closed = True


@pytest.mark.asyncio
async def test_route_cancellation_stops_remaining_variations_and_cleans_up(workspace_factory):
    fake = CancellableClient(None)
    generator = stream_generation_events(request_for(workspace_factory(), 2), lambda _: fake)
    while True:
        event, _ = decode_event(await anext(generator))
        if event == "delta":
            break
    pending = asyncio.create_task(anext(generator))
    await asyncio.sleep(0)
    pending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await pending
    assert fake.calls == 1
    assert fake.upstream_closed
    assert fake.closed


class ReasoningClient(FakeClient):
    async def stream_events(self, _):
        yield LLMStreamEvent("metadata")
        yield LLMStreamEvent("reasoning", "private analysis")
        yield LLMStreamEvent("content", "final prompt")
        yield LLMStreamEvent("usage", usage={"prompt_tokens": 77, "completion_tokens": 4})


@pytest.mark.asyncio
async def test_route_reports_reasoning_timing_without_putting_it_in_prompt(workspace_factory):
    fake = ReasoningClient(None)
    events = [decode_event(raw) async for raw in stream_generation_events(
        request_for(workspace_factory()), lambda _: fake
    )]
    reasoning = [data for event, data in events if event == "reasoning"]
    deltas = [data["text"] for event, data in events if event == "delta"]
    complete = next(data for event, data in events if event == "complete")
    start = next(data for event, data in events if event == "start")
    assert reasoning == [{"variation": 0, "characterCount": len("private analysis")}]
    assert deltas == ["final prompt"]
    assert complete["prompt"] == "final prompt"
    assert "private analysis" not in json.dumps(events)
    assert complete["metrics"]["firstReasoningMs"] is not None
    assert complete["metrics"]["firstContentMs"] is not None
    assert complete["metrics"]["usage"]["prompt_tokens"] == 77
    assert len(start["diagnostics"]["fingerprint"]) == 64


class CancellableReasoningClient(FakeClient):
    async def stream_events(self, _):
        try:
            yield LLMStreamEvent("reasoning", "private partial thought")
            await asyncio.Event().wait()
        finally:
            self.upstream_closed = True


@pytest.mark.asyncio
async def test_cancellation_during_reasoning_never_creates_prompt_completion(workspace_factory):
    fake = CancellableReasoningClient(None)
    generator = stream_generation_events(request_for(workspace_factory(), 2), lambda _: fake)
    observed = []
    while True:
        decoded = decode_event(await anext(generator))
        observed.append(decoded)
        if decoded[0] == "reasoning":
            break
    observed.append(decode_event(await anext(generator)))  # reasoning milestone metrics
    pending = asyncio.create_task(anext(generator))
    await asyncio.sleep(0)
    pending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await pending
    assert fake.upstream_closed and fake.closed
    assert not any(event in {"delta", "complete", "done"} for event, _ in observed)


def test_generate_stream_validation_returns_bounded_field_diagnostics():
    client = TestClient(app)
    response = client.post("/api/generate-stream", json={
        "workspace": {"mode": "T2VA", "creativeRequest": "", "image": "data:image/png;base64,secret-pixels"},
        "llm": {"baseUrl": "not-a-url", "model": "writer", "apiKey": "secret-key"},
    })
    assert response.status_code == 422
    detail = response.json()["detail"]
    assert detail["code"] == "generation_request_invalid" and detail["fields"]
    assert "secret-key" not in response.text and "secret-pixels" not in response.text


@pytest.mark.asyncio
@pytest.mark.parametrize("partial", [False, True])
async def test_production_streamed_provider_error_is_not_a_completed_prompt(workspace_factory, partial):
    calls = []

    def handler(request):
        calls.append(request)
        content = 'data: {"choices":[{"delta":{"content":"partial prompt"}}]}\n\n' if partial else ""
        return httpx.Response(200, text=content + 'data: {"error":{"message":"SYNTHETIC_PRIVATE"}}\n\ndata: [DONE]\n\n')

    transport = httpx.MockTransport(handler)
    events = [decode_event(raw) async for raw in stream_generation_events(
        request_for(workspace_factory()), lambda settings: OpenAICompatibleClient(settings, transport),
    )]
    assert [data["text"] for event, data in events if event == "delta"] == (["partial prompt"] if partial else [])
    assert [data["partial"] for event, data in events if event == "error"] == [partial]
    assert "SYNTHETIC_PRIVATE" not in json.dumps(events)
    assert not any(event in {"complete", "done"} for event, _ in events)
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_provider_error_in_later_variation_preserves_earlier_completion(workspace_factory):
    calls = []

    def handler(request):
        calls.append(request)
        content = b'data: {"choices":[{"delta":{"content":"first prompt"}}]}\n\n'
        failure = b'data: {"error":{"message":"seed is unsupported"}}\n\n'
        return httpx.Response(200, content=(content if len(calls) == 1 else failure) + b'data: [DONE]\n\n')

    events = [decode_event(raw) async for raw in stream_generation_events(
        request_for(workspace_factory(), 3),
        lambda settings: OpenAICompatibleClient(settings, httpx.MockTransport(handler)),
    )]
    assert [(data["variation"], data["prompt"]) for event, data in events if event == "complete"] == [(0, "first prompt")]
    assert events[-1] == ("error", {
        "variation": 1, "message": "The LLM provider reported an error in its response.", "partial": False,
    })
    assert not any(event == "done" for event, _ in events)
    assert len(calls) == 2
