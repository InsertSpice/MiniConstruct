"""H3 shot boundaries. Later shots start at cuts and the last ends at clip duration."""
from dataclasses import dataclass
from decimal import Decimal
import re

from miniconstruct.h3.prompt_text import mask_literal_text
from miniconstruct.models.api import ValidationFinding


TIMECODE = r"[0-9]{2}:[0-9]{2}\.[0-9]{3}"
TIMECODE_RE = re.compile(TIMECODE)
SHOT_RE = re.compile(r"\[Shot\s+(\d+)\](?:\s+At\s+([0-9]{2}):([0-9]{2})\.([0-9]{3}),)?", re.IGNORECASE)
# Recognize unsupported range headers for diagnostics. The guide specifies cut times only.
OTHER_HEADER_RE = re.compile(
    rf"\s*(?:At\s+|From\s+)?(?P<start>{TIMECODE})(?:\s*(?:[-–—]|\bto\b|\buntil\b)"
    rf"\s*(?P<end>{TIMECODE}))?(?!\d|\.\d)\s*[,]?", re.IGNORECASE,
)
EXPLICIT_END_RE = re.compile(
    rf"\b(?:(?<!source )(?<!reference )(?:(?:final\s+)?shot|video|clip)\s+"
    rf"(?:ends\s+at|(?:runs|continues)\s+until)|final\s+frame\s+is\s+at)\s+"
    rf"(?P<time>{TIMECODE})(?!\d|\.\d)", re.IGNORECASE,
)


@dataclass(frozen=True)
class Timecode:
    text: str
    span: tuple[int, int]

    @property
    def milliseconds(self) -> int | None:
        minutes, seconds = self.text.split(":")
        whole, fraction = seconds.split(".")
        if int(whole) >= 60:
            return None
        return (int(minutes) * 60 + int(whole)) * 1000 + int(fraction)


@dataclass(frozen=True)
class Shot:
    number: int
    header_start: int
    body_start: int
    body_end: int
    cut: Timecode | None
    canonical_header: bool
    ends: tuple[Timecode, ...]

    @property
    def start_ms(self) -> int | None:
        return self.cut.milliseconds if self.cut else (0 if self.number == 1 else None)


def parse_shots(description: str) -> list[Shot]:
    structural = mask_literal_text(description)
    matches = list(SHOT_RE.finditer(structural))
    shots = []
    for index, match in enumerate(matches):
        number = int(match[1])
        body_start = match.end()
        body_end = matches[index + 1].start() if index + 1 < len(matches) else len(description)
        cut = None
        ends = []
        canonical_header = True
        if match[2] is not None:
            cut = Timecode(description[match.start(2):match.end(4)], (match.start(2), match.end(4)))
        else:
            other = OTHER_HEADER_RE.match(structural, body_start, body_end)
            if other:
                cut = Timecode(other["start"], other.span("start"))
                if other["end"]:
                    ends.append(Timecode(other["end"], other.span("end")))
                canonical_header = False
                body_start = other.end()
        for end in EXPLICIT_END_RE.finditer(structural, body_start, body_end):
            ends.append(Timecode(end["time"], end.span("time")))
        shots.append(Shot(number, match.start(), body_start, body_end, cut, canonical_header, tuple(ends)))
    return shots


def duration_ms(seconds: float) -> Decimal:
    return Decimal(str(seconds)) * 1000


def format_cut(milliseconds: int) -> str:
    minutes, remainder = divmod(milliseconds, 60_000)
    seconds, fraction = divmod(remainder, 1000)
    return f"{minutes:02}:{seconds:02}.{fraction:03}"


def timeline_findings(shots: list[Shot], duration: float) -> list[ValidationFinding]:
    findings = []
    limit = duration_ms(duration)
    configured = f"the configured {limit.normalize() / 1000:f}-second duration"

    def error(code: str, message: str) -> None:
        findings.append(ValidationFinding(severity="ERROR", code=code, message=message))

    def bounds(number: int, verb: str, token: Timecode) -> None:
        time = token.milliseconds
        if time is None:
            error("invalid_shot_time", f"Shot {number} {verb} at invalid time {token.text}. MM:SS.mmm requires seconds from 00 to 59.")
        elif time > limit:
            code = "shot_outside_duration" if verb == "begins" else "shot_end_outside_duration"
            delta = ((time - limit) / 1000).normalize()
            excess = f"{delta:.{max(3, -delta.as_tuple().exponent)}f}"
            error(code, f"Shot {number} {verb} at {token.text}, exceeding {configured} by {excess} seconds.")
        elif verb == "begins" and time == limit:
            error("shot_outside_duration", f"Shot {number} begins at {token.text}, the endpoint of {configured}. It must start earlier to have positive duration.")

    previous = None
    for index, shot in enumerate(shots):
        number, cut = shot.number, shot.cut
        if number == 1 and cut:
            error("shot_1_timestamp", f"Shot 1 must start implicitly at 00:00.000. Remove the {cut.text} timestamp from its header.")
        if number != 1 and not cut:
            error("missing_shot_time", f"Shot {number} requires a cut time in the form [Shot {number}] At MM:SS.mmm, before the end of {configured}.")
        if not shot.canonical_header:
            error("invalid_shot_header", f"Shot {number} uses unsupported time syntax at {cut.text}. Use only the official cut-time header for later shots.")
        if cut:
            bounds(number, "begins", cut)
        start = shot.start_ms
        if start is not None:
            if previous is not None and start <= previous.start_ms:
                error("shot_time_order", f"Shot {number} begins at {format_cut(start)}, at or before Shot {previous.number}'s start at {format_cut(previous.start_ms)}. Cut times must increase to give each shot positive duration within {configured}.")
            previous = shot
        following = shots[index + 1] if index + 1 < len(shots) else None
        next_start = following.cut if following else None
        for end in shot.ends or ((next_start,) if next_start else ()):
            bounds(number, "ends", end)
        for end in shot.ends:
            time = end.milliseconds
            if time is None:
                continue
            if start is not None and time <= start:
                error("shot_nonpositive_duration", f"Shot {number} ends at {end.text}, at or before its start at {format_cut(start)}. Shots need positive duration within {configured}.")
            boundary = following.start_ms if following else limit
            if boundary is None or time == boundary or (following is None and time > limit):
                continue
            boundary_text = next_start.text if next_start else f"the endpoint of {configured}"
            if time < boundary:
                error("shot_gap", f"Shot {number} ends at {end.text}, leaving a gap before {boundary_text}.")
            else:
                error("shot_overlap", f"Shot {number} ends at {end.text}, overlapping Shot {following.number}'s cut at {boundary_text}.")
    return findings
