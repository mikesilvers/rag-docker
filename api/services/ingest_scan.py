"""The basic ingest scan (#1114): what a document's text loses or is flagged for
before it is chunked and stored.

Always, in every collection:
- invisible characters: format characters (Unicode Cf: zero-width characters,
  bidi controls, tag characters, the byte-order mark, soft hyphens) and control
  characters other than tab and line feed are removed, line ends become LF and
  the text is normalised to NFC;
- hidden HTML: in .txt, .md and JSON / JSON Lines text, an element hidden by its
  attributes or inline style is removed with its content;
- the source hash: the SHA-256 of the file as uploaded, which the retained-source
  index keeps, is listed in the job result.

Per collection, off unless its ingest settings turn them on (`scan`):
- PII patterns (services/pii_patterns) are replaced by their placeholders, except
  the exact strings of an allowlist;
- person names become [NAME], found by Presidio's spaCy recognizer on the local
  en_core_web_sm model (#1117), with the same allowlist. It loads on first use in
  the process; when it can't load or run, the file fails rather than being stored
  with its names;
- chunks that name an excluded topic aren't stored;
- time ranges a subtitle's rag-metadata.json entry gives as `cuts` are left out;
- transcript checks flag repeated cues, configured phrases and references the
  collection's reference source lacks. Flagged text is still stored;
- the passage check (#1118, `injection_check`): each chunk that matches a
  passage pattern of the built-in prompt-injection list
  (services/injection_patterns), or that the local answer model reads as
  instructions aimed at an AI assistant (services/passage_check), is held for
  review (services/held_passages) instead of stored. When the model can't be
  asked, the file fails.

Each file writes one guardrail event (gate `ingest_scan`) per reason that applied,
never any text. Export-package imports and the operator loader are not scanned:
their chunks are stored as exported.
"""
from __future__ import annotations

import csv
import functools
import logging
import re
import shutil
import sys
import threading
import unicodedata
import uuid
from pathlib import Path
from collections import Counter
from typing import Any, Callable, Iterable, Iterator

from services import audit, injection_patterns, origins, passage_check, pii_patterns, positions, splitter

_log = logging.getLogger(__name__)

GATE = "ingest_scan"
FLAGS_MAX = 100
SOURCE_HASHES_MAX = 1000
# A '<' that doesn't start a tag within this many characters is text.
TAG_MAX = 4096
# A streamed .txt or .md line is scanned for PII in pieces of at most this.
_PIECE = 1 << 20
_SUBTITLES = (".srt", ".vtt")
# HTML elements that have no end tag.
_VOID = frozenset("area base br col embed hr img input link meta source track wbr".split())
# Reasons and their guardrail decision.
PASS_REASONS = ("invisible_characters", "hidden_html", "pii_redacted", "audio_cut",
                "repeated_cue", "phrase", "reference_not_found")
BLOCK_REASONS = ("exclude_topic", "injection_pattern", "instructions", "check_failed")
# The reasons a chunk is held for review (#1118).
HELD_REASONS = ("injection_pattern", "instructions", "check_failed")
_REPEATS = 3
# The name scan (#1117): its placeholder, the most text one call analyses, and
# the spaCy model, the one already in the image (nothing is downloaded).
NAME_PLACEHOLDER = "[NAME]"
_NAME_WINDOW = 10_000
_NAME_MODEL = "en_core_web_sm"


# ── Person names (#1117) ─────────────────────────────────────────────────────

class NamesUnavailable(RuntimeError):
    """The name scan can't load or run. The message never holds document text."""

    def __init__(self, reason: str) -> None:
        super().__init__(f"the name scan (pii_names) can't run: {reason}")


_names_engine: Any = None
# Held while the engine is built and while it analyses: ingest jobs and
# re-chunks run in worker threads at the same time.
_names_lock = threading.Lock()


