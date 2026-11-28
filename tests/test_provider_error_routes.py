"""Provider-free public diagnostics through production routes and the HTTPX client."""
from __future__ import annotations

import httpx
import pytest
from fastapi.testclient import TestClient

from miniconstruct.api.routes import _http_error
from miniconstruct.app import app
from miniconstruct.llm.client import LLMBackendError, OpenAICompatibleClient
from test_revision import revision_request
from test_story_initial_range import saved_story
from test_streaming_route import decode_event, request_for


PRIVATE = "SYNTHETIC_PRIVATE_PROVIDER_DETAIL"


def body(request):
    return request.model_dump(mode="json", by_alias=True)


@pytest.fixture
def wire(monkeypatch):
    calls = []
    init = OpenAICompatibleClient.__init__

    def install(handler):
        def mock_provider(request):
            calls.append(request)
            return handler(request)

        def mock_init(self, settings, transport=None):
            assert transport is None
            init(self, settings, transport=httpx.MockTransport(mock_provider))

        monkeypatch.setattr(OpenAICompatibleClient, "__init__", mock_init)
        return calls

    return install


def test_provider_http_diagnostic_is_safe_across_routes(wire, workspace_factory, monkeypatch, tmp_path, caplog):
    calls = wire(lambda _: httpx.Response(422, text=PRIVATE))
    store, project = saved_story(tmp_path, workspace_factory)
    monkeypatch.setenv("MINICONSTRUCT_PROJECTS_ROOT", str(store.root))
    request = request_for(workspace_factory())
    dialogue = request_for(workspace_factory(dialogue="Kent: Run.", dialogueLanguage="ja"))
    llm = body(request.llm)
    story_url = f"/api/projects/{project.project_id}/story-plan/build"

    with TestClient(app) as client:
        for path, payload in [
            ("/api/models", llm),
            ("/api/test-connection", llm),
            ("/api/generate", body(request)),
            ("/api/repair", {**body(request), "prompt": "invalid H3", "findings": []}),
            ("/api/dialogue/resolve", {"workspace": body(dialogue.workspace), "llm": llm}),
            (story_url, {"idea": "Continue.", "desiredGenerationCount": 3, "llm": llm}),
        ]:
            response = client.post(path, json=payload)
            assert response.status_code == 502, (path, response.text)
            assert response.json()["detail"] == "LLM endpoint returned HTTP 422."
        for path, payload in [
            ("/api/generate-stream", body(request)),
            ("/api/generate-stream", body(dialogue)),
            ("/api/revise-stream", body(revision_request(workspace_factory()))),
        ]:
            response = client.post(path, json=payload)
            assert response.status_code == 200, (path, response.text)
            events = [decode_event(raw) for raw in response.text.split("\n\n") if raw]
            assert events[-1][0] == "error"
            assert events[-1][1]["message"] == "LLM endpoint returned HTTP 422."
            assert events[-1][1]["partial"] is False
            assert not any(event in {"complete", "done"} for event, _ in events)
            assert PRIVATE not in response.text
    assert len(calls) == 9  # Unrelated 422s never trigger compatibility fallback.
    assert "category=provider_http" in caplog.text and "upstream_status=422" in caplog.text
    assert PRIVATE not in caplog.text


def test_connection_error_hides_low_level_text(wire, workspace_factory):
    def unreachable(request):
        raise httpx.ConnectError(PRIVATE, request=request)

    calls = wire(unreachable)
    request = request_for(workspace_factory())
    with TestClient(app) as client:
        response = client.post("/api/test-connection", json=body(request.llm))
    assert response.status_code == 502
    assert response.json()["detail"] == "Could not use the LLM endpoint (ConnectError)."
    assert len(calls) == 1


def test_failed_provider_revision_keeps_preview_only(wire, workspace_factory):
    calls = wire(lambda _: httpx.Response(200, text=(
        'data: {"choices":[{"delta":{"content":"[Shot 2] The cyclist sprints."}}]}\n\n'
        f'data: {{"error":{{"message":"{PRIVATE}"}}}}\n\ndata: [DONE]\n\n'
    )))
    request = revision_request(workspace_factory())
    with TestClient(app) as client:
        response = client.post("/api/revise-stream", json=body(request))
    assert response.status_code == 200
    events = [decode_event(raw) for raw in response.text.split("\n\n") if raw]
    assert [data["text"] for event, data in events if event == "delta"] == ["[Shot 2] The cyclist sprints."]
    assert events[-1] == ("error", {"message": "The LLM provider reported an error in its response.", "partial": True})
    assert not any(event in {"complete", "done"} for event, _ in events)
    assert PRIVATE not in response.text and len(calls) == 1


@pytest.mark.parametrize("kind", ["visible", "withheld", "schema"])
def test_story_malformed_model_output_retains_existing_visibility(wire, workspace_factory, monkeypatch, tmp_path, kind):
    raw = {
        "visible": "{broken",
        "withheld": "{broken data:image/png;base64," + PRIVATE,
        "schema": '{"items": 42, "' + PRIVATE + '": "invalid"}',
    }[kind]
    wire(lambda _: httpx.Response(200, json={"choices": [{"message": {"content": raw}}]}))
    store, project = saved_story(tmp_path, workspace_factory)
    monkeypatch.setenv("MINICONSTRUCT_PROJECTS_ROOT", str(store.root))
    root = f"/api/projects/{project.project_id}/story-plan"
    llm = body(request_for(workspace_factory()).llm)
    with TestClient(app) as client:
        response = client.post(root + "/build", json={"idea": "Continue.", "desiredGenerationCount": 3, "llm": llm})
    assert response.status_code == 502
    detail = response.json()["detail"]
    if kind == "withheld":
        assert detail["category"] == "story_json"
        assert detail["rawResponseWithheld"] is True and "rawResponse" not in detail
        assert PRIVATE not in response.text
    else:
        assert detail["rawResponse"] == raw
        assert detail["category"] == ("story_schema" if kind == "schema" else "story_json")
    assert PRIVATE not in detail["message"]
    assert len(detail["message"]) < 500


def test_provider_error_cannot_opt_in_to_public_raw_story_output():
    result = _http_error(LLMBackendError(PRIVATE, upstream_status=400, category="provider_http",
                                        safe_message="LLM endpoint returned HTTP 400.", raw_response=PRIVATE))
    assert result.status_code == 502
    assert result.detail == "LLM endpoint returned HTTP 400."
