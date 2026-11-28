from __future__ import annotations

from collections import Counter
from copy import deepcopy
import re

from miniconstruct.h3.builder import (
    AssembledPrompt,
    assemble_prompt,
    inspector_text,
    instruction_layers,
    system_message_content,
)
from miniconstruct.models.api import RepairRequest, ValidationFinding
from miniconstruct.dialogue_language import (
    inspection_spoken_output, inspection_story_context, unavailable_spoken_output_policy,
)
from miniconstruct.models.workspace import DIALOGUE_LANGUAGE_LABELS, AssetKind, DialogueLanguage, H3Mode, Workspace
from miniconstruct.models.subject_numbers import subject_numbers as technical_subject_numbers
from miniconstruct.models.sequence_subject import local_narrative_subjects
from miniconstruct.h3.prompt_text import mask_literal_text
from miniconstruct.h3.timeline import EXPLICIT_END_RE, TIMECODE_RE, duration_ms, format_cut, parse_shots
from miniconstruct.h3.validator import (
    H3_DIALOGUE_BLOCK_RE, LABEL_RE, RETENTION_SUBJECT_RE, _contains_dialogue_outside_blocks, _dialogue_blocks, _dialogue_lines,
    _section_text, _subject_is_explicitly_offscreen, main_description_span, retention_appearances,
)


REPAIR_POLICY = """You are performing one narrow MiniMax H3 format-repair pass.
Repair only the listed structural or syntactic H3 failures in the supplied current output.
Preserve the current prompt's creative and semantic content as strictly as possible: do not add, remove, merge, split, or renumber shots merely to match the workspace shot-count setting; do not rewrite the creative request; do not alter stable Subject identity sets, reference-sheet meaning, Character Comparison / Scale relationships, reference roles, exact spoken payload, music, or unrelated valid sections. Each utterance uses <d>[Language] exact spoken payload</d>; the one leading supported [Language] tag is required H3 metadata and is not spoken. You may add or correct that syntax tag without changing the exact payload. Never repair changed words, punctuation, quote characters, translations, or audible annotations by rewriting the dialogue. The canonical current Workspace media allowlist outranks labels in the supplied H3 text: a nonexistent Picture, Video or Audio label is invalid even when already present. Remove or correct it when repairing that structural finding; never invent a replacement label.
Workspace settings, including Creative Interpretation and Creative Controls, and reference material remain context for correct H3 syntax, but they are not authority to reconcile an intentionally edited output.
For a timing mismatch, the configured duration in the canonical manifest is a hard endpoint. Keep Shot 1 untimed and use [Shot N] At MM:SS.mmm, for each later cut, strictly between zero and the endpoint and in increasing order. A cut ends the previous shot; the final shot ends at the configured duration. Correct conflicting end cues or replace unsupported ranges with official cut headers. If several boundaries must move, plan them together so every shot has positive duration and the pacing, actions, dialogue and shot order are preserved. If the timing cannot be resolved within the existing creative constraints, leave the mismatch unchanged.
Make the minimum textual changes required for the listed structural failures. Return only the repaired full H3 prompt as plain text, with no Markdown fences or commentary."""

RETENTION_REPAIR_POLICY = """For a Subject retention mismatch, inspect the flagged shot, its established Subject definitions, and the current Workspace/Story and reference context. If the shot clearly depicts that established Subject, replace or bind the existing visual description with its canonical <Subject N> label, leaving its action and framing intact. If the Subject is absent or solely off-screen, remove just the incorrect appearance from retention_analysis. Preserve valid appearances and the role and relationship of each retained reference, including Picture, Video and Audio. A name, quoted text, a media token, or a speaker ID alone does not bind a visible Subject. Never add a Subject to the shot to justify an appearance claim. If the evidence does not determine which correction is right, leave that mismatch unchanged so it can be reported for review."""

REFERENCE_RECORD_START_RE = re.compile(
    r"(?m)^<(?P<kind>Subject|Picture|Video|Audio)\s+(?P<number>\d+)>(?=\s|:|$)"
)
STANDALONE_END_RE = re.compile(
    r'(?:^|(?:(?<=[.!?"])|(?<=</d>))\s+)(?:the\s+)?' + EXPLICIT_END_RE.pattern + r"\.", re.IGNORECASE,
)


def _apply_edits(text: str, edits: list[tuple[int, int, str]]) -> str:
    for start, end, replacement in sorted(edits, reverse=True):
        text = text[:start] + replacement + text[end:]
    return text


