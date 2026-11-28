from __future__ import annotations

import pytest
import asyncio
from fastapi import HTTPException
from starlette.requests import Request

from miniconstruct.api import routes
from miniconstruct.h3.prompt_text import mask_literal_text
from miniconstruct.h3.repair import assemble_repair_prompt
from miniconstruct.h3.validator import validate_prompt, validate_workspace_prompt
from miniconstruct.models.workspace import H3Mode, ReferenceAsset, ReferenceLayout
from miniconstruct.models.api import RepairRequest
from miniconstruct.llm.client import LLMBackendError


class RepairConnection:
    def __init__(self):
        self.messages = asyncio.Queue()
        self.waiting = asyncio.Event()
        self.request = Request({"type": "http"}, self.receive)

    async def receive(self):
        self.waiting.set()
        return await self.messages.get()

    def disconnect(self):
        self.messages.put_nowait({"type": "http.disconnect"})


def test_literal_mask_preserves_offsets_and_dialogue():
    source = '<Subject 1> says <d>Picture 8</d> and "Subject 9" near <Picture 1>.'
    masked = mask_literal_text(source)
    assert len(masked) == len(source)
    assert masked.index("<Picture 1>") == source.index("<Picture 1>")
    assert "Picture 8" not in masked and "Subject 9" not in masked


FOUR_SHOT_PROMPT = (
    "integrated_multimodal_description:\n"
    "[Shot 1] A cyclist says, <d>[English] Keep moving.</d>\n"
    "[Shot 2] At 00:01.000, the cyclist starts.\n"
    "[Shot 3] At 00:03.000, the cyclist accelerates.\n"
    "[Shot 4] At 09.000, the cyclist arrives.\n\n"
    "overall_soundscape:\nRain and distant traffic.\n\n"
    "non_diegetic_music:\nN/A"
)


def repair_request(workspace, prompt=FOUR_SHOT_PROMPT):
    return RepairRequest.model_validate({
        "workspace": workspace.model_dump(mode="json", by_alias=True),
        "llm": {"baseUrl": "http://local.test/v1", "model": "writer"},
        "prompt": prompt,
        "findings": [],
    })


def comparison_workspace(workspace_factory, image_asset_factory):
    first = image_asset_factory("identity-1", order=0)
    second = image_asset_factory("identity-2", order=1)
    second.subject_identity.subject_id = "subject-2"
    comparison = image_asset_factory("comparison", role="character_comparison_scale", order=2)
    comparison.comparison_subject_ids = ["subject-1", "subject-2"]
    return workspace_factory(
        mode="Ref2VA", shots=2, assets=[first, second, comparison],
        subjects=[{"id": "subject-1", "number": 1}, {"id": "subject-2", "number": 2}], nextSubjectNumber=3,
    )


def comparison_prompt(include_definition=True, include_retention=False, appears_in=False):
    definition = "<Picture 3> is the Character Comparison / Scale reference for\n<Subject 1> and <Subject 2>, establishing their visible relative height.\n" if include_definition else ""
    if appears_in:
        retention = "<Picture 3> (appears in [Shot 1], [Shot 2]): fully_preserved - retain the scale relationship.\n"
    elif include_retention:
        retention = "<Picture 3> (scale relationship between [Shot 1]-[Shot 3]): weak_reference - retain the scale relationship.\n"
    else:
        retention = ""
    return (
        "subject_definitions:\n"
        "<Subject 1> is defined by <Picture 1>.\n"
        "<Subject 2> is defined by <Picture 2>.\n"
        f"{definition}\n"
        "summary:\n[reference generation] Two subjects meet.\n\n"
        "retention_analysis:\n"
        "<Subject 1> (appears in [Shot 1]): fully_preserved - identity retained.\n"
        "<Subject 2> (appears in [Shot 2]): fully_preserved - identity retained.\n"
        f"{retention}\n"
        "detailed_description:\n"
        "[Shot 1] <Subject 1> enters.\n"
        "[Shot 2] At 00:03.000, <Subject 2> replies.\n\n"
        "overall_soundscape:\nQuiet room.\n\n"
        "non_diegetic_music:\nN/A"
    )


def identity_workspace(workspace_factory, image_asset_factory, *, sheet=False, multiple=False):
    first = image_asset_factory("identity-1", order=0)
    second = image_asset_factory("identity-2", order=1)
    second.subject_identity.subject_id = "subject-2"
    if sheet:
        first.subject_identity.layout = ReferenceLayout.REFERENCE_SHEET
    assets = [first, second]
    if multiple:
        third = image_asset_factory("identity-3", order=2)
        assets.append(third)
    return workspace_factory(
        mode="Ref2VA", assets=assets,
        subjects=[{"id": "subject-1", "number": 1}, {"id": "subject-2", "number": 2}], nextSubjectNumber=3,
    )


def identity_prompt(first="the woman in a red coat", second="the man with a blue scarf"):
    return (
        "subject_definitions:\n"
        f"<Subject 1> is {first}.\n"
        f"<Subject 2> is {second}.\n\n"
        "summary:\n[reference generation] They meet at the station.\n\n"
        "retention_analysis:\n<Subject 1> (appears in [Shot 1]): fully_preserved - identity retained.\n"
        "<Subject 2> (appears in [Shot 1]): fully_preserved - identity retained.\n\n"
        "detailed_description:\n[Shot 1] <Subject 1> waves to <Subject 2>.\n\n"
        "overall_soundscape:\nStation ambience.\n\nnon_diegetic_music:\nN/A"
    )


