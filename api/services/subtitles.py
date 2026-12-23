"""Subtitle files, .srt and .vtt, read into cues that keep their times (#1108)."""
from __future__ import annotations

import html
import re
from pathlib import Path

from services import splitter

EXTENSIONS = {".srt", ".vtt"}
MAX_SUBTITLE_BYTES = 50_000_000

_LINES = re.compile(r"\r\n|\r|\n")
_SRT_TIME = r"([0-9]{1,5}):([0-5][0-9]):([0-5][0-9])[,.]([0-9]{3})"
_VTT_TIME = r"(?:([0-9]{1,5}):)?([0-5][0-9]):([0-5][0-9])\.([0-9]{3})"
# What follows the end time is VTT cue settings, or SRT coordinates: ignored.
_SRT_CUE = re.compile(rf"\s*{_SRT_TIME}\s*-->\s*{_SRT_TIME}(?:\s.*)?")
_VTT_CUE = re.compile(rf"\s*{_VTT_TIME}\s*-->\s*{_VTT_TIME}(?:\s.*)?")
# A time line written wrong, such as `0:01 -> 0:02`, so that it isn't read as text.
_ALMOST = re.compile(r"\s*[0-9][0-9:.,]*\s*-+>")
# No `<` or `{` inside, so a long run of them is read once. Tags start with a
# letter or a slash, or are a VTT time, so `1 < 2` stays.
_MARKUP = re.compile(r"</?[A-Za-z][^<>]*>|</>|<[0-9:.]+>|\{\\[^{}]*\}")
_VTT_SKIPPED = re.compile(r"(?:NOTE(?:\s.*)?|STYLE\s*|REGION\s*)")


class Cue:
    """One subtitle, shaped as the chunkers and the splitter use a parsed element."""

    category = "NarrativeText"

    def __init__(self, text: str, start: float, end: float) -> None:
        self.text, self.start, self.end = text, start, end

    def __str__(self) -> str:
        return self.text

    def with_text(self, text: str) -> "Cue":
        """A piece of this cue, when it is cut: the same times."""
        return Cue(text, self.start, self.end)


def _seconds(hours: str | None, minutes: str, seconds: str, millis: str) -> float:
    return (int(hours or 0) * 3_600_000 + int(minutes) * 60_000
            + int(seconds) * 1000 + int(millis)) / 1000


def _plain(lines: list[str]) -> str:
    return " ".join(html.unescape(_MARKUP.sub("", " ".join(lines))).split())


def parse(path: Path) -> list[Cue]:
    """The cues with text, in file order. ValueError names the line that is wrong."""
    if path.stat().st_size > MAX_SUBTITLE_BYTES:
        raise ValueError(f"is over {MAX_SUBTITLE_BYTES // 1_000_000} MB, the most a subtitle file can be")
    text = path.read_bytes().decode(splitter.text_encoding(path)).removeprefix("\ufeff")
    vtt = path.suffix.lower() == ".vtt"
    cue_line = _VTT_CUE if vtt else _SRT_CUE
    lines = _LINES.split(text)
    if vtt and not re.match(r"WEBVTT(?:\s|$)", lines[0]):
        raise ValueError("is not a WebVTT file: its first line must start with WEBVTT")

    found: list[tuple[float, float, list[str]]] = []
    current: list[str] | None = None        # the open cue's text lines
    skipping = False                        # inside a VTT comment, style or region
    fresh = True                            # at a block's start: a blank line, or its counter, came before
    previous_counter = False                # the line just read was digits, added to the open SRT cue
    for number, line in enumerate(lines, 1):
        if vtt and number == 1:
            fresh = False
            continue
        if not line.strip():
            fresh, skipping, previous_counter = True, False, False
            if vtt:
                current = None
            continue
        if skipping:
            continue
        if vtt and fresh and current is None and _VTT_SKIPPED.fullmatch(line):
            skipping = True
            continue
        match = cue_line.fullmatch(line) if "-->" in line else None
        if match:
            # An SRT counter, right before its time line, was read as the last
            # line of the cue before it. Digits with a blank line after them are text.
            if previous_counter:
                current.pop()
            start, end = _seconds(*match.groups()[:4]), _seconds(*match.groups()[4:])
            if end < start:
                raise ValueError(f"has a subtitle that ends before it starts, at line {number}")
            current = []
            found.append((start, end, current))
            fresh = previous_counter = False
            continue
        counter = not vtt and fresh and line.strip().isdecimal()
        # A time line written wrong counts only where a time line is expected;
        # inside a cue, `3 -> 4 today` is text.
        expected = fresh or current is None
        if not counter and (("-->" in line and (vtt or fresh)) or (expected and _ALMOST.match(line))
                            or (not vtt and current is None)):
            raise ValueError(f"has no valid time line where one is expected, at line {number}")
        if current is not None:
            current.append(line)
        previous_counter = not vtt and current is not None and line.strip().isdecimal()
        fresh = counter

    cues = [Cue(text, start, end) for start, end, kept in found if (text := _plain(kept))]
    if not cues:
        raise ValueError("has no subtitles with text")
    return cues