def repair_retention_visibility(prompt: str, request: RepairRequest) -> str:
    workspace = request.prompt_workspace
    if workspace.mode != H3Mode.REF2VA:
        return prompt
    structural = mask_literal_text(prompt)
    retention = re.search(r"(?ms)^retention_analysis:(.*?)(?=^detailed_description:)", structural)
    definitions = re.search(r"(?ms)^subject_definitions:(.*?)(?=^summary:)", structural)
    main_start, main_end = main_description_span(prompt, workspace.mode)
    shots = parse_shots(prompt[main_start:main_end])
    if not retention or not definitions or not shots or [shot.number for shot in shots] != list(range(1, len(shots) + 1)):
        return prompt
    defined = re.findall(r"(?m)^<Subject\s+(\d+)>\s+is\b", definitions[1])
    names = {subject.number: subject.narrative_name
             for subject in local_narrative_subjects(workspace, request.narrative_subjects) if subject.narrative_name}
    edits = []
    edited_names = set()
    for entry in RETENTION_SUBJECT_RE.finditer(retention[1]):
        number = int(entry["subject"])
        if defined.count(str(number)) != 1:
            continue
        tokens = re.fullmatch(r"\[Shot\s+\d+\](?:\s*,\s*\[Shot\s+\d+\])*", f"[{entry['shots']}]")
        if not tokens:
            continue
        shot_tokens = list(re.finditer(r"\[Shot\s+(\d+)\]", tokens[0]))
        kept = []
        for token in shot_tokens:
            shot_number = int(token[1])
            kept.append(token[0])
            if not 1 <= shot_number <= len(shots):
                continue
            shot = shots[shot_number - 1]
            body_start = main_start + shot.body_start
            body = structural[body_start:main_start + shot.body_end]
            label = rf"<Subject\s+{number}>"
            occurrences = list(re.finditer(label, body, re.IGNORECASE))
            if occurrences and all(re.match(
                r"\s*(?:\(S\d+\)\s*)?(?:is|stays|remains)\s+off[- ]screen\s+throughout\s+"
                r"(?:this|the)\s+shot\b", body[item.end():], re.IGNORECASE,
            ) for item in occurrences):
                kept.pop()
            elif not occurrences and number in names:
                name = re.escape(names[number])
                # A mapped name plus an explicit in-frame action establishes local presence.
                # Other descriptions and repeated mentions require interpreting the shot as a whole.
                mentions = list(re.finditer(rf"(?<![\w-]){name}(?![\w-])", body))
                if len(mentions) == 1 and re.search(r"(?:^|[.!?])\s*$", body[:mentions[0].start()]) and re.match(
                    r"\s+(?:is\s+(?:clearly\s+)?visible\s+in|(?:steps|walks)\s+into|enters)\s+(?:the\s+)?frame\b",
                    body[mentions[0].end():],
                ):
                    span = (body_start + mentions[0].start(), body_start + mentions[0].end())
                    if span not in edited_names:
                        edits.append((*span, f"<Subject {number}>"))
                        edited_names.add(span)
        if kept and len(kept) != len(shot_tokens):
            start, end = entry.span("shots")
            edits.append((retention.start(1) + start - 1, retention.start(1) + end + 1, ", ".join(kept)))
    return _apply_edits(prompt, edits)


def repair_final_shot_end(prompt: str, workspace: Workspace) -> str:
    start, end = main_description_span(prompt, workspace.mode)
    description = prompt[start:end]
    shots = parse_shots(description)
    limit = duration_ms(workspace.duration_seconds)
    if not shots or limit != int(limit) or shots[0].cut or any(not shot.canonical_header for shot in shots):
        return prompt
    final = shots[-1]
    if len(final.ends) != 1 or any(shot.ends for shot in shots[:-1]):
        return prompt
    closing = final.ends[0]
    if closing.milliseconds is None or closing.milliseconds <= limit:
        return prompt
    cuts = [shot.start_ms for shot in shots]
    if any(cut is None for cut in cuts) or cuts != sorted(set(cuts)) or cuts[-1] >= limit:
        return prompt
    # The only written end is redundant with the configured endpoint. Leave timed
    # actions and contradictory declarations for contextual repair.
    timed_tokens = {item.span() for item in TIMECODE_RE.finditer(mask_literal_text(description))}
    if timed_tokens != {closing.span, *(shot.cut.span for shot in shots if shot.cut)}:
        return prompt
    return _apply_edits(prompt, [(start + closing.span[0], start + closing.span[1], format_cut(int(limit)))])