@pytest.mark.asyncio
async def test_repair_identity_provenance_without_provider(workspace_factory, image_asset_factory, monkeypatch):
    workspace = identity_workspace(workspace_factory, image_asset_factory)
    prompt = identity_prompt()
    initial = validate_workspace_prompt(prompt, workspace)
    assert [f.code for f in initial.findings].count("identity_reference_missing") == 2
    monkeypatch.setattr(routes, "OpenAICompatibleClient", lambda _: pytest.fail("provider constructed"))
    result = await routes.repair(repair_request(workspace, prompt), RepairConnection().request)
    assert "<Subject 1> is the woman in a red coat, shown in <Picture 1>." in result.prompt
    assert "<Subject 2> is the man with a blue scarf, shown in <Picture 2>." in result.prompt
    assert result.prompt.split("summary:", 1)[1] == prompt.split("summary:", 1)[1]
    assert result.validation.valid


@pytest.mark.asyncio
async def test_repair_observed_split_provenance_and_identity_retention(workspace_factory, image_asset_factory, monkeypatch):
    identity = image_asset_factory()
    identity.subject_identity.layout = ReferenceLayout.REFERENCE_SHEET
    workspace = workspace_factory(mode="Ref2VA", assets=[identity])
    prompt = identity_prompt(first="Alice, a 20-year-old girl with shoulder-length blonde hair tied with a black bow, blue eyes, fair skin")
    prompt = prompt.replace(
        "<Subject 1> is Alice, a 20-year-old girl with shoulder-length blonde hair tied with a black bow, blue eyes, fair skin.",
        "<Subject 1> is Alice, a 20-year-old girl with shoulder-length blonde hair tied with a black bow, blue eyes, fair skin.\n<Picture 1> provides the visual identity reference for <Subject 1>.",
    ).replace(
        "retention_analysis:\n<Subject 1>",
        "retention_analysis:\n<Picture 1> (identity provenance): weak_reference - used to establish\n<Subject 1>'s visual identity without reproducing the reference sheet layout\nor clothing.\n<Subject 1>",
    )
    before = validate_workspace_prompt(prompt, workspace)
    assert {"identity_reference_missing", "identity_picture_definition", "identity_picture_retention"} <= {f.code for f in before.findings}
    monkeypatch.setattr(routes, "OpenAICompatibleClient", lambda _: pytest.fail("provider constructed"))
    result = await routes.repair(repair_request(workspace, prompt))
    assert "<Subject 1> is Alice, a 20-year-old girl with shoulder-length blonde hair tied with a black bow, blue eyes, fair skin, shown in <Picture 1>." in result.prompt
    assert "<Picture 1> provides the visual identity reference" not in result.prompt
    assert "(identity provenance): weak_reference" not in result.prompt
    assert "or clothing." not in result.prompt
    assert result.validation.valid


@pytest.mark.asyncio
async def test_repair_does_not_duplicate_provenance_already_in_second_sentence(workspace_factory, image_asset_factory, monkeypatch):
    workspace = workspace_factory(mode="Ref2VA", assets=[image_asset_factory()])
    prompt = identity_prompt(first="Alice, a blonde young woman. Her visual identity comes from <Picture 1>")
    prompt = prompt.replace(
        "retention_analysis:\n<Subject 1>",
        "retention_analysis:\n<Picture 1> (identity provenance): weak_reference - identity source only.\n<Subject 1>",
    )
    monkeypatch.setattr(routes, "OpenAICompatibleClient", lambda _: pytest.fail("provider constructed"))
    result = await routes.repair(repair_request(workspace, prompt))
    subject_record = result.prompt.split("subject_definitions:", 1)[1].split("summary:", 1)[0]
    assert subject_record.count("<Picture 1>") == 1
    assert "shown in <Picture 1>" not in subject_record
    assert "(identity provenance): weak_reference" not in result.prompt
    assert result.validation.valid


@pytest.mark.asyncio
async def test_identity_record_repair_preserves_following_video_and_audio_records(workspace_factory, image_asset_factory, monkeypatch):
    identity = image_asset_factory()
    video = ReferenceAsset.model_validate({"id": "video-1", "kind": "video", "filename": "motion.mp4", "mimeType": "video/mp4", "role": "motion_action"})
    audio = ReferenceAsset.model_validate({"id": "audio-1", "kind": "audio", "filename": "sound.mp3", "mimeType": "audio/mpeg", "role": "general_audio"})
    workspace = workspace_factory(mode="Ref2VA", assets=[identity, video, audio])
    prompt = identity_prompt(first="Alice, a blonde young woman in <Picture 1>")
    prompt = prompt.replace(
        "<Subject 1> is Alice, a blonde young woman in <Picture 1>.",
        "<Subject 1> is Alice, a blonde young woman in <Picture 1>.\n"
        "<Picture 1> (identity provenance): redundant standalone identity record.\n"
        "Wrapped identity detail that must be removed.\n"
        "<Video 1> (cut structure): weak_reference - Preserve this video record exactly.\n"
        "<Audio 1>: reference - Preserve this audio record exactly.",
    ).replace(
        "retention_analysis:\n<Subject 1>",
        "retention_analysis:\n"
        "<Picture 1> (identity provenance): weak_reference - used to establish\n"
        "wrapped identity retention text that must be removed.\n"
        "<Video 1> (cut structure): weak_reference - Preserve this video retention exactly.\n"
        "<Audio 1>: reference - Preserve this audio retention exactly.\n"
        "<Subject 1>",
    )
    monkeypatch.setattr(routes, "OpenAICompatibleClient", lambda _: pytest.fail("provider constructed"))
    result = await routes.repair(repair_request(workspace, prompt))
    assert "<Picture 1> (identity provenance)" not in result.prompt
    assert "Wrapped identity detail that must be removed." not in result.prompt
    assert "wrapped identity retention text that must be removed." not in result.prompt
    for exact_record in (
        "<Video 1> (cut structure): weak_reference - Preserve this video record exactly.",
        "<Audio 1>: reference - Preserve this audio record exactly.",
        "<Video 1> (cut structure): weak_reference - Preserve this video retention exactly.",
        "<Audio 1>: reference - Preserve this audio retention exactly.",
    ):
        assert exact_record in result.prompt


