from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from miniconstruct.llm.client import LLMBackendError, OpenAICompatibleClient
from miniconstruct.models.api import LLMSettings


def config() -> LLMSettings:
    return LLMSettings.model_validate(
        {"baseUrl": "http://local.test/v1", "model": "writer", "timeoutSeconds": 2}
    )


@pytest.mark.asyncio
async def test_standard_sse_multiple_deltas_done_and_harmless_chunks():
    observed = {}

    def handler(request: httpx.Request) -> httpx.Response:
        observed["body"] = request.content
        observed["read_timeout"] = request.extensions["timeout"]["read"]
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=(
                b'data: {"id":"x","choices":[{"delta":{"role":"assistant"}}]}\n\n'
                b': keepalive\n\n'
                b'data: not-json\n\n'
                b'data: {"error":null,"choices":[]}\n\n'
                b'data: {"error":{},"usage":{"total_tokens":10}}\n\n'
                b'data: {"error":false,"choices":[{"delta":{"reasoning_content":"thinking"}}]}\n\n'
                b'data: {"error":{"progress":50}}\n\n'
                b'data: {"choices":[{"delta":{"content":"subject_"}}]}\n\n'
                b'data: {"choices":[{"delta":{"content":"definitions:"},"finish_reason":null}]}\n\n'
                b'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\n'
                b'data: [DONE]\n\n'
                b'data: {"choices":[{"delta":{"content":"ignored"}}]}\n\n'
            ),
        )

    async with OpenAICompatibleClient(config(), httpx.MockTransport(handler)) as client:
        deltas = [delta async for delta in client.stream_generate([{"role": "user", "content": "go"}])]

    assert deltas == ["subject_", "definitions:"]
    assert "".join(deltas) == "subject_definitions:"
    assert b'"stream":true' in observed["body"]
    assert observed["read_timeout"] is None


@pytest.mark.asyncio
async def test_stream_http_error_before_first_token():
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(503, content=b"")

    async with OpenAICompatibleClient(config(), httpx.MockTransport(handler)) as client:
        with pytest.raises(LLMBackendError, match="HTTP 503"):
            _ = [delta async for delta in client.stream_generate([{"role": "user", "content": "go"}])]


class FailingStream(httpx.AsyncByteStream):
    def __init__(self) -> None:
        self.closed = False

    async def __aiter__(self):
        yield b'data: {"choices":[{"delta":{"content":"partial"}}]}\n\n'
        raise httpx.ReadError("backend disconnected")

    async def aclose(self) -> None:
        self.closed = True


@pytest.mark.asyncio
async def test_failure_after_partial_output_closes_stream():
    stream = FailingStream()

    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=stream)

    received = []
    async with OpenAICompatibleClient(config(), httpx.MockTransport(handler)) as client:
        with pytest.raises(LLMBackendError, match="ended unexpectedly"):
            async for delta in client.stream_generate([{"role": "user", "content": "go"}]):
                received.append(delta)
    assert received == ["partial"]
    assert stream.closed


class WaitingStream(httpx.AsyncByteStream):
    def __init__(self) -> None:
        self.first_sent = asyncio.Event()
        self.closed = False

    async def __aiter__(self):
        yield b'data: {"choices":[{"delta":{"content":"partial"}}]}\n\n'
        self.first_sent.set()
        await asyncio.Event().wait()

    async def aclose(self) -> None:
        self.closed = True


@pytest.mark.asyncio
async def test_downstream_task_cancellation_closes_upstream_response():
    stream = WaitingStream()

    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=stream)

    async with OpenAICompatibleClient(config(), httpx.MockTransport(handler)) as client:
        async def consume() -> None:
            async for _ in client.stream_generate([{"role": "user", "content": "go"}]):
                pass

        task = asyncio.create_task(consume())
        await stream.first_sent.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert stream.closed


@pytest.mark.asyncio
async def test_generate_streamed_joins_content_ignores_reasoning_and_preserves_usage():
    observed = {}

    def handler(request: httpx.Request) -> httpx.Response:
        observed["payload"] = json.loads(request.content)
        first = json.dumps({"choices": [{"delta": {"reasoning_content": "hidden"}}]})
        second = json.dumps({"choices": [{"delta": {"content": ' {"ok":'}}]})
        third = json.dumps({
            "choices": [{"delta": {"content": "true} "}}],
            "usage": {"prompt_tokens": 2, "completion_tokens": 3, "total_tokens": 5},
        })
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=(f"data: {first}\n\ndata: {second}\n\ndata: {third}\n\ndata: [DONE]\n\n").encode(),
        )

    async with OpenAICompatibleClient(config(), httpx.MockTransport(handler)) as client:
        result = await client.generate_streamed(
            [{"role": "system", "content": "Return JSON."}, {"role": "user", "content": "go"}],
            response_instruction=None,
        )

    assert result == '{"ok":true}'
    assert client.last_usage == {"prompt_tokens": 2, "completion_tokens": 3, "total_tokens": 5}
    assert observed["payload"]["stream"] is True
    assert "Do not use extended reasoning" not in json.dumps(observed["payload"])