def _binding_phrases(prompt: str, names: dict[int, str]) -> dict[str, int | None]:
    """Map original names and literal descriptions to an owner, or None if ambiguous."""
    definitions = _section_text(mask_literal_text(prompt), "subject_definitions", "summary")
    records = re.findall(r"(?m)^<Subject\s+(\d+)>\s+is[ \t]+([^\r\n.!?]+)", definitions)
    owners: dict[str, set[int]] = {}
    for number, identity in records:
        subject = int(number)
        phrases = [names.get(subject)]
        # A definition can begin "Alice, the woman shown in <Picture 1>".
        for index, clause in enumerate(identity.split(",", 2)[:2]):
            phrase = re.split(r"\s+(?:(?:shown|depicted)\s+)?(?:in|from)\s+<Picture\s+\d+>", clause.strip())[0]
            noun = re.fullmatch(r"(?:a|an|the) (.+)", phrase, re.IGNORECASE)
            if noun and "<" not in phrase:
                phrases.extend((phrase, f"the {noun[1]}"))
            elif index == 0 and phrase.istitle() and re.fullmatch(r"[^\W\d_][\w' -]*", phrase):
                phrases.append(phrase)
        for phrase in filter(None, phrases):
            owners.setdefault(phrase.lower(), set()).add(subject)
    # "the woman" also matches a second definition beginning "the woman in red".
    # Keep ambiguous phrases in the matcher so a shorter name cannot win instead.
    for phrase, ids in owners.items():
        words = phrase.split()
        for length in range(1, len(words)):
            prefix = " ".join(words[:length])
            if prefix in owners:
                owners[prefix].update(ids)
    return {phrase: next(iter(ids)) if len(ids) == 1 else None for phrase, ids in owners.items()}


def _preserves_binding_edit(before: str, after: str, phrases: dict[str, int | None], eligible: set[int]) -> bool:
    # Build literal alternatives from the source. A label can replace or precede
    # an established mention, only outside dialogue and quoted scene text.
    if before == after:
        return True
    if not eligible or not phrases:
        return False
    choices = "|".join(re.escape(phrase) for phrase in sorted(phrases, key=len, reverse=True))
    parts = []
    pos = 0
    visual = mask_literal_text(before)
    for pattern in (LABEL_RE, re.compile(r"\(S\d+\)")):
        visual = pattern.sub(lambda token: " " * len(token[0]), visual)
    for match in re.finditer(rf"(?<![\w-])(?:{choices})(?![\w-])", visual, re.IGNORECASE):
        subject = phrases.get(match[0].lower())
        if subject not in eligible or before[match.start():match.end()] != match[0]:
            continue
        mention = re.escape(before[match.start():match.end()])
        parts.extend((re.escape(before[pos:match.start()]), rf"(?:{mention}|<Subject {subject}>(?:, {mention})?)"))
        pos = match.end()
    parts.append(re.escape(before[pos:]))
    return re.fullmatch("".join(parts), after) is not None


def _retention_context(prefix: str, removed_subjects: set[int]) -> str:
    """Ignore only the membership list, or the line for a wholly removed claim."""
    structural = mask_literal_text(prefix)
    section = re.search(r"(?ms)^retention_analysis:(.*?)(?=^detailed_description:)", structural)
    edits = []
    if section:
        for entry in RETENTION_SUBJECT_RE.finditer(structural, *section.span(1)):
            shot_list = prefix[entry.start("shots"):entry.end("shots")]
            if not re.fullmatch(r"Shot\s+\d+(?:\]\s*,\s*\[Shot\s+\d+)*", shot_list):
                continue
            if int(entry["subject"]) in removed_subjects:
                line_end = prefix.find("\n", entry.end(), section.end(1))
                edits.append((entry.start(), line_end + 1 if line_end >= 0 else section.end(1), ""))
            else:
                edits.append((*entry.span("shots"), ""))
    return _apply_edits(prefix, edits).strip()


# Reuse the validator's block parser, but do not discard an ambiguous literal
# leading bracket token unless current exact authority confirms it was metadata.
def _repair_block_payload(match, block, expected: set[str]) -> str:
    if block.tag_state == "unsupported" and block.payload not in expected:
        return match.group(1).strip()
    return block.payload.strip()