@pytest.mark.asyncio
async def test_repair_reference_sheet_uses_metadata_only(workspace_factory, image_asset_factory, monkeypatch):
    workspace = identity_workspace(workspace_factory, image_asset_factory, sheet=True)
    prompt = identity_prompt(second="the man with a blue scarf in <Picture 2>")
    monkeypatch.setattr(routes, "OpenAICompatibleClient", lambda _: pytest.fail("provider constructed"))
    result = await routes.repair(repair_request(workspace, prompt))
    assert "<Subject 1> is the woman in a red coat, shown in <Picture 1>." in result.prompt
    assert "designated Reference Sheet" not in result.prompt
    assert all(term not in result.prompt for term in ("front view", "side view", "rear view", "expression sheet"))
    assert result.validation.valid


@pytest.mark.asyncio
@pytest.mark.parametrize("first,expected", [
    ("the woman in a red coat in <Picture 1>", "shown in <Picture 3>"),
    ("Alice, a woman with blonde hair. Her face is shown in <Picture 1>", "shown in <Picture 3>"),
])
async def test_repair_multiple_identity_pictures(workspace_factory, image_asset_factory, monkeypatch, first, expected):
    workspace = identity_workspace(workspace_factory, image_asset_factory, multiple=True)
    prompt = identity_prompt(first=first, second="the man in <Picture 2>")
    monkeypatch.setattr(routes, "OpenAICompatibleClient", lambda _: pytest.fail("provider constructed"))
    result = await routes.repair(repair_request(workspace, prompt))
    assert expected in result.prompt
    assert result.prompt.count("<Picture 1>") == 1
    assert result.prompt.count("<Picture 3>") == 1
    assert result.validation.valid


@pytest.mark.asyncio
async def test_repair_missing_definition_and_other_error_use_fallback(workspace_factory, image_asset_factory, monkeypatch):
    workspace = identity_workspace(workspace_factory, image_asset_factory)
    prompt = identity_prompt().replace("<Subject 1> is the woman in a red coat.\n", "")
    client = RepairClient(identity_prompt("the woman in <Picture 1>", "the man in <Picture 2>"))
    monkeypatch.setattr(routes, "OpenAICompatibleClient", lambda _: client)
    await routes.repair(repair_request(workspace, prompt))
    assert client.messages is not None
    sent_prompt = str(client.messages[-1]["content"]).split("CURRENT H3 PROMPT TO REPAIR:\\n", 1)[-1]
    assert "<Subject 1> is the woman" not in sent_prompt
    assert "shown in <Picture 2>" in str(client.messages)

    prompt = identity_prompt().replace("[Shot 1] <Subject 1> waves", "[Shot 1] <Subject 1> waves\n[Shot 2] <Subject 2> returns")
    client = RepairClient(identity_prompt("the woman in <Picture 1>", "the man in <Picture 2>"))
    calls = []
    monkeypatch.setattr(routes, "OpenAICompatibleClient", lambda _: calls.append(client) or client)
    await routes.repair(repair_request(workspace, prompt))
    assert len(calls) == 1
    assert client.messages is not None
    assert "shown in <Picture 1>" in str(client.messages)
    assert "shown in <Picture 2>" in str(client.messages)


@pytest.mark.asyncio
async def test_repair_valid_identity_prompt_is_unchanged(workspace_factory, image_asset_factory, monkeypatch):
    workspace = identity_workspace(workspace_factory, image_asset_factory)
    prompt = identity_prompt("the woman in <Picture 1>", "the man in <Picture 2>")
    monkeypatch.setattr(routes, "OpenAICompatibleClient", lambda _: pytest.fail("provider constructed"))
    result = await routes.repair(repair_request(workspace, prompt))
    assert result.prompt == prompt


@pytest.mark.asyncio
async def test_repair_never_assigns_identity_picture_to_wrong_subject(workspace_factory, image_asset_factory, monkeypatch):
    workspace = identity_workspace(workspace_factory, image_asset_factory)
    prompt = identity_prompt("the woman in a red coat", "the man in <Picture 1>")
    monkeypatch.setattr(routes, "OpenAICompatibleClient", lambda _: pytest.fail("provider constructed"))
    result = await routes.repair(repair_request(workspace, prompt))
    subject_2 = result.prompt.split("<Subject 2> is", 1)[1].split("summary:", 1)[0]
    assert "shown in <Picture 2>" in subject_2
    assert result.validation.valid


