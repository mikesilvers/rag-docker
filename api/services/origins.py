"""Where a document came from: its public URL, its own date and the date it was
added (#1108).

The first two arrive in a `rag-metadata.json` uploaded beside the documents or
inside a ZIP, a JSON object of file name to {"url": ..., "date": ...}; a subtitle's
entry may also give "cuts", the time ranges the ingest scan leaves out (#1114). Ingest sets
the added date, the time of the document's latest upload. They are stored with the
document's chunks and in the retained source index, and shown with a citation,
where the URL becomes a link to the exact page or second.
"""
from __future__ import annotations

import json
import math
import posixpath
import re
from datetime import date, datetime, timezone
from pathlib import PurePosixPath
from typing import Any, Iterable
from urllib.parse import SplitResult, urlsplit, urlunsplit

FILE_NAME = "rag-metadata.json"
MAX_METADATA_BYTES = 5_000_000
MAX_URL_CHARACTERS = 2048
_MAX_NAMED = 10

_DATE = re.compile(r"([0-9]{4})(?:-([0-9]{2})(?:-([0-9]{2}))?)?")
_ADDED = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z")
_ADDED_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
_YOUTUBE = ("youtube.com", "youtu.be", "youtube-nocookie.com")
_MEDIA = {".mp4", ".m4v", ".mov", ".webm", ".ogv", ".mp3", ".m4a", ".aac", ".ogg", ".oga",
          ".opus", ".wav", ".flac"}


def is_metadata_file(name: str) -> bool:
    return PurePosixPath(name).name.lower() == FILE_NAME


def check_url(value: Any) -> str:
    """The URL, when it is one a citation may link to; ValueError with the reason."""
    if not isinstance(value, str):
        raise ValueError("the url is not text")
    if len(value) > MAX_URL_CHARACTERS:
        raise ValueError(f"the url is over {MAX_URL_CHARACTERS:,} characters")
    # isprintable() is false for control characters, lone surrogates and every
    # separator but the plain space.
    if not value.isprintable() or " " in value or "\\" in value:
        raise ValueError("the url has a space, a control character or a backslash")
    try:
        parts = urlsplit(value)
        host, _ = parts.hostname, parts.port
    except ValueError:
        raise ValueError("the url is not valid") from None
    if parts.scheme not in ("http", "https") or not host:
        raise ValueError("the url must start with http:// or https:// and name a host")
    if "@" in parts.netloc:
        raise ValueError("the url has a user name or password")
    return value


def check_date(value: Any) -> str:
    """The date, when it is a real YYYY, YYYY-MM or YYYY-MM-DD; ValueError otherwise."""
    match = _DATE.fullmatch(value) if isinstance(value, str) else None
    try:
        if match is None:
            raise ValueError
        date(int(match[1]), int(match[2] or 1), int(match[3] or 1))
    except ValueError:
        raise ValueError("the date is not a real date written YYYY, YYYY-MM or YYYY-MM-DD") from None
    return value


def added(moment: datetime) -> str:
    """An upload's time as it is stored: UTC, in whole seconds."""
    return moment.astimezone(timezone.utc).strftime(_ADDED_FORMAT)


def check_added(value: Any) -> str:
    """The added date, when it is a real time just as `added` writes it; ValueError otherwise."""
    if not isinstance(value, str) or not _ADDED.fullmatch(value):
        raise ValueError("the added date is not written YYYY-MM-DDTHH:MM:SSZ")
    datetime.strptime(value, _ADDED_FORMAT)
    return value


MAX_CUTS = 100
_TIME = re.compile(r"(?:([0-9]{1,2}):)?([0-5]?[0-9]):([0-5][0-9])(?:\.([0-9]{1,3}))?")
_CUT_SUFFIXES = (".srt", ".vtt")


def _seconds(value: Any) -> float:
    if isinstance(value, bool):
        raise ValueError
    if isinstance(value, (int, float)):
        seconds = float(value)
        if not math.isfinite(seconds) or seconds < 0:
            raise ValueError
        return seconds
    match = _TIME.fullmatch(value) if isinstance(value, str) else None
    if match is None:
        raise ValueError
    hours, minutes, seconds, fraction = match.groups()
    return (int(hours or 0) * 3600 + int(minutes) * 60 + int(seconds)
            + (int(fraction.ljust(3, "0")) / 1000 if fraction else 0.0))


def check_cuts(value: Any) -> list[list[float]]:
    """The time ranges to leave out of a subtitle file (#1114), as [start, end]
    seconds; ValueError otherwise. A time is seconds or [[H]H:]MM:SS[.fff]."""
    if not isinstance(value, list) or not 1 <= len(value) <= MAX_CUTS:
        raise ValueError(f"the cuts must be a list of 1 to {MAX_CUTS} [start, end] time ranges")
    cuts = []
    for number, pair in enumerate(value, 1):
        try:
            if not isinstance(pair, list) or len(pair) != 2:
                raise ValueError
            start, end = _seconds(pair[0]), _seconds(pair[1])
        except ValueError:
            raise ValueError(f"cut {number} is not a [start, end] pair of times written as seconds "
                             "or [[H]H:]MM:SS[.fff]") from None
        if start >= end:
            raise ValueError(f"cut {number} does not start before it ends")
        cuts.append([start, end])
    return cuts


# What a metadata file may give, then everything that is stored.
_CHECKS = {"url": check_url, "date": check_date, "cuts": check_cuts}
_STORED = {**_CHECKS, "added": check_added}
_PROPERTIES = {"url": "source_url", "date": "source_date", "added": "added_at"}


