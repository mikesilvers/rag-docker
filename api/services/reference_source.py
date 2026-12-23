"""The text sources of exact references (#1107): one JSON file per source in the
operator's read-only references folder.

A collection names its source in its answer settings (`reference_source`). The
text a reply shows for a reference comes only from that file, so a file that
can't be used is refused, never read as "nothing there".

The texts can be somebody's licensed property: no error and no log line repeats one.
"""
from __future__ import annotations

import json
import logging
import os
import re
import stat
import threading
import unicodedata
from dataclasses import dataclass
from pathlib import Path

from config import settings

log = logging.getLogger(__name__)

MAX_BYTES = 32 * 1024 * 1024
MAX_NAMES = 2000
MAX_NAME = 100
MAX_LABEL = 200
MAX_TEXT = 20000
MAX_NUMBER = 64
_MAX_PROBLEMS = 5
_MAX_CACHED = 4
_MAX_CACHED_BYTES = 64 * 1024 * 1024   # the files' total size; each parsed source takes more
_FIELDS = ("version", "label", "format", "names", "texts")

NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
# What the parser can read in a question, so an entry it could never find is refused.
NUMBERS = {
    "chapter_verse": re.compile(r"[1-9][0-9]{0,2}:[1-9][0-9]{0,2}"),
    "section": re.compile(r"[0-9][0-9A-Za-z]*(?:[.\-:/][0-9A-Za-z]+)*(?:\([0-9A-Za-z]+(?:[.\-][0-9A-Za-z]+)*\))*"),
}
# Control characters except a line break and a tab, and lone surrogates.
_UNUSABLE = re.compile("[\x00-\x08\x0b-\x1f\x7f-\x9f\ud800-\udfff]")

_TOKEN = re.compile(r"""[,;:!?()\[\]{}]|[^\s,;:!?()\[\]{}"“”„«»]+""")
_DASHES = "-‐‑‒–—−"
_DASH = re.compile(f"[{_DASHES}]")
_EDGES = ".*_'`’‘"


class InvalidReferenceSource(Exception):
    """A reference source can't be used. `problems` says why, by field and entry,
    never with a text from the file."""

    def __init__(self, name: str, problems: str):
        super().__init__(f"The reference source '{name}' can't be used: {problems}.")
        self.name = name
        self.problems = problems


@dataclass(frozen=True)
class Source:
    """One checked source. Shared between questions, so never changed."""
    label: str
    format: str
    texts: dict[str, dict[str, str]]                  # full name -> number -> text, in the file's order
    spellings: dict[tuple[str, ...], tuple[str, ...]]  # words() of a spelling -> the names that have it
    longest: int                                      # words in the longest spelling
    last_verse: dict[str, dict[int, int]]             # chapter_verse: name -> chapter -> last verse


def word_key(word: str) -> str:
    """A word as it is compared: without case, kind of dash or apostrophe, and
    without a dot, quote or Markdown mark at its edge."""
    word = _DASH.sub("-", unicodedata.normalize("NFC", word)).replace("’", "'")
    return unicodedata.normalize("NFC", word.strip(_EDGES).casefold())


def tokens(text: str) -> list[tuple[str, int, int]]:
    """(key, start, end) of each word and punctuation mark of `text`. A dash at a
    word's end is a mark of its own ("Rivers-4:8")."""
    found = []
    for match in _TOKEN.finditer(text):
        raw, start, end = match.group(), match.start(), match.end()
        body = raw.rstrip(_DASHES)
        if body and body != raw:
            found.append((word_key(body), start, start + len(body)))
            found.append(("-", start + len(body), end))
        else:
            found.append((word_key(raw) if body else "-", start, end))
    return [token for token in found if token[0]]


def words(text: str) -> tuple[str, ...]:
    """The comparable words of a name. Commas don't count."""
    return tuple(key for key, _, _ in tokens(text) if key != ",")


def _one_line(text, limit: int) -> bool:
    return (isinstance(text, str) and 1 <= len(text) <= limit and bool(text.strip())
            and not any(unicodedata.category(char) in ("Cc", "Cs", "Zl", "Zp") for char in text))


def _is_name(text) -> bool:
    return _one_line(text, MAX_NAME) and any(char.isalpha() for char in text)


def _no_repeats(pairs: list) -> dict:
    found = dict(pairs)
    if len(found) != len(pairs):
        raise _Refused("the same key appears twice in one JSON object")
    return found


class _Refused(Exception):
    """What is wrong with a file, as text for InvalidReferenceSource."""