@pytest.mark.asyncio
async def test_repair_ambiguous_duplicate_definition_falls_back(workspace_factory, image_asset_factory, monkeypatch):
    workspace = identity_workspace(workspace_factory, image_asset_factory)
    prompt = identity_prompt("the woman in a red coat", "the man in <Picture 2>")
    prompt = prompt.replace("<Subject 2> is", "<Subject 1> is also described here.\n<Subject 2> is")
    client = RepairClient(identity_prompt("the woman in <Picture 1>", "the man in <Picture 2>"))
    monkeypatch.setattr(routes, "OpenAICompatibleClient", lambda _: client)
    await routes.repair(repair_request(workspace, prompt))
    assert client.messages is not None
    sent_prompt = str(client.messages[-1]["content"]).split("CURRENT H3 PROMPT TO REPAIR:\\n", 1)[-1]
    assert "Identity provenance: <Picture 1>." not in sent_prompt


def test_repair_prompt_keeps_workspace_context_but_makes_current_output_authoritative(workspace_factory):
    request = repair_request(workspace_factory(shots=3, dialogue="Narrator: Keep moving."))
    assembled = assemble_repair_prompt(request, [])
    text = "\n".join(str(message["content"]) for message in assembled.messages)
    assert "Official MiniMax H3 guide" in text
    assert "Canonical workspace/reference manifest" in text
    assert "not authority to reconcile an intentionally edited output" in text
    assert FOUR_SHOT_PROMPT in text
    assert "do not add, remove, merge, split, or renumber shots" in text


def test_repair_uses_one_system_message_and_replaces_generation_policy(workspace_factory):
    assembled = assemble_repair_prompt(repair_request(workspace_factory()), [])
    assert [message["role"] for message in assembled.messages] == ["system", "user"]
    system = assembled.messages[0]["content"]
    assert "Format repair policy" in system
    assert "Generation policy" not in system
    assert "===== Format repair policy =====" in assembled.inspector_text


def test_repair_bad_existing_audio_uses_canonical_allowlist(workspace_factory):
    prompt = FOUR_SHOT_PROMPT + " <Audio 1>"
    findings = [item for item in validate_prompt(prompt, H3Mode.T2VA, 8).findings if item.code == "dangling_asset"]
    assembled = assemble_repair_prompt(repair_request(workspace_factory(), prompt), findings)
    system = assembled.messages[0]["content"]
    assert "Allowed Audio references: none." in system
    assert "nonexistent Picture, Video or Audio label is invalid" in system
    assert findings


def test_repair_receives_bare_reference_label_finding(workspace_factory):
    prompt = FOUR_SHOT_PROMPT.replace("A cyclist", "<Subject 1> is defined by Picture 1")
    findings = [item for item in validate_prompt(prompt, H3Mode.T2VA, 8).findings if item.code == "bare_reference_label"]
    assembled = assemble_repair_prompt(repair_request(workspace_factory(), prompt), findings)
    assert findings and 'use canonical H3 label <Picture 1>' in assembled.messages[1]["content"]


class RepairClient:
    def __init__(self, repaired):
        self.repaired = repaired
        self.messages = None

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return None

    async def generate(self, messages):
        self.messages = messages
        return self.repaired


@pytest.mark.asyncio
async def test_repair_fallback_disconnect_cancels_exact_client_and_awaits_cleanup(workspace_factory, monkeypatch):
    connection = RepairConnection()
    started, cleaned = asyncio.Event(), asyncio.Event()
    owned = []

    class WaitingClient(RepairClient):
        async def __aexit__(self, *_):
            cleaned.set()

        async def generate(self, messages):
            owned.append(asyncio.current_task())
            started.set()
            await asyncio.Future()

    monkeypatch.setattr(routes, "OpenAICompatibleClient", lambda _: WaitingClient(""))
    task = asyncio.create_task(routes.repair(repair_request(workspace_factory()), connection.request))
    await asyncio.wait_for(started.wait(), 1)
    connection.disconnect()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 1)
    assert cleaned.is_set()
    assert owned[0].cancelled()


@pytest.mark.asyncio
async def test_repair_disconnect_does_not_cancel_peer_operation(workspace_factory, monkeypatch):
    first, second = RepairConnection(), RepairConnection()
    started = asyncio.Event()
    calls = 0

    class WaitingClient(RepairClient):
        async def generate(self, messages):
            nonlocal calls
            calls += 1
            if calls == 2:
                started.set()
            await asyncio.Future()

    monkeypatch.setattr(routes, "OpenAICompatibleClient", lambda _: WaitingClient(""))
    one = asyncio.create_task(routes.repair(repair_request(workspace_factory()), first.request))
    two = asyncio.create_task(routes.repair(repair_request(workspace_factory()), second.request))
    await asyncio.wait_for(started.wait(), 1)
    first.disconnect()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(one, 1)
    assert not two.done()
    second.disconnect()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(two, 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [502, 504])
async def test_repair_provider_failure_keeps_http_status(workspace_factory, monkeypatch, status):
    class FailingClient(RepairClient):
        async def generate(self, messages):
            raise LLMBackendError("provider failure", status)

    monkeypatch.setattr(routes, "OpenAICompatibleClient", lambda _: FailingClient(""))
    with pytest.raises(HTTPException) as caught:
        await routes.repair(repair_request(workspace_factory()), RepairConnection().request)
    assert caught.value.status_code == status