@pytest.mark.asyncio
async def test_generate_streamed_accepts_explicit_json_response_and_uses_read_timeout():
    observed = {}

    def handler(request: httpx.Request) -> httpx.Response:
        observed["read_timeout"] = request.extensions["timeout"]["read"]
        return httpx.Response(
            200,
            headers={"content-type": "application/json; charset=utf-8"},
            json={
                "choices": [{"message": {"reasoning_content": "hidden", "content": " final "}}],
                "usage": {"total_tokens": 4},
            },
        )

    async with OpenAICompatibleClient(config(), httpx.MockTransport(handler)) as client:
        result = await client.generate_streamed([{"role": "user", "content": "go"}])

    assert result == "final"
    assert observed["read_timeout"] == 2.0


@pytest.mark.asyncio
@pytest.mark.parametrize("prefix,terminator", [
    ("", "\n\ndata: [DONE]\n\n"),
    ('data: {"choices":[{"delta":{"content":"partial"}}]}\n\n', "\n\ndata: [DONE]\n\n"),
    ('data: {"choices":[{"delta":{"content":"partial"}}]}\n\n', ""),
])
async def test_explicit_sse_error_is_terminal(prefix, terminator):
    calls = []

    class ErrorStream(httpx.AsyncByteStream):
        closed = False

        async def __aiter__(self):
            yield (prefix + 'data: {"error":{"message":"SYNTHETIC_PRIVATE","code":"failure"}}' + terminator).encode()

        async def aclose(self):
            self.closed = True

    stream = ErrorStream()

    def handler(request):
        calls.append(request)
        return httpx.Response(200, stream=stream)

    async with OpenAICompatibleClient(config(), httpx.MockTransport(handler)) as client:
        with pytest.raises(LLMBackendError) as error:
            await client.generate_streamed([{"role": "user", "content": "go"}])
        assert stream.closed
    assert error.value.category == "provider_reported"
    assert error.value.upstream_status is None
    assert "SYNTHETIC_PRIVATE" not in error.value.safe_message
    assert len(calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [{"type": "failed"}, {"code": 123}, {"code": "failed"}])
@pytest.mark.parametrize("stream", [False, True])
async def test_success_status_json_error_is_not_a_completion(error, stream):
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(200, json={"error": error, "choices": [{"message": {"content": "partial"}}]})

    async with OpenAICompatibleClient(config(), httpx.MockTransport(handler)) as client:
        generate = client.generate_streamed if stream else client.generate
        with pytest.raises(LLMBackendError) as raised:
            await generate([{"role": "user", "content": "go"}])
    assert len(calls) == 1
    assert raised.value.category == "provider_reported"
    assert raised.value.upstream_status is None


@pytest.mark.asyncio
@pytest.mark.parametrize("chunk_size,expected_chunks", [(128, 4), (1024, 1)])
async def test_streaming_http_error_reads_only_bounded_prefix(chunk_size, expected_chunks):
    class LargeErrorStream(httpx.AsyncByteStream):
        count = 0
        closed = False

        async def __aiter__(self):
            for _ in range(8192):
                self.count += 1
                yield b"SYNTHETIC_PRIVATE\xff".ljust(chunk_size, b"x")

        async def aclose(self):
            self.closed = True

    stream = LargeErrorStream()
    transport = httpx.MockTransport(lambda _: httpx.Response(503, stream=stream))
    async with OpenAICompatibleClient(config(), transport) as client:
        with pytest.raises(LLMBackendError) as raised:
            await client.generate_streamed([{"role": "user", "content": "go"}])
        assert stream.closed
    error = raised.value
    assert stream.count == expected_chunks
    assert len(str(error).split(": ", 1)[1]) == 500
    assert "\ufffd" in str(error)
    assert error.safe_message == "LLM endpoint returned HTTP 503."
    assert (error.category, error.status_code, error.upstream_status) == ("provider_http", 502, 503)