_DIALOGUE_MARKER = re.compile(r"(?i)<\s*/?\s*d(?=[\s>/]|$)")


def _spoken_occurrences(prompt: str, workspace: Workspace) -> list[str] | None:
    """Ordered literal occurrences, or None when block boundaries are ambiguous.

    Recover unwrapped *exact* authored turns only when the known occurrence
    count is deficient and there is an unambiguous literal match in the main
    description. This supports existing markup repair, not speech inference.
    """
    matches = list(H3_DIALOGUE_BLOCK_RE.finditer(prompt))
    markers = [position for match in matches for position in (match.start(), match.end() - len("</d>"))]
    if [marker.start() for marker in _DIALOGUE_MARKER.finditer(prompt)] != markers:
        return None

    expected = Counter(_dialogue_lines(workspace.dialogue))
    occurrences = [(match.start(), match.end(), _repair_block_payload(match, block, set(expected)))
                   for match, block in zip(matches, _dialogue_blocks(prompt))]
    missing = expected - Counter(payload for _, _, payload in occurrences)
    if missing:
        start, end = main_description_span(prompt, workspace.mode)
        outside = H3_DIALOGUE_BLOCK_RE.sub(lambda match: " " * len(match[0]), prompt[start:end])
        recovered = []
        for payload, count in missing.items():
            # Look ahead so overlapping matches of the same literal cannot be
            # hidden by finditer's normal non-overlapping iteration.
            pattern = r"(?<!\w)(?=(" + re.escape(payload) + r"))"
            found = []
            for match in re.finditer(pattern, outside):
                left, right = match.span(1)
                following = outside[right:right + 1]
                if following and re.match(r"\w", following):
                    continue
                if following in {".", "!", "?", "\u2026"}:
                    return None  # A potentially longer punctuated utterance.
                found.append((start + left, start + right, payload))
            if len(found) == count:
                recovered.extend(found)
            elif found:
                return None  # Several plausible placements; do not guess.
        recovered.sort()
        all_spans = sorted(occurrences + recovered)
        if any(current[0] < previous[1] for previous, current in zip(all_spans, all_spans[1:])):
            return None  # One character span cannot supply multiple utterances.
        occurrences.extend(recovered)
    return [payload for _, _, payload in sorted(occurrences)]


def repair_spoken_payload_error(original: str, candidate: str, workspace: Workspace) -> str | None:
    """Protect all discernible spoken turns at every Repair adoption boundary."""
    if original == candidate:
        return None
    before = _spoken_occurrences(original, workspace)
    after = _spoken_occurrences(candidate, workspace)
    if before is None or after is None:
        return ("The repair could not establish unambiguous dialogue boundaries. "
                "Review the malformed dialogue markup manually before repairing the format.")
    if before != after:
        return ("The repair changed existing spoken payloads, their occurrence count or order. "
                "Preserve every utterance verbatim; correct only H3 markup or language metadata.")
    return None


def _compare_dialogue_markup(before: str, after: str, workspace: Workspace) -> str:
    """Recover source spelling for verified language-tag fixes during comparison."""
    expected = set(_dialogue_lines(workspace.dialogue))
    language = workspace.dialogue_language
    required = DIALOGUE_LANGUAGE_LABELS[language] if language != DialogueLanguage.AS_WRITTEN else None
    originals = {}
    for match, block in zip(H3_DIALOGUE_BLOCK_RE.finditer(before), _dialogue_blocks(before)):
        payload = _repair_block_payload(match, block, expected)
        originals.setdefault(payload, []).append((match[0], block))
    edits = []
    for match, block in zip(H3_DIALOGUE_BLOCK_RE.finditer(after), _dialogue_blocks(after)):
        if not block.language or (required and required != block.language):
            continue
        sources = originals.get(block.payload, [])
        if sources:
            source, old = sources.pop(0)
            if old.tag_state != "recognized" or (required and required != old.language):
                edits.append((*match.span(), source))
        elif block.payload in expected and _contains_dialogue_outside_blocks(mask_literal_text(before), block.payload):
            edits.append((*match.span(), block.payload))
    return _apply_edits(after, edits)