@pytest.mark.asyncio
async def test_repair_fixes_bad_timestamp_without_reconciling_shot_count(workspace_factory, monkeypatch):
    workspace = workspace_factory(shots=3, dialogue="Narrator: Keep moving.")
    repaired = FOUR_SHOT_PROMPT.replace("At 09.000", "At 00:05.000")
    client = RepairClient(repaired)
    monkeypatch.setattr(routes, "OpenAICompatibleClient", lambda _: client)

    result = await routes.repair(repair_request(workspace), RepairConnection().request)

    assert result.prompt == repaired
    assert result.repair_status == "repaired"
    assert result.prompt.count("[Shot ") == 4
    assert "<d>[English] Keep moving.</d>" in result.prompt
    assert "overall_soundscape:\nRain and distant traffic." in result.prompt
    assert any(finding.code == "shot_count" for finding in result.validation.findings)
    assert all(finding.code != "missing_shot_time" for finding in result.validation.findings)
    assert "not authority to reconcile" in str(client.messages)


@pytest.mark.asyncio
async def test_repair_skips_model_when_only_workspace_consistency_is_wrong(workspace_factory, monkeypatch):
    valid_four_shot = FOUR_SHOT_PROMPT.replace("At 09.000", "At 00:05.000")
    workspace = workspace_factory(shots=3, dialogue="Narrator: Keep moving.")
    monkeypatch.setattr(routes, "OpenAICompatibleClient", lambda _: pytest.fail("repair model should not run"))

    result = await routes.repair(repair_request(workspace, valid_four_shot))

    assert result.prompt == valid_four_shot
    assert [finding.category for finding in result.validation.findings] == ["workspace_consistency"]


@pytest.mark.asyncio
async def test_explicit_repair_keeps_base_mode_subject_labels_bare(workspace_factory, monkeypatch):
    prompt = FOUR_SHOT_PROMPT.replace(
        "A cyclist says", '<Subject 1> has narrower-set eyes relative to Subject 1 and says',
    ).replace("Keep moving.", 'Keep moving about "Picture 1".')
    client = RepairClient(prompt)
    monkeypatch.setattr(routes, "OpenAICompatibleClient", lambda _: client)

    result = await routes.repair(repair_request(workspace_factory(), prompt))

    assert "relative to Subject 1" in result.prompt
    assert "relative to <Subject 1>" not in result.prompt
    assert '"Picture 1"' in result.prompt
    assert "<d>[English] Keep moving" in result.prompt
    assert client.messages is not None
    assert 'use canonical H3 label <Subject 1>' not in str(client.messages)
    assert "<Subject 1> references are only valid in Ref2VA." in str(client.messages)


@pytest.mark.asyncio
async def test_explicit_repair_preserves_valid_comparison_retention(workspace_factory, image_asset_factory, monkeypatch):
    workspace = comparison_workspace(workspace_factory, image_asset_factory)
    prompt = comparison_prompt(include_retention=True)
    initial = validate_prompt(prompt, H3Mode.REF2VA, 8, workspace.assets)
    assert not any(item.code.startswith("comparison_scale_") for item in initial.findings)
    assert not any(item.code == "comparison_scale_reference_missing" for item in initial.findings)
    monkeypatch.setattr(routes, "OpenAICompatibleClient", lambda _: pytest.fail("repair model should not run"))

    result = await routes.repair(repair_request(workspace, prompt))

    definition = "<Picture 3> is the Character Comparison / Scale reference for\n<Subject 1> and <Subject 2>, establishing their visible relative height."
    assert definition in result.prompt
    assert "<Picture 3> (scale relationship between [Shot 1]-[Shot 3]): weak_reference - retain the scale relationship." in result.prompt
    assert "<Subject 1> (appears in [Shot 1])" in result.prompt
    assert "<Subject 2> (appears in [Shot 2])" in result.prompt
    assert result.validation.valid


@pytest.mark.asyncio
async def test_explicit_repair_inserts_conservative_missing_comparison_definition(workspace_factory, image_asset_factory, monkeypatch):
    workspace = comparison_workspace(workspace_factory, image_asset_factory)
    prompt = comparison_prompt(include_definition=False, include_retention=True)
    assert any(item.code == "comparison_scale_reference_missing" for item in validate_prompt(prompt, H3Mode.REF2VA, 8, workspace.assets).findings)
    monkeypatch.setattr(routes, "OpenAICompatibleClient", lambda _: pytest.fail("repair model should not run"))

    result = await routes.repair(repair_request(workspace, prompt))

    assert "<Picture 3> is the Character Comparison / Scale reference for <Subject 1> and <Subject 2>" in result.prompt
    assert "their relative height, body-size contrast, and broad body-proportion relationship" in result.prompt
    assert "taller" not in result.prompt and "half a head" not in result.prompt
    assert result.validation.valid


@pytest.mark.asyncio
async def test_explicit_repair_inserts_missing_comparison_retention_without_measurements(workspace_factory, image_asset_factory, monkeypatch):
    workspace = comparison_workspace(workspace_factory, image_asset_factory)
    prompt = comparison_prompt()
    assert any(item.code == "comparison_scale_retention_missing" for item in validate_prompt(prompt, H3Mode.REF2VA, 8, workspace.assets).findings)
    monkeypatch.setattr(routes, "OpenAICompatibleClient", lambda _: pytest.fail("repair model should not run"))

    result = await routes.repair(repair_request(workspace, prompt))

    assert "<Picture 3> (relative scale relationship): fully_preserved -" in result.prompt
    assert "the configured relative height, body-size contrast, and broad body-proportion relationship" in result.prompt
    assert "linked Subjects are co-visible.\n\ndetailed_description:" in result.prompt
    assert "taller" not in result.prompt and "half a head" not in result.prompt
    assert result.validation.valid