def _parse(data: bytes) -> Source:
    try:
        saved = json.loads(data.decode("utf-8"), object_pairs_hook=_no_repeats)
    except UnicodeDecodeError:
        raise _Refused("the file is not UTF-8 text") from None
    except (ValueError, RecursionError):
        raise _Refused("the file is not valid JSON") from None
    if not isinstance(saved, dict):
        raise _Refused("the file is not a JSON object")
    problems = [f"{field}: missing" for field in _FIELDS if field not in saved]
    if set(saved) - set(_FIELDS):
        problems.append(f"there is a field that isn't one of {', '.join(_FIELDS)}")
    if problems:
        raise _Refused("; ".join(problems))

    if type(saved["version"]) is not int or saved["version"] != 1:
        problems.append("version: must be 1")
    if not _one_line(saved["label"], MAX_LABEL):
        problems.append(f"label: must be one line of 1 to {MAX_LABEL} characters")
    number = NUMBERS.get(saved["format"]) if isinstance(saved["format"], str) else None
    if number is None:
        problems.append("format: must be chapter_verse or section")
    names, texts = saved["names"], saved["texts"]
    if not isinstance(names, dict) or not 1 <= len(names) <= MAX_NAMES:
        problems.append(f"names: must be an object with 1 to {MAX_NAMES} names")
    if not isinstance(texts, dict):
        problems.append("texts: must be an object")
    if problems:
        raise _Refused("; ".join(problems))

    for place, (name, others) in enumerate(names.items(), 1):
        if not _is_name(name) or not isinstance(others, list) or not all(map(_is_name, others)):
            problems.append(f"names, entry {place}: must be a name and a list of its other spellings, each one line "
                            f"of 1 to {MAX_NAME} characters with a letter")
        elif name not in texts:
            problems.append(f"names, entry {place}: has no texts")
        if len(problems) >= _MAX_PROBLEMS:
            raise _Refused("; ".join(problems))
    for place, (name, entries) in enumerate(texts.items(), 1):
        if name not in names:
            problems.append(f"texts, entry {place}: its name isn't in names")
        elif not isinstance(entries, dict) or not entries:
            problems.append(f"texts, entry {place}: must be an object with at least one number and its text")
        else:
            for row, (key, text) in enumerate(entries.items(), 1):
                if len(key) > MAX_NUMBER or not number.fullmatch(key):
                    problems.append(f"texts, entry {place}, number {row}: isn't a number of the format "
                                    f"{saved['format']}")
                elif not isinstance(text, str) or not 1 <= len(text) <= MAX_TEXT or not text.strip():
                    problems.append(f"texts, entry {place}, number {row}: the text must be 1 to {MAX_TEXT} "
                                    "characters and not blank")
                elif _UNUSABLE.search(text):
                    problems.append(f"texts, entry {place}, number {row}: the text must not hold control characters "
                                    "(a line break is \\n alone) or lone surrogates")
                if len(problems) >= _MAX_PROBLEMS:
                    break
        if len(problems) >= _MAX_PROBLEMS:
            break
    if problems:
        raise _Refused("; ".join(problems))

    spellings: dict[tuple[str, ...], list[str]] = {}
    last_verse: dict[str, dict[int, int]] = {}
    for name, others in names.items():
        for spelling in (name, *others):
            having = spellings.setdefault(words(spelling), [])
            if name not in having:
                having.append(name)
        if saved["format"] == "chapter_verse":
            last = last_verse.setdefault(name, {})
            for key in texts[name]:
                chapter, verse = map(int, key.split(":"))
                last[chapter] = max(verse, last.get(chapter, 0))
    return Source(label=saved["label"].strip(), format=saved["format"], texts=texts,
                  spellings={key: tuple(having) for key, having in spellings.items()},
                  longest=max(map(len, spellings)), last_verse=last_verse)


def _identity(info: os.stat_result) -> tuple:
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def _path(name: str) -> Path:
    if not NAME.fullmatch(name):
        raise _Refused("its name is not valid")
    return Path(settings.references_dir) / f"{name}.json"


# The last sources used, by path: what the file was, and the Source or what is
# wrong with it. The lock is held while a file is read, so questions that arrive
# together read it once. Its total file size is bounded too.
_cache: dict[str, tuple[tuple, Source | str]] = {}
_lock = threading.Lock()


def _load(name: str) -> Source:
    path = _path(name)
    try:
        # A link is refused, not followed, and a pipe can't hold the request.
        handle = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except FileNotFoundError:
        raise _Refused(f"there is no {name}.json in the references folder") from None
    except OSError as exc:
        if path.is_symlink():
            raise _Refused("the file is not a regular file") from None
        raise _Refused(f"the file can't be read ({type(exc).__name__})") from None
    info = os.fstat(handle)
    if not stat.S_ISREG(info.st_mode):
        os.close(handle)                   # before fdopen, which fails on a folder
        raise _Refused("the file is not a regular file")
    with os.fdopen(handle, "rb") as file:
        known = _cache.get(str(path))
        if known is None or known[0] != _identity(info):
            if info.st_size > MAX_BYTES:
                raise _Refused(f"the file is larger than {MAX_BYTES // 1024 // 1024} MiB")
            try:
                data = file.read(MAX_BYTES + 1)
            except OSError as exc:
                raise _Refused(f"the file can't be read ({type(exc).__name__})") from None
            if len(data) > MAX_BYTES:
                raise _Refused(f"the file is larger than {MAX_BYTES // 1024 // 1024} MiB")
            try:
                result: Source | str = _parse(data)
            except _Refused as exc:
                result = str(exc)
            known = (_identity(info), result)
            _cache.pop(str(path), None)
            if _identity(os.fstat(file.fileno())) == known[0] and len(data) == info.st_size:
                while _cache and (len(_cache) >= _MAX_CACHED or sum(entry[0][2] for entry in _cache.values())
                                  + len(data) > _MAX_CACHED_BYTES):
                    del _cache[next(iter(_cache))]
                _cache[str(path)] = known
    if isinstance(known[1], str):
        raise _Refused(known[1])
    return known[1]


def load(name: str) -> Source:
    """The source `name`, read again only when its file changed.

    Raises InvalidReferenceSource. Blocking: call it in a worker thread.
    """
    try:
        with _lock:
            return _load(name)
    except _Refused as exc:
        problems = str(exc)
    log.warning("The reference source %r can't be used: %s", name, problems)
    raise InvalidReferenceSource(name, problems)