def repair_preservation_error(original: str, candidate: str, workspace: Workspace, findings: list[ValidationFinding],
                              narrative_subjects=()) -> str | None:
    codes = {item.code for item in findings}
    def is_timing(code: str) -> bool:
        return code.startswith("shot_") or code in {"missing_shot_time", "invalid_shot_time", "invalid_shot_header"}

    timeline = any(is_timing(code) for code in codes)
    retention = any(code.startswith("retention_") for code in codes)
    if not timeline and not retention:
        return None
    start, end = main_description_span(original, workspace.mode)
    candidate_start, candidate_end = main_description_span(candidate, workspace.mode)
    before, after = original[start:end], candidate[candidate_start:candidate_end]
    original_shots, candidate_shots = parse_shots(before), parse_shots(after)
    if len(original_shots) != len(candidate_shots) or (
        "shot_sequence" not in codes and [shot.number for shot in original_shots] != [shot.number for shot in candidate_shots]
    ):
        return "The repair changed the shot numbers or order. Keep the existing shots and correct their timing or reference labels."
    phrases = {}
    bindings_by_shot = {}
    old_prefix, new_prefix = original[:start].strip(), candidate[:candidate_start].strip()
    if retention:
        def subjects(text: str) -> set[int]:
            return {int(number) for kind, number in LABEL_RE.findall(mask_literal_text(text)) if kind == "Subject"}

        if subjects(candidate) - subjects(original):
            return "The repair introduced a new Subject label. Use the existing Subject definitions and clarify who is visible in the flagged shots."
        def definitions(text: str) -> set[int]:
            section = _section_text(mask_literal_text(text), "subject_definitions", "summary")
            return {int(number) for number in re.findall(r"(?m)^<Subject\s+(\d+)>\s+is\b", section)}

        if definitions(candidate) - definitions(original):
            return "The repair added a Subject definition. Use the established Subjects to resolve the flagged shots."
        appearance_list = _section_text(mask_literal_text(original), "retention_analysis", "detailed_description")
        repaired_list = _section_text(mask_literal_text(candidate), "retention_analysis", "detailed_description")
        appearances = set(retention_appearances(appearance_list))
        original_blocks = {shot.number: before[shot.body_start:shot.body_end] for shot in original_shots}
        valid_appearances = {
            (subject, shot) for subject, shot in appearances if shot in original_blocks
            and subject in subjects(original_blocks[shot])
            and not _subject_is_explicitly_offscreen(mask_literal_text(original_blocks[shot]), subject)
        }
        repaired_appearances = set(retention_appearances(repaired_list))
        if not valid_appearances <= repaired_appearances:
            return "The repair removed an existing valid Subject appearance. Keep valid appearance entries and correct only the flagged shots."
        if "shot_sequence" not in codes and repaired_appearances - appearances:
            return "The repair added an unrelated appearance. Correct only the flagged Subject and shot membership."
        removed_subjects = {s for s, _ in appearances} - {s for s, _ in repaired_appearances}
        old_prefix = _retention_context(old_prefix, removed_subjects)
        new_prefix = _retention_context(new_prefix, set())
        names = {s.number: s.narrative_name for s in local_narrative_subjects(workspace, narrative_subjects) if s.narrative_name}
        phrases = _binding_phrases(original, names)
        for shot, repaired in zip(original_shots, candidate_shots):
            old_labels = subjects(before[shot.body_start:shot.body_end])
            new_labels = subjects(after[repaired.body_start:repaired.body_end])
            added = new_labels - old_labels
            if old_labels - new_labels or any(
                (subject, shot.number) not in appearances or (subject, repaired.number) not in repaired_appearances
                for subject in added
            ):
                return f"The repair changed established Subject references in Shot {shot.number}. Preserve the cast and correct only the flagged Subject binding."
            bindings_by_shot[shot.header_start] = added
    if retention or all(map(is_timing, codes)):
        def shot_content(description, shots):
            contents = [description[:shots[0].header_start].strip()] if shots else [description.strip()]
            for shot in shots:
                body = description[shot.body_start:shot.body_end]
                header = description[shot.header_start:shot.body_start]
                if not timeline or header != mask_literal_text(header):
                    contents.append(description[shot.header_start:shot.body_end].strip())
                    continue
                # A malformed cut such as "At 09.000," can be left in the parsed body.
                if not shot.cut:
                    body = re.sub(r"^\s*(?:At\s+[0-9:.]+)?,\s*", "", body, flags=re.IGNORECASE)
                body = body.strip()
                structural = mask_literal_text(body)
                standalone_ends = [(item.start(), item.end(), "") for item in STANDALONE_END_RE.finditer(body)
                                   if item[0] == structural[item.start():item.end()]]
                body = _apply_edits(body, standalone_ends)
                structural = mask_literal_text(body)
                end_spans = [(*match.span("time"), "")
                             for match in EXPLICIT_END_RE.finditer(structural)]
                contents.append(_apply_edits(body, end_spans).strip())
            return contents

        if old_prefix != new_prefix or original[end:].strip() != candidate[candidate_end:].strip():
            return "The repair changed content outside the shots. Preserve the definitions, summary, reference roles, soundscape and music."
        old_content = shot_content(before, original_shots)
        new_content = shot_content(after, candidate_shots)
        if old_content[0] != new_content[0]:
            return "The repair changed the introduction to the shots. Preserve the original description."
        repair_dialogue_tag = any(code.startswith("dialogue_language_tag_") for code in codes)
        for shot, old, new in zip(original_shots, old_content[1:], new_content[1:]):
            eligible = bindings_by_shot.get(shot.header_start, set())
            if repair_dialogue_tag:
                new = _compare_dialogue_markup(old, new, workspace)
            if not _preserves_binding_edit(old, new, phrases, eligible):
                return f"The repair rewrote Shot {shot.number}. Preserve the existing action, staging and dialogue when correcting its timing or Subject binding."
    return None