@pytest.mark.asyncio
async def test_explicit_repair_replaces_only_comparison_appears_in_scope(workspace_factory, image_asset_factory, monkeypatch):
    workspace = comparison_workspace(workspace_factory, image_asset_factory)
    prompt = comparison_prompt(appears_in=True)
    assert any(item.code == "comparison_scale_picture_appears_in_shot" for item in validate_prompt(prompt, H3Mode.REF2VA, 8, workspace.assets).findings)
    monkeypatch.setattr(routes, "OpenAICompatibleClient", lambda _: pytest.fail("repair model should not run"))

    result = await routes.repair(repair_request(workspace, prompt))

    assert "<Picture 3> (relative scale relationship): fully_preserved - retain the scale relationship." in result.prompt
    assert "<Subject 1> (appears in [Shot 1])" in result.prompt
    assert "<Subject 2> (appears in [Shot 2])" in result.prompt
    assert result.validation.valid


@pytest.mark.asyncio
async def test_repair_passes_comparison_normalized_prompt_to_model_and_reapplies_it(workspace_factory, image_asset_factory, monkeypatch):
    workspace = comparison_workspace(workspace_factory, image_asset_factory)
    prompt = comparison_prompt(include_retention=True).replace("[Shot 2] At 00:03.000", "[Shot 2]")
    repaired = comparison_prompt(include_definition=False, include_retention=True)
    client = RepairClient(repaired)
    monkeypatch.setattr(routes, "OpenAICompatibleClient", lambda _: client)

    result = await routes.repair(repair_request(workspace, prompt))

    sent = str(client.messages)
    assert "<Picture 3> (scale relationship" in sent
    assert "[Shot 2]" in sent
    assert "<Picture 3> (scale relationship between [Shot 1]-[Shot 3]): weak_reference - retain the scale relationship." in result.prompt
    assert "<Picture 3> is the Character Comparison / Scale reference for\n<Subject 1> and <Subject 2>, establishing their visible relative height." in result.prompt
    assert result.validation.valid


@pytest.fixture
def station_montage():
    return identity_prompt("Alice, the woman in <Picture 1>", "Ben, the man in <Picture 2>").replace(
        "<Subject 1> (appears in [Shot 1])", "<Subject 1> (appears in [Shot 1], [Shot 2], [Shot 3], [Shot 4])",
    ).replace(
        "<Subject 1> waves to <Subject 2>.",
        "<Subject 1> waves to <Subject 2>.\n"
        "[Shot 2] At 00:02.250, Alice steps into frame to inspect the station clock.\n"
        "[Shot 3] At 00:08.000, <Subject 1> remains off-screen throughout this shot. Rain beads on an empty bench.\n"
        "[Shot 4] At 00:12.750, <Subject 1> stays off-screen throughout the shot. A train rolls past.",
    )


@pytest.mark.asyncio
async def test_repair_montage_uses_established_name_and_removes_only_explicit_absences(
    workspace_factory, image_asset_factory, station_montage, tmp_path, monkeypatch,
):
    from miniconstruct.project_store import ProjectStore

    monkeypatch.setenv("MINICONSTRUCT_PROJECTS_ROOT", str(tmp_path / "projects"))
    store = ProjectStore()
    project = store.create_project(identity_workspace(workspace_factory, image_asset_factory))
    store.set_subject_narrative_name(project.project_id, "subject-1", "Alice")
    request = repair_request(project.workspace.model_copy(update={"duration_seconds": 14}), station_montage)
    request.filesystem_project_id = project.project_id
    request.generation_id = project.active_generation_id
    monkeypatch.setattr(routes, "OpenAICompatibleClient", lambda _: pytest.fail("provider constructed"))

    result = await routes.repair(request)

    assert result.repair_status == "repaired" and result.validation.valid
    assert result.prompt == station_montage.replace(
        "[Shot 1], [Shot 2], [Shot 3], [Shot 4]", "[Shot 1], [Shot 2]",
    ).replace("Alice steps into", "<Subject 1> steps into")
    assert result.authoring_path == "one_shot"


@pytest.mark.asyncio
@pytest.mark.parametrize("visible", [True, False])
async def test_contextual_repair_resolves_missing_visual_binding_or_removes_false_membership(
    workspace_factory, image_asset_factory, station_montage, monkeypatch, visible,
):
    workspace = identity_workspace(workspace_factory, image_asset_factory).model_copy(update={"duration_seconds": 14})
    shot = "A close-up frames the woman from the opening shot." if visible else "A close-up isolates the empty clock face."
    malformed = station_montage.replace("Alice steps into frame to inspect the station clock.", shot)
    repaired = malformed.replace("[Shot 1], [Shot 2], [Shot 3], [Shot 4]", "[Shot 1], [Shot 2]" if visible else "[Shot 1]")
    if visible:
        repaired = repaired.replace("the woman from the opening shot", "<Subject 1>, the woman from the opening shot")
    client = RepairClient(repaired)
    calls = []
    monkeypatch.setattr(routes, "OpenAICompatibleClient", lambda _: calls.append(client) or client)

    result = await routes.repair(repair_request(workspace, malformed))

    assert calls == [client] and result.repair_status == "repaired"
    assert result.prompt == repaired and result.validation.valid
    user_material = client.messages[-1]["content"]
    assert "Retention analysis lists Subject 1 in Shot 2" in user_material
    assert "Retention analysis lists Subject 1 in Shot 3" not in user_material
    assert "If the evidence does not determine which correction is right" in client.messages[0]["content"]


