"""Capture structured service calls without replacing production assembly/parsing."""
import inspect
import json
import time
from copy import deepcopy
from dataclasses import dataclass
from typing import Any

import httpx

from miniconstruct.llm.client import LLMBackendError, OpenAICompatibleClient, _is_seed_rejection
from miniconstruct.llm.compatibility import build_generation_payload


class RecordingCaptureError(RuntimeError):
    """The benchmark cannot establish exactly one captured request."""


@dataclass
class SingleRequestBudget:
    """Shared across all clients constructed for one strict Story operation."""

    attempts: int = 0


class _DispatchCapture:
    def __init__(self, client: OpenAICompatibleClient, budget: SingleRequestBudget):
        self.budget = budget
        self.payloads: list[dict[str, Any] | None] = []
        self.mismatched = False
        self.client = client
        self.blocked = 0
        self.claimed = False
        client.client.event_hooks["request"].append(self.before_dispatch)

    async def before_dispatch(self, request: httpx.Request) -> None:
        if request.method != "POST" or not request.url.path.endswith("/chat/completions"):
            return
        if self.client.client.event_hooks["request"][-1:] != [self.before_dispatch]:
            raise RecordingCaptureError("Story benchmark capture must be the final HTTP request hook")
        if self.budget.attempts:
            self.blocked += 1
            raise RecordingCaptureError("Story benchmark blocked a second chat-completions dispatch")
        # HTTPX has already built and serialized the request. This hook immediately
        # precedes transport submission; it is not evidence of provider receipt.
        self.budget.attempts += 1
        try:
            payload = json.loads(request.content)
        except (ValueError, httpx.RequestNotRead):
            payload = None
        self.payloads.append(payload if isinstance(payload, dict) else None)
        self.mismatched = payload != self.client.last_payload


class SingleAttemptClient(OpenAICompatibleClient):
    """Use production assembly/parsing without interactive compatibility fallback."""

    _strict_generation = True

    def __init__(self, settings, transport=None):
        super().__init__(settings, transport)
        self.dispatch_capture = _DispatchCapture(self, SingleRequestBudget())


class RecordingClient:
    def __init__(self, wrapped: Any, raw_outputs: list[str], settings=None,
                 *, request_budget: SingleRequestBudget | None = None) -> None:
        self.wrapped = wrapped
        self.raw_outputs = raw_outputs
        self.settings = settings
        self._legacy_payload = None
        self.last_request_duration_ms = None
        self.logical_invocations = 0
        self.completed_generation = False
        self.seed_rejected = False
        self.capture = getattr(wrapped, "dispatch_capture", None) if isinstance(wrapped, OpenAICompatibleClient) else None
        self.offline_stub = getattr(wrapped, "benchmark_offline_stub", False) is True
        if request_budget is not None and isinstance(wrapped, OpenAICompatibleClient):
            # Also enforce policy for injected real clients (e.g. MockTransport).
            wrapped._strict_generation = True
            wrapped._seed_known_unsupported = wrapped.seed_known_unsupported = False
            wrapped.effective_seed = wrapped.settings.seed
            if self.capture is None:
                self.capture = wrapped.dispatch_capture = _DispatchCapture(wrapped, request_budget)
            elif self.capture.claimed or self.capture.payloads or self.capture.blocked:
                raise RecordingCaptureError("Story benchmark received an already-used strict client")
            self.capture.budget = request_budget
            self.capture.claimed = True

    @property
    def payload(self):
        if self.capture is not None:
            return self.capture.payloads[-1] if self.capture.payloads else None
        return self._legacy_payload

    async def __aenter__(self):
        await self.wrapped.__aenter__()
        return self

    async def __aexit__(self, *args):
        await self.wrapped.__aexit__(*args)

    def _finalize_request_capture(self, started):
        if self.capture is None:
            # Legacy non-strict suites and explicit offline stubs have no wire
            # evidence. Never edit the wrapped client's payload in place.
            final = getattr(self.wrapped, "last_payload", None)
            if final:
                self._legacy_payload = deepcopy(final)
            if self._legacy_payload is not None and (
                getattr(self.wrapped, "seed_unsupported", False)
                or getattr(self.wrapped, "seed_known_unsupported", False)
            ):
                self._legacy_payload.pop("seed", None)
        self.last_request_duration_ms = round((time.perf_counter() - started) * 1000, 2)

    async def _generate_wrapped(self, method, messages, *, response_instruction, response_format):
        try:
            parameters = inspect.signature(method).parameters
        except (TypeError, ValueError):
            parameters = {}
        kwargs = {"response_instruction": response_instruction}
        if "response_format" in parameters or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in parameters.values()):
            kwargs["response_format"] = response_format
        return await method(messages, **kwargs)

    async def _generate(self, messages, *, stream, response_instruction, response_format):
        self.logical_invocations += 1
        self.completed_generation = False
        if self.capture is None and self.settings is not None:
            self._legacy_payload, _ = build_generation_payload(
                self.settings, messages, stream=stream, response_instruction=response_instruction,
                response_format=response_format,
            )
        started = time.perf_counter()
        try:
            generate = getattr(self.wrapped, "generate_streamed", None) if stream else None
            if stream and self.capture is not None and generate is None:
                raise RecordingCaptureError("Story benchmark client cannot issue the configured streaming request")
            raw = await self._generate_wrapped(
                generate or self.wrapped.generate, messages,
                response_instruction=response_instruction, response_format=response_format,
            )
            self.completed_generation = True
        except LLMBackendError as exc:
            self.seed_rejected = bool(self.capture is not None and self.payload and "seed" in self.payload
                                      and _is_seed_rejection(exc, {"seed"}))
            raise
        finally:
            self._finalize_request_capture(started)
        self.raw_outputs.append(raw)
        return raw

    async def generate(self, messages, *, response_instruction=None, response_format=None):
        return await self._generate(messages, stream=False, response_instruction=response_instruction,
                                    response_format=response_format)

    async def generate_streamed(self, messages, *, response_instruction=None, response_format=None):
        return await self._generate(messages, stream=True, response_instruction=response_instruction,
                                    response_format=response_format)

    def __getattr__(self, name):
        return getattr(self.wrapped, name)


def require_single_recorded_request(recorders: list[RecordingClient]) -> RecordingClient:
    dispatches = [recorder for recorder in recorders if recorder.capture is not None
                  for _ in recorder.capture.payloads]
    logical = [recorder for recorder in recorders if recorder.capture is None
               for _ in range(recorder.logical_invocations)]
    if any(recorder.capture is not None and recorder.capture.blocked for recorder in recorders):
        raise RecordingCaptureError("Story benchmark blocked a second chat-completions dispatch")
    if logical and (any(recorder.capture is not None for recorder in recorders)
                    or not all(recorder.offline_stub for recorder in logical)):
        raise RecordingCaptureError("Story benchmark has unobservable or mixed request accounting")
    evidence = dispatches or logical
    if len(evidence) != 1:
        count = len(evidence) or "zero"
        kind = "offline logical invocations" if logical else "HTTP dispatch attempts"
        raise RecordingCaptureError(f"Story benchmark instrumentation captured {count} {kind}; expected exactly one")
    recorder = evidence[0]
    if dispatches and (recorder.capture.mismatched or sum(r.logical_invocations for r in recorders) != 1):
        raise RecordingCaptureError("Story benchmark has ambiguous request capture or generation invocations")
    if not isinstance(recorder.payload, dict) or not isinstance(recorder.payload.get("messages"), list):
        raise RecordingCaptureError("Story benchmark could not capture the attempted request payload")
    return recorder