def _load_names() -> Any:
    """Presidio's analyzer with only its spaCy PERSON recognizer, on the
    installed en_core_web_sm. Called with _names_lock held."""
    import spacy.util
    if not spacy.util.is_package(_NAME_MODEL):
        # Presidio would download a missing model; nothing is downloaded here.
        raise NamesUnavailable(f"the spaCy model {_NAME_MODEL} is not installed")
    from presidio_analyzer import AnalyzerEngine, RecognizerRegistry
    from presidio_analyzer.nlp_engine import NlpEngineProvider
    from presidio_analyzer.predefined_recognizers import SpacyRecognizer
    nlp = NlpEngineProvider(nlp_configuration={
        "nlp_engine_name": "spacy",
        "models": [{"lang_code": "en", "model_name": _NAME_MODEL}],
    }).create_engine()
    registry = RecognizerRegistry(supported_languages=["en"])
    registry.add_recognizer(SpacyRecognizer(supported_language="en", supported_entities=["PERSON"]))
    return AnalyzerEngine(nlp_engine=nlp, registry=registry, supported_languages=["en"])


def _window_cuts(text: str) -> list[int]:
    """Where the windows of `text` end: each at most _NAME_WINDOW characters, cut
    after the last line feed in it, else after the last whitespace, else hard."""
    cuts: list[int] = []
    start = 0
    while len(text) - start > _NAME_WINDOW:
        stop = start + _NAME_WINDOW
        cut = text.rfind("\n", start, stop) + 1
        if cut <= start:
            cut = next((i + 1 for i in range(stop - 1, start - 1, -1) if text[i].isspace()), stop)
        cuts.append(cut)
        start = cut
    cuts.append(len(text))
    return cuts


def name_spans(text: str) -> list[tuple[int, int]]:
    """The (start, end) of each person name in `text`, sorted, never overlapping.
    Raises NamesUnavailable when the scan can't load or run."""
    global _names_engine
    if not any(ch.isalpha() for ch in text):
        return []
    spans: list[tuple[int, int]] = []
    try:
        with _names_lock:
            if _names_engine is None:
                _names_engine = _load_names()   # kept only once it loads
            start = 0
            for cut in _window_cuts(text):
                for found in _names_engine.analyze(text=text[start:cut], language="en", entities=["PERSON"]):
                    spans.append((start + found.start, start + found.end))
                start = cut
    except NamesUnavailable:
        raise
    except Exception as exc:
        raise NamesUnavailable(type(exc).__name__) from exc
    merged: list[tuple[int, int]] = []
    for begin, end in sorted(spans):
        if end <= begin:
            continue
        if merged and begin < merged[-1][1]:
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
        else:
            merged.append((begin, end))
    return merged


# ── Invisible characters ─────────────────────────────────────────────────────

@functools.cache
def _invisible() -> re.Pattern:
    """Every Cf character, and every Cc character but tab and line feed."""
    ranges: list[tuple[int, int]] = []
    for code in range(sys.maxunicode + 1):
        category = unicodedata.category(chr(code))
        if (category == "Cf" or category == "Cc") and code not in (9, 10):
            if ranges and ranges[-1][1] == code - 1:
                ranges[-1] = (ranges[-1][0], code)
            else:
                ranges.append((code, code))
    parts = "".join(re.escape(chr(a)) if a == b else f"{re.escape(chr(a))}-{re.escape(chr(b))}"
                    for a, b in ranges)
    return re.compile(f"[{parts}]")


def clean(text: str) -> tuple[str, int]:
    """`text` with CRLF and CR as LF, without invisible characters, in NFC; and
    how many characters were removed (line ends not counted)."""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text, removed = _invisible().subn("", text)
    if not unicodedata.is_normalized("NFC", text):
        text = unicodedata.normalize("NFC", text)
    return text, removed


# ── Hidden HTML ──────────────────────────────────────────────────────────────

_TAG = re.compile(
    r"<(/?)([A-Za-z][A-Za-z0-9:-]*)"
    r"((?:\s+[^\s\"'>/=]+(?:\s*=\s*(?:\"[^\"]*\"|'[^']*'|[^\s\"'=<>`]+))?)*)"
    r"\s*(/?)>")
_ATTR = re.compile(r"([^\s\"'>/=]+)(?:\s*=\s*(\"[^\"]*\"|'[^']*'|[^\s\"'=<>`]+))?")
_TAG_START = re.compile(r"</?[A-Za-z]")
_ZERO = re.compile(r"[+-]?0*\.?0+(?:[a-z]+|%)?")
_RGBA_WHITE = re.compile(r"rgba\(255,255,255,[^)]*\)")
_WHITE = frozenset({"white", "#fff", "#ffffff", "rgb(255,255,255)"})