@pytest.mark.asyncio
@pytest.mark.parametrize("response", ["ambiguous", "new_subject", "erase_valid_appearance"])
async def test_unresolved_retention_preserves_exact_prompt_and_reports_what_to_fix(
    workspace_factory, image_asset_factory, station_montage, monkeypatch, response,
):
    workspace = identity_workspace(workspace_factory, image_asset_factory).model_copy(update={"duration_seconds": 14})
    prompt = station_montage.replace("Alice steps into frame to inspect the station clock.", "A hand reaches into frame.")
    prompt = "\r\n" + prompt.replace("\n", "\r\n") + "\r\n "
    candidate = prompt.replace("[Shot 1], [Shot 2], [Shot 3], [Shot 4]", "[Shot 1], [Shot 2]")
    if response == "new_subject":
        candidate = candidate.replace("A hand reaches", "<Subject 3>'s hand reaches").replace(
            "summary:", "<Subject 3> is a stranger.\r\n\r\nsummary:",
        ).replace("[Shot 1], [Shot 2]", "[Shot 1]")
    elif response == "erase_valid_appearance":
        candidate = candidate.replace("[Shot 1], [Shot 2]", "[Shot 2]").replace("A hand reaches", "<Subject 1>'s hand reaches")
    client = RepairClient(candidate)
    monkeypatch.setattr(routes, "OpenAICompatibleClient", lambda _: client)

    result = await routes.repair(repair_request(workspace, prompt))

    assert result.repair_status == "unresolved" and result.prompt == prompt
    assert not result.validation.valid
    if response == "ambiguous":
        assert "Review the flagged shots" in result.warnings[0] and "Shot 2" in result.warnings[0]
    elif response == "new_subject":
        assert "introduced a new Subject label" in result.warnings[0]
    else:
        assert "removed an existing valid Subject appearance" in result.warnings[0]


@pytest.mark.asyncio
async def test_repair_trims_a_redundant_final_boundary_without_moving_cuts(workspace_factory, monkeypatch):
    prompt = FOUR_SHOT_PROMPT.replace("At 09.000", "At 00:12.750").replace(
        "the cyclist arrives.", "the cyclist arrives. The final shot ends at 00:14.500.",
    )
    workspace = workspace_factory(durationSeconds=14, shots=4)
    monkeypatch.setattr(routes, "OpenAICompatibleClient", lambda _: pytest.fail("provider constructed"))

    result = await routes.repair(repair_request(workspace, prompt))

    assert result.repair_status == "repaired" and result.validation.valid
    assert result.prompt == prompt.replace("00:14.500", "00:14.000")


@pytest.mark.asyncio
@pytest.mark.parametrize("response", ["retimed", "still_over", "dropped_shot", "changed_action"])
async def test_repair_redistributes_complex_timing_once_and_validates_before_adoption(workspace_factory, monkeypatch, response):
    prompt = FOUR_SHOT_PROMPT.replace("At 00:03.000", "At 00:14.500").replace("At 09.000", "At 00:15.000").replace(
        "the cyclist arrives.", "the cyclist arrives. The final shot ends at 00:15.500.",
    )
    candidate = prompt.replace("00:14.500", "00:08.125").replace("00:15.000", "00:12.750").replace(
        " The final shot ends at 00:15.500.", "",
    )
    if response == "still_over":
        candidate = candidate.replace("00:12.750", "00:14.000")
    elif response == "dropped_shot":
        candidate = candidate.replace("\n[Shot 4] At 00:12.750, the cyclist arrives.", "")
    elif response == "changed_action":
        candidate = candidate.replace("the cyclist arrives", "the cyclist crashes")
    client = RepairClient(candidate)
    calls = []
    monkeypatch.setattr(routes, "OpenAICompatibleClient", lambda _: calls.append(client) or client)

    result = await routes.repair(repair_request(workspace_factory(durationSeconds=14, shots=4), prompt))

    assert calls == [client]
    assert "Shot 3 begins at 00:14.500, exceeding the configured 14-second duration by 0.500 seconds." in client.messages[-1]["content"]
    assert "14-second duration is a hard endpoint" in client.messages[0]["content"]
    if response == "retimed":
        assert result.repair_status == "repaired" and result.validation.valid and result.prompt == candidate
    else:
        assert result.repair_status == "unresolved" and not result.validation.valid and result.prompt == prompt


@pytest.mark.asyncio
@pytest.mark.parametrize("changed_words", [False, True])
async def test_model_cut_repair_preserves_dialogue_and_current_output(workspace_factory, monkeypatch, changed_words):
    workspace = workspace_factory(durationSeconds=8, shots=4, dialogue="Cyclist: Keep moving.")
    original = "\r\n" + FOUR_SHOT_PROMPT.replace("At 09.000", "At 00:08.000").replace("\n", "\r\n") + "\r\n "
    candidate = original.strip().replace("00:08.000", "00:05.250")
    if changed_words:
        candidate = candidate.replace("Keep moving.", "Stop moving.")
    request = repair_request(workspace, original)
    client = RepairClient(candidate)
    monkeypatch.setattr(routes, "OpenAICompatibleClient", lambda _: client)

    result = await routes.repair(request)

    assert client.messages is not None
    if changed_words:
        assert result.repair_status == "unresolved"
        assert "Exact dialogue was not preserved: Keep moving." in result.warnings[0]
        assert result.prompt.encode() == original.encode()
        assert result.validation == validate_workspace_prompt(original, workspace)
        assert result.source_fingerprint == request.source_fingerprint
        assert result.reference_map == request.reference_map and result.authoring_path == request.authoring_path
    else:
        assert result.repair_status == "repaired" and result.prompt == candidate and result.validation.valid