def clean(value: Any) -> dict[str, Any]:
    """The valid parts of a stored {url, date, added, cuts}. The source index can come from
    an imported package, so a value that fails is dropped instead of trusted."""
    kept = {}
    for key, check in _STORED.items():
        try:
            kept[key] = check(value.get(key) if isinstance(value, dict) else None)
        except ValueError:
            pass
    return kept


def properties(origin: dict[str, str] | None) -> dict[str, str]:
    """An origin as the chunk properties that hold it. Its cuts are not one."""
    return {_PROPERTIES[key]: value for key, value in (origin or {}).items() if key in _PROPERTIES}


def cuts_of(origin: dict[str, Any] | None) -> list[tuple[float, float]]:
    """An origin's cuts (#1114), none when it has none or they are not valid."""
    try:
        return [(start, end) for start, end in check_cuts((origin or {}).get("cuts"))]
    except ValueError:
        return []


def _quoted(name: str) -> str:
    # repr: a name can hold a newline, or a character that can't be encoded.
    return repr(name if len(name) <= 200 else name[:200] + "...")


def _no_repeats(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    found: dict[str, Any] = {}
    for key, value in pairs:
        if key in found:
            raise ValueError(f"{_quoted(key)} is in it twice")
        found[key] = value
    return found


def parse(data: bytes, folder: str = "") -> dict[str, dict[str, str]]:
    """A metadata file's entries, by the logical name of the file each is for.
    Names are relative to `folder`, the one the metadata file is in. ValueError
    names the entry that is wrong."""
    if len(data) > MAX_METADATA_BYTES:
        raise ValueError(f"it is over {MAX_METADATA_BYTES // 1_000_000} MB")
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise ValueError("it is not UTF-8 text") from None
    try:
        content = json.loads(text, object_pairs_hook=_no_repeats)
    except json.JSONDecodeError as exc:
        raise ValueError(f"it is not valid JSON ({exc.msg}, line {exc.lineno})") from None
    except RecursionError:
        raise ValueError("it is not valid JSON (nested too deeply)") from None
    if not isinstance(content, dict):
        raise ValueError("it must be a JSON object of file names")

    found: dict[str, dict[str, str]] = {}
    for name, value in content.items():
        path = posixpath.normpath(name) if name else "."
        if path in (".", "..") or path.startswith(("/", "../")):
            raise ValueError(f"{_quoted(name)} doesn't name a file in its folder")
        logical = posixpath.join(folder, path)
        if logical in found:
            raise ValueError(f"{_quoted(name)} is in it twice")
        if not isinstance(value, dict) or not value or not set(value) <= set(_CHECKS):
            raise ValueError(f'{_quoted(name)} must have "url", "date", "cuts" or more of them, '
                             'and nothing else')
        if "cuts" in value and not path.lower().endswith(_CUT_SUFFIXES):
            raise ValueError(f"{_quoted(name)}: cuts are only for .srt and .vtt files")
        try:
            found[logical] = {key: _CHECKS[key](value[key]) for key in value}
        except ValueError as exc:
            raise ValueError(f"{_quoted(name)}: {exc}") from None
    return found


class Collector:
    """The metadata files of one upload."""

    def __init__(self) -> None:
        self.entries: dict[str, dict[str, str]] = {}
        self.size = 0                       # bytes of every metadata file added

    def add(self, data: bytes, folder: str = "") -> None:
        # One limit for the whole upload, so the entries kept stay bounded however
        # many folders hold a file. One file over it keeps parse's own reason.
        self.size += len(data)
        if len(data) <= MAX_METADATA_BYTES < self.size:
            raise ValueError(f"this upload's {FILE_NAME} files are over "
                             f"{MAX_METADATA_BYTES // 1_000_000} MB together")
        for name, value in parse(data, folder).items():
            if self.entries.setdefault(name, value) != value:
                raise ValueError(f"{_quoted(name)} has different values in another {FILE_NAME}")

    def unmatched(self, names: Iterable[str]) -> list[str]:
        """Lines for the job's `skipped`: entries that name no uploaded document."""
        missing = sorted(set(self.entries) - set(names))
        lines = [f"{_quoted(name)} (named in {FILE_NAME}, but not among the uploaded documents)"
                 for name in missing[:_MAX_NAMED]]
        if len(missing) > _MAX_NAMED:
            lines.append(f"{len(missing) - _MAX_NAMED:,} more names in {FILE_NAME} "
                         "(not among the uploaded documents)")
        return lines


def link(url: Any, page: int | None = None, start: float | None = None) -> str | None:
    """The stored URL, opened at the page or second where the site supports it."""
    try:
        parts = urlsplit(check_url(url))
    except ValueError:
        return None
    if start is not None:
        host = parts.hostname or ""
        if any(host == site or host.endswith("." + site) for site in _YOUTUBE):
            return _youtube(parts, int(start))
        if PurePosixPath(parts.path).suffix.lower() in _MEDIA and not parts.fragment:
            return urlunsplit(parts._replace(fragment=f"t={int(start)}"))
    elif page is not None and not parts.fragment:
        return urlunsplit(parts._replace(fragment=f"page={page}"))
    return url


def _youtube(parts: SplitResult, seconds: int) -> str:
    # The other parameters stay exactly as they were written.
    query = [p for p in parts.query.split("&") if p and p.split("=")[0] not in ("t", "start")]
    query.append(f"{'start' if parts.path.startswith('/embed/') else 't'}={seconds}")
    return urlunsplit(parts._replace(query="&".join(query)))