def repair_identity_provenance(prompt: str, workspace: Workspace, findings: list[ValidationFinding]) -> str:
    """Normalize identity-only provenance when canonical Workspace authority is unique."""
    if workspace.mode != H3Mode.REF2VA or not any(
        item.code in {"identity_reference_missing", "identity_picture_definition", "identity_picture_retention"}
        and item.severity == "ERROR" for item in findings
    ):
        return prompt
    sections = list(re.finditer(r"(?m)^(subject_definitions|summary):", prompt))
    if len([match for match in sections if match.group(1) == "subject_definitions"]) != 1:
        return prompt
    if len([match for match in sections if match.group(1) == "summary"]) != 1:
        return prompt
    definitions_start = next(match.end() for match in sections if match.group(1) == "subject_definitions")
    definitions_end = next(match.start() for match in sections if match.group(1) == "summary")
    if definitions_start >= definitions_end:
        return prompt
    definitions = prompt[definitions_start:definitions_end]
    definitions_structure = mask_literal_text(definitions)
    headers = list(REFERENCE_RECORD_START_RE.finditer(definitions_structure))
    subjects_by_id = technical_subject_numbers(workspace.subjects)
    if len(subjects_by_id) != len(workspace.subjects) or len(set(subjects_by_id.values())) != len(subjects_by_id):
        return prompt
    pictures = sorted((asset for asset in workspace.assets if asset.kind == AssetKind.IMAGE), key=lambda asset: (asset.order, asset.id))
    edits: list[tuple[int, int, str]] = []
    remove_definition_spans: list[tuple[int, int]] = []
    for subject_id, subject_number in subjects_by_id.items():
        identity_pictures = [
            (number, asset) for number, asset in enumerate(pictures, 1)
            if asset.role == "subject_identity" and asset.subject_identity.subject_id == subject_id
        ]
        if not identity_pictures:
            continue
        matching = [header for header in headers if header.group("kind") == "Subject" and int(header.group("number")) == subject_number]
        if len(matching) != 1:
            continue
        header = matching[0]
        next_header = next((item for item in headers if item.start() > header.start()), None)
        block_end = next_header.start() if next_header else len(definitions)
        block = definitions[header.start():block_end]
        definition_start = re.match(rf"<Subject\s+{subject_number}>\s+is\b", block)
        if definition_start is None or not block[definition_start.end():].strip():
            continue
        masked = mask_literal_text(block)
        # Presence follows validation's logical-record scope. Insertion below
        # still uses the opening sentence as the preferred canonical location.
        missing = [(number, asset) for number, asset in identity_pictures if f"<Picture {number}>" not in masked]
        # A separate Subject-like line inside the block makes its ownership unclear.
        if re.search(r"(?m)^<Subject\s+\d+>", block[len(header.group()):]):
            continue
        # Provenance is part of the Subject definition sentence. Prefer an existing
        # narrative name clause; otherwise append a short source clause to its final
        # sentence. Do not create a second definition record.
        if missing:
            unique = len(missing) == 1
            if not unique:
                # Multiple sources jointly defining one Subject need model judgment
                # unless every source is already mentioned in the definition.
                continue
            number, _asset = missing[0]
            raw = block.rstrip()
            sentence_end = re.search(r"[.!?](?=\s|$)", raw)
            if sentence_end:
                new_block = raw[:sentence_end.start()] + f", shown in <Picture {number}>" + raw[sentence_end.start():]
            else:
                new_block = raw + f", shown in <Picture {number}>."
            edits.append((definitions_start + header.start(), definitions_start + header.start() + len(block.rstrip()), new_block))

    # Strip only standalone records/retention lines for configured identity-only
    # Pictures. A current asset has one canonical role, so these cannot be frame or
    # composition anchors at the same time.
    identity_numbers = {
        number for number, asset in enumerate(pictures, 1) if asset.role == "subject_identity"
    }
    def identity_record_spans(section: str, base: int) -> list[tuple[int, int]]:
        lines = list(re.finditer(r"(?m)^.*(?:\n|$)", section))
        structural_section = mask_literal_text(section)
        spans: list[tuple[int, int]] = []
        index = 0
        while index < len(lines):
            line = lines[index]
            structural_line = structural_section[line.start():line.end()]
            match = REFERENCE_RECORD_START_RE.match(structural_line)
            if match and match.group("kind") == "Picture" and int(match.group("number")) in identity_numbers:
                end_index = index + 1
                while end_index < len(lines):
                    following = lines[end_index].group()
                    structural_following = structural_section[lines[end_index].start():lines[end_index].end()]
                    if not following.strip() or REFERENCE_RECORD_START_RE.match(structural_following):
                        break
                    end_index += 1
                end = lines[end_index - 1].end()
                spans.append((base + line.start(), base + end))
                index = end_index
            else:
                index += 1
        return spans

    definition_section = prompt[definitions_start:definitions_end]
    remove_definition_spans.extend(identity_record_spans(definition_section, definitions_start))
    retention_match = re.search(r"(?ms)^retention_analysis:\s*(.*?)(?=^detailed_description:)", prompt)
    if retention_match:
        body_start = retention_match.start(1)
        remove_definition_spans.extend(identity_record_spans(retention_match.group(1), body_start))

    actions = [(start, end, "") for start, end in remove_definition_spans]
    actions.extend(edits)
    return _apply_edits(prompt, actions)