@pytest.mark.asyncio
async def test_model_format_fix_cannot_introduce_workspace_shot_count_error(workspace_factory, monkeypatch):
    workspace = workspace_factory(shots=4)
    valid = FOUR_SHOT_PROMPT.replace("At 09.000", "At 00:05.000")
    original = valid.replace("the cyclist arrives.", "the cyclist arrives beside <Picture 9>.")
    candidate = valid.replace("\n[Shot 4] At 00:05.000, the cyclist arrives.", "")
    client = RepairClient(candidate)
    monkeypatch.setattr(routes, "OpenAICompatibleClient", lambda _: client)

    result = await routes.repair(repair_request(workspace, original))

    assert result.repair_status == "unresolved" and result.prompt == original
    assert "workspace consistency" in result.warnings[0] and "Requested 4 shots" in result.warnings[0]


@pytest.mark.asyncio
@pytest.mark.parametrize(("timing", "mention", "rewrite"), [
    (False, "Alice", None),
    (False, "the woman in a red coat", None),
    (True, "Alice", None),
    (False, "Alice", ("studies the departures", "burns the timetable")),
    (True, "Alice", ("in profile", "behind the ticket counter")),
    (False, "Alice", ("in a red coat", "in a silver dress")),
    (True, "Alice", ('"Alice"', '"<Subject 1>"')),
    (True, "Alice", (" <d>[English] Last train.</d>", "")),
    (False, "Alice", ("the empty platform", "<Subject 1>")),
])
async def test_retention_binding_and_membership_preserve_shot_content(
    workspace_factory, image_asset_factory, monkeypatch, timing, mention, rewrite,
):
    workspace = identity_workspace(workspace_factory, image_asset_factory).model_copy(update={"shots": 3})
    original = identity_prompt("Alice, the woman in a red coat shown in <Picture 1>", "Ben, the man in <Picture 2>")
    original = original.replace("<Subject 1> (appears in [Shot 1])", "<Subject 1> (appears in [Shot 1], [Shot 2], [Shot 3])")
    original = original.replace("<Subject 1> waves to <Subject 2>.", (
        "<Subject 1> waves to <Subject 2>.\n"
        f"[Shot 2] At 00:02.000, {mention} studies the departures in profile. A sign reads \"Alice\".\n"
        "[Shot 3] At 00:04.000, rain falls on the empty platform."
    ))
    if timing:
        original = original.replace("00:04.000", "00:08.000").replace(
            "the empty platform.", "the empty platform. <d>[English] Last train.</d> The final shot ends at 00:09.000.",
        )
    candidate = original.replace("[Shot 1], [Shot 2], [Shot 3]", "[Shot 1], [Shot 2]").replace(
        f"{mention} studies", "<Subject 1> studies",
    ).replace("00:08.000", "00:04.000").replace(" The final shot ends at 00:09.000.", "")
    if rewrite:
        candidate = candidate.replace(*rewrite)
    assert validate_workspace_prompt(candidate, workspace).valid
    client = RepairClient(candidate)
    monkeypatch.setattr(routes, "OpenAICompatibleClient", lambda _: client)
    request = repair_request(workspace, original)

    result = await routes.repair(request)

    assert client.messages is not None
    if rewrite:
        assert result.repair_status == "unresolved" and result.prompt == original
        assert result.reference_map == request.reference_map and result.reference_map
        assert result.validation == validate_workspace_prompt(original, workspace)
        assert result.warnings
    else:
        assert result.repair_status == "repaired" and result.prompt == candidate and result.validation.valid


@pytest.mark.asyncio
@pytest.mark.parametrize("spoken", ["<d>Wait here.</d>", "Wait here."])
async def test_retention_repair_allows_required_dialogue_markup(workspace_factory, image_asset_factory, monkeypatch, spoken):
    workspace = identity_workspace(workspace_factory, image_asset_factory).model_copy(update={"dialogue": "Alice: Wait here."})
    original = identity_prompt("Alice, the woman in <Picture 1>", "Ben, the man in <Picture 2>").replace(
        "<Subject 1> waves to <Subject 2>.", f"Alice waves to <Subject 2> and says {spoken}",
    )
    candidate = original.replace("Alice waves", "<Subject 1> waves").replace(spoken, "<d>[English] Wait here.</d>")
    client = RepairClient(candidate)
    monkeypatch.setattr(routes, "OpenAICompatibleClient", lambda _: client)

    result = await routes.repair(repair_request(workspace, original))

    assert client.messages is not None and result.repair_status == "repaired"
    assert result.prompt == candidate and result.validation.valid


@pytest.mark.asyncio
async def test_shared_visual_description_cannot_establish_retention_binding(workspace_factory, image_asset_factory, monkeypatch):
    workspace = identity_workspace(workspace_factory, image_asset_factory)
    original = identity_prompt("the woman shown in <Picture 1>", "the woman in red shown in <Picture 2>").replace(
        "<Subject 1> waves to <Subject 2>.", "The woman waves to <Subject 2>.",
    )
    candidate = original.replace("The woman waves", "<Subject 1> waves")
    monkeypatch.setattr(routes, "OpenAICompatibleClient", lambda _: RepairClient(candidate))

    result = await routes.repair(repair_request(workspace, original))

    assert validate_workspace_prompt(candidate, workspace).valid
    assert result.repair_status == "unresolved" and result.prompt == original
    assert "Shot 1" in result.warnings[0]