def _attributes(text: str) -> dict[str, str]:
    found: dict[str, str] = {}
    for name, value in _ATTR.findall(text):
        if value[:1] in ("'", '"'):
            value = value[1:-1]
        found.setdefault(name.lower(), value)
    return found


def _compact(value: str) -> str:
    value = value.lower()
    value = value.replace("!important", "")
    return "".join(value.split())


def _white(value: str | None) -> bool:
    if value is None:
        return False
    value = _compact(value)
    return value in _WHITE or bool(_RGBA_WHITE.fullmatch(value))


def _style(value: str) -> dict[str, str]:
    declarations: dict[str, str] = {}
    for declaration in value.split(";"):
        prop, sep, val = declaration.partition(":")
        if sep:
            declarations[prop.strip().lower()] = _compact(val)
    return declarations


def is_hidden(tag: str, attributes: dict[str, str]) -> bool:
    """Whether a start tag hides its element (spec S2.2)."""
    if "hidden" in attributes:
        return True
    if attributes.get("aria-hidden", "").strip().lower() == "true":
        return True
    if tag == "font" and _white(attributes.get("color")):
        return True
    style = _style(attributes.get("style", ""))
    if style.get("display") == "none" or style.get("visibility") in ("hidden", "collapse"):
        return True
    for prop in ("font-size", "opacity"):
        if prop in style and _ZERO.fullmatch(style[prop]):
            return True
    color = style.get("color")
    if color is not None:
        if _white(color):
            return True
        if color and color in (style.get("background-color"), style.get("background")):
            return True
    return False


class Hidden:
    """Removes hidden HTML elements from a stream of text fed in pieces. Tags that
    don't hide anything, and all other text, are given back exactly."""

    def __init__(self) -> None:
        self._held = ""           # a '<' and what follows, not yet known to be a tag
        self._tag: str | None = None   # the hidden element being removed
        self._depth = 0
        self.removed = 0

    def feed(self, text: str) -> str:
        return self._run(self._held + text, final=False)

    def end(self) -> str:
        """The rest, at the end of the stream; an element left open is removed."""
        out = self._run(self._held, final=True)
        self._tag, self._depth = None, 0
        return out

    def _run(self, data: str, final: bool) -> str:
        self._held = ""
        out: list[str] = []
        i = 0
        while True:
            j = data.find("<", i)
            if j < 0:
                if self._tag is None:
                    out.append(data[i:])
                break
            if self._tag is None:
                out.append(data[i:j])
            match = _TAG.match(data, j, min(len(data), j + TAG_MAX))
            if match is None:
                rest = len(data) - j
                could_be = _TAG_START.match(data, j) is not None or rest < 2 or data[j:j + 2] == "</"
                if not final and rest < TAG_MAX and could_be:
                    self._held = data[j:]
                    break
                if self._tag is None:
                    out.append("<")
                i = j + 1
                continue
            self._tag_found(match, out)
            i = match.end()
        return "".join(out)

    def _tag_found(self, match: re.Match, out: list[str]) -> None:
        closing, name, attrs, slash = match.group(1), match.group(2).lower(), match.group(3), match.group(4)
        if self._tag is not None:
            if name == self._tag:
                if closing:
                    self._depth -= 1
                    if self._depth == 0:
                        self._tag = None
                elif not slash:
                    self._depth += 1
            return
        if not closing and is_hidden(name, _attributes(attrs)):
            self.removed += 1
            if not slash and name not in _VOID:
                self._tag, self._depth = name, 1
            return
        out.append(match.group(0))


# ── Matching phrases ─────────────────────────────────────────────────────────

def phrase_pattern(phrases: Iterable[str]) -> re.Pattern | None:
    """Whole-word, case-insensitive matching of any of `phrases`; their spaces
    match any run of whitespace. None when there are none."""
    alternatives = []
    for phrase in phrases:
        words = phrase.split()
        if words:
            alternatives.append(r"\s+".join(re.escape(word) for word in words))
    if not alternatives:
        return None
    # A boundary is a change between a word character and anything else, on
    # each side of the phrase, whatever its own first and last characters are.
    return re.compile(r"(?<!\w)(?:" + "|".join(alternatives) + r")(?!\w)", re.IGNORECASE)


def _plain(text: str) -> str:
    return " ".join(text.casefold().split())


# ── The scan of one file ─────────────────────────────────────────────────────