def assemble_repair_prompt(
    request: RepairRequest,
    findings: list[ValidationFinding],
) -> AssembledPrompt:
    workspace, spoken_available = inspection_spoken_output(request.prompt_workspace)
    base = assemble_prompt(workspace, request.llm.supports_vision, request.narrative_subjects,
                           request.continuity_context, inspection_story_context(request.story_context, workspace))
    layers = [
        layer for layer in instruction_layers(workspace, request.llm.supports_vision, request.narrative_subjects, request.continuity_context)
        if layer[0] != "Generation policy"
    ]
    policy = REPAIR_POLICY
    if not spoken_available:
        policy += "\n" + unavailable_spoken_output_policy(workspace)
    layers.append(("Format repair policy", policy))
    if request.prompt_workspace.mode == H3Mode.REF2VA:
        layers.append(("Ref2VA retention repair", RETENTION_REPAIR_POLICY))
    messages = [{"role": "system", "content": system_message_content(layers)}]

    original_user = base.messages[-1].get("content")
    if isinstance(original_user, list):
        original_user_text = str(original_user[0].get("text", ""))
    else:
        original_user_text = str(original_user)
    failure_text = "\n".join(
        f"- {item.code}: {item.message}" for item in findings
    ) or "- No structural error was supplied. Preserve the current prompt."
    user_text = (
        "ORIGINAL AUTHORITATIVE WORKSPACE MATERIAL:\n"
        f"{original_user_text}\n\n"
        "STRUCTURAL FAILURES TO REPAIR:\n"
        f"{failure_text}\n\n"
        "CURRENT H3 PROMPT TO REPAIR:\n"
        f"{request.prompt}"
    )
    if isinstance(original_user, list):
        messages.append({"role": "user", "content": [{"type": "text", "text": user_text}, *deepcopy(original_user[1:])]})
    else:
        messages.append({"role": "user", "content": user_text})
    return AssembledPrompt(
        messages=messages,
        inspector_text=inspector_text(layers, user_text),
        warnings=base.warnings,
    )