class Scanner:
    """The scan of one file: its settings, and what it found."""

    def __init__(self, collection: str, name: str, settings: Any = None,
                 cuts: Iterable[tuple[float, float]] = (), reference: Any = None,
                 released: Iterable[str] = ()) -> None:
        from models.schemas import ScanSettings
        self.collection, self.name = collection, name
        self.settings = settings if settings is not None else ScanSettings()
        self.subtitle = name.lower().endswith(_SUBTITLES)
        self.cuts = list(cuts) if self.settings.audio_cuts and self.subtitle else []
        self.checks = bool(self.settings.transcript_checks and self.subtitle)
        self.reference = reference if self.checks else None
        self.allow = {entry.casefold() for entry in self.settings.pii_allow}
        self.exclude = phrase_pattern(self.settings.exclude_topics)
        self.phrases = phrase_pattern(self.settings.transcript_phrases) if self.checks else None
        self.counts = {"invisible_removed": 0, "hidden_removed": 0, "pii_redacted": 0,
                       "chunks_excluded": 0, "cues_cut": 0, "chunks_held": 0}
        self.flags: list[tuple[float | None, float | None, str]] = []
        # The passage check (#1118): the SHA-256 of text released from review
        # for this file (a re-chunk stores it unchecked), and the chunks held
        # since take_held() last ran: (chunk, reason, pattern id, model reason).
        self.check = bool(self.settings.injection_check)
        self.released = set(released)
        self.held_now: list[tuple[Any, str, str | None, str | None]] = []
        self.held_reasons: Counter = Counter()

    # Text ----------------------------------------------------------------

    def _clean(self, text: str) -> str:
        text, removed = clean(text)
        self.counts["invisible_removed"] += removed
        return text

    def pii(self, text: str) -> str:
        """`text` with its PII patterns and person names replaced by placeholders,
        as the scan's `pii` and `pii_names` settings say."""
        if not (self.settings.pii or self.settings.pii_names) or not text:
            return text
        found: list[tuple[int, int, str]] = []
        if self.settings.pii:
            for match in pii_patterns.find(text):
                if text[match.start:match.end].strip().casefold() not in self.allow:
                    found.append((match.start, match.end, pii_patterns.PLACEHOLDER[match.kind]))
        if self.settings.pii_names:
            patterns = list(found)
            for start, end in name_spans(text):
                if text[start:end].strip().casefold() in self.allow:
                    continue
                # A name inside a redacted pattern match keeps the pattern's placeholder.
                if any(start < p_end and end > p_start for p_start, p_end, _ in patterns):
                    continue
                found.append((start, end, NAME_PLACEHOLDER))
            found.sort()
        if not found:
            return text
        parts: list[str] = []
        last = 0
        for start, end, placeholder in found:
            parts.append(text[last:start])
            parts.append(placeholder)
            last = end
            self.counts["pii_redacted"] += 1
        parts.append(text[last:])
        return "".join(parts)

    def text(self, text: str, html: bool = False) -> str:
        """One unit's text, scanned whole."""
        text = self._clean(text)
        if html:
            hidden = Hidden()
            text = hidden.feed(text) + hidden.end()
            self.counts["hidden_removed"] += hidden.removed
        return self.pii(text)

    # Units: the splitter's hook for JSON, JSON Lines, PDF, DOCX, subtitles --

    def units(self, units: Iterator[Any], ftype: str, path: Path) -> Iterator[Any]:
        html = ftype in ("json", "jsonl")
        run: list[Any] = []        # identical cues in a row
        try:
            for unit in units:
                element = unit.element
                text = self.text(unit.text, html=html)
                if not text.strip():
                    continue
                if element is not None and text != unit.text:
                    element = splitter._new_element(element, text)
                if self._is_cue(element):
                    if self._cut(element):
                        self.counts["cues_cut"] += 1
                        continue
                    if self.checks:
                        run = self._check_cue(element, run)
                yield type(unit)(text, unit.kind, unit.ordinal, element, unit.cells)
        finally:
            close = getattr(units, "close", None)
            if close is not None:
                close()
        self._end_run(run)

    @staticmethod
    def _is_cue(element: Any) -> bool:
        return element is not None and hasattr(element, "start") and hasattr(element, "end")

    def _cut(self, cue: Any) -> bool:
        return any(cue.start < end and cue.end > start for start, end in self.cuts)

    def _flag(self, start: float | None, end: float | None, reason: str) -> None:
        self.flags.append((start, end, reason))

    def _check_cue(self, cue: Any, run: list[Any]) -> list[Any]:
        if self.phrases is not None and self.phrases.search(cue.text):
            self._flag(cue.start, cue.end, "phrase")
        if run and _plain(run[-1].text) == _plain(cue.text):
            run.append(cue)
            return run
        self._end_run(run)
        return [cue]

    def _end_run(self, run: list[Any]) -> None:
        if len(run) >= _REPEATS:
            self._flag(run[0].start, run[-1].end, "repeated_cue")

    # Chunks ----------------------------------------------------------------

    def chunks(self, chunks: list[Any], path: Path | None = None) -> list[Any]:
        """The chunks to store: those naming an excluded topic are dropped, and
        with the passage check on, those it holds are set aside (take_held).
        The rest keep their order and their positions."""
        kept = []
        for chunk in chunks:
            if self.exclude is not None and self.exclude.search(str(chunk)):
                self.counts["chunks_excluded"] += 1
                continue
            kept.append(chunk)
        if self.check:
            kept = [chunk for chunk in kept if not self._held(chunk)]
        if self.reference is not None:
            from services import reference_lookup
            for chunk in kept:
                if reference_lookup.unmatched(str(chunk), self.reference):
                    where = positions.of(chunk)
                    self._flag(where.get("start_seconds"), where.get("end_seconds"),
                               "reference_not_found")
        return kept

    # Streamed text: the cleaned copy a .txt, .md or .csv is chunked from ----

    def _held(self, chunk: Any) -> bool:
        """The passage check of one chunk (#1118): True when it is held.
        passage_check.CheckUnavailable propagates, and the file fails."""
        from services import held_passages
        text = str(chunk)
        if self.released and held_passages.text_hash(text) in self.released:
            return False
        pattern = injection_patterns.match(text, "passage")
        if pattern is not None:
            reason, why = "injection_pattern", None
        else:
            label, why = passage_check.check(text)
            if label == passage_check.CLEAN:
                return False
            reason = label
        self.held_now.append((chunk, reason, pattern, why))
        self.held_reasons[reason] += 1
        self.counts["chunks_held"] += 1
        return True

    def take_held(self) -> list[tuple[Any, str, str | None, str | None]]:
        """The chunks held since the last call, which forgets them."""
        held, self.held_now = self.held_now, []
        return held

    def copy_text(self, path: Path, ftype: str, dest: Path) -> None:
        encoding = splitter.text_encoding(path)
        with path.open("r", encoding=encoding, newline="") as source, \
                dest.open("w", encoding="utf-8", newline="") as out:
            if ftype == "csv":
                self._copy_csv(source, out)
            else:
                self._copy_lines(source, out)

    def _copy_lines(self, source: Any, out: Any) -> None:
        hidden = Hidden()
        pending = ""              # output not yet scanned for PII: no complete line
        after_cr = False
        while True:
            piece = source.readline(_PIECE)
            if not piece:
                break
            if after_cr and piece.startswith("\n"):
                piece = piece[1:]    # the LF of a CRLF split between two pieces
            after_cr = piece.endswith("\r")
            pending += hidden.feed(self._clean(piece))
            pending = self._write_lines(pending, out)
        pending += hidden.end()
        self.counts["hidden_removed"] += hidden.removed
        if pending:
            out.write(self.pii(pending))

    def _write_lines(self, pending: str, out: Any) -> str:
        cut = pending.rfind("\n") + 1
        if cut == 0 and len(pending) < _PIECE:
            return pending
        if cut == 0:
            cut = len(pending)
        out.write(self.pii(pending[:cut]))
        return pending[cut:]

    def _copy_csv(self, source: Any, out: Any) -> None:
        try:
            from unstructured.partition.csv import CSV_FIELD_LIMIT
            csv.field_size_limit(CSV_FIELD_LIMIT)
        except ImportError:
            pass
        dialect = splitter._csv_dialect(source)
        for cells in csv.reader(source, dialect):
            out.write(splitter._csv_row([self.pii(self._clean(cell)) for cell in cells], dialect))

    # What it found ---------------------------------------------------------

    def reasons(self) -> list[tuple[str, str]]:
        found = {
            "invisible_characters": self.counts["invisible_removed"],
            "hidden_html": self.counts["hidden_removed"],
            "pii_redacted": self.counts["pii_redacted"],
            "audio_cut": self.counts["cues_cut"],
            "exclude_topic": self.counts["chunks_excluded"],
        }
        for _, _, reason in self.flags:
            found[reason] = found.get(reason, 0) + 1
        found.update(self.held_reasons)
        order = PASS_REASONS + BLOCK_REASONS
        return [(reason, "block" if reason in BLOCK_REASONS else "pass")
                for reason in order if found.get(reason)]

    def log_events(self) -> None:
        """One guardrail event per reason that applied: no text, no count."""
        for reason, decision in self.reasons():
            audit.guardrail(GATE, decision, reason, collection=self.collection, target=self.name)

    def finish(self, job: dict, label: str, held: Iterable[dict] = ()) -> None:
        """Add what this file's scan found to the job, then log its events.
        `held` is the file's saved held passages (services/held_passages)."""
        summary = job.setdefault("scan", empty_summary())
        for key, value in self.counts.items():
            summary[key] = summary.get(key, 0) + value
        flags = summary.setdefault("flags", [])
        for start, end, reason in self.flags:
            if len(flags) < FLAGS_MAX:
                flags.append({"file": label, "start_seconds": start, "end_seconds": end, "reason": reason})
            else:
                summary["flags_omitted"] = summary.get("flags_omitted", 0) + 1
        listed = summary.setdefault("held", [])
        for passage in held:
            if len(listed) < FLAGS_MAX:
                listed.append({"file": label, "id": passage["id"], "reason": passage["reason"],
                               "pattern": passage["pattern"]})
            else:
                summary["held_omitted"] = summary.get("held_omitted", 0) + 1
        self.log_events()


def empty_summary() -> dict:
    return {"invisible_removed": 0, "hidden_removed": 0, "pii_redacted": 0, "chunks_excluded": 0,
            "cues_cut": 0, "flags": [], "flags_omitted": 0, "chunks_held": 0, "held": [],
            "held_omitted": 0}



def add_hash(job: dict, label: str, digest: str) -> None:
    """A retained file's SHA-256, in the job result (at most SOURCE_HASHES_MAX)."""
    hashes = job.setdefault("source_hashes", [])
    if len(hashes) < SOURCE_HASHES_MAX:
        hashes.append({"file": label, "sha256": digest})
    else:
        job["source_hashes_omitted"] = job.get("source_hashes_omitted", 0) + 1


def make(collection: str, name: str, origin: dict | None,
         released: Iterable[str] = ()) -> Scanner:
    """The scan of one file, with the collection's settings as they are now.
    `released` is the file's released hashes (a re-chunk, #1118)."""
    from services import ingest_config
    settings = ingest_config.scan_settings(collection)
    reference = None
    if settings.transcript_checks and name.lower().endswith(_SUBTITLES):
        reference = _reference(collection)
    return Scanner(collection, name, settings, origins.cuts_of(origin), reference, released)


def _reference(collection: str) -> Any:
    """The collection's reference source, or None: none is set, or it can't be
    loaded (logged, without any text)."""
    from services import answer_config, reference_source
    try:
        name = answer_config.resolve(collection)[0].get("reference_source")
        return reference_source.load(name) if name else None
    except Exception as exc:
        _log.warning("Ingest scan of %r: the reference source can't be loaded (%s); "
                     "references are not checked", collection, type(exc).__name__)
        return None


def split_file(path: Path, settings: splitter.Settings, parse: Callable, chunk: Callable,
               scanner: Scanner) -> Iterator[tuple[str, list[Any]]]:
    """splitter.split_file on the scanned text. Every (kind, chunks) the splitter
    gives comes out, its chunks filtered, so part numbers don't change."""
    ftype = splitter.file_type(path)
    if ftype in splitter._STREAMED_TEXT:
        folder = path.parent / f".scan-{uuid.uuid4().hex}"
        folder.mkdir()
        try:
            copy = folder / path.name
            scanner.copy_text(path, ftype, copy)
            for kind, chunks in splitter.split_file(copy, settings, parse, chunk):
                yield kind, scanner.chunks(chunks, path)
        finally:
            shutil.rmtree(folder, ignore_errors=True)
        return
    for kind, chunks in splitter.split_file(path, settings, parse, chunk, scanner):
        yield kind, scanner.chunks(chunks, path)
