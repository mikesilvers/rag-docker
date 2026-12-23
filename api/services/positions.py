"""The page or the time each chunk of a file comes from (#1108).

The chunkers return text alone. Each chunk is found again in the parsed
elements, in order, so every strategy, every part of a split file and every
re-chunk gets positions the same way, and no chunk's text changes.
"""
from __future__ import annotations

from bisect import bisect_right
from itertools import accumulate
from pathlib import Path
from typing import Any

# How far past the previous chunk the next one is looked for, in compared
# characters. It is right there unless chunks in between weren't found.
_AHEAD = 200_000
_REPEATING = ("overlap", "language")


class Located(str):
    """A chunk with the position properties to store with it."""

    position: dict[str, Any]


def of(chunk: str) -> dict[str, Any]:
    return dict(getattr(chunk, "position", {}))


def _compared(text: str) -> str:
    # Whitespace and full stops are all the chunkers add or remove.
    return "".join(text.split()).replace(".", "")


def _page(first: Any, last: Any) -> dict[str, Any]:
    page = getattr(getattr(first, "metadata", None), "page_number", None)
    return {} if page is None else {"page": page}


def _time(first: Any, last: Any) -> dict[str, Any]:
    if last.end < first.start:                  # cues out of order
        return {"start_seconds": first.start}
    return {"start_seconds": first.start, "end_seconds": last.end}


_POSITIONS = {".pdf": _page, ".srt": _time, ".vtt": _time}


def locate(path: Path, chunks: list[str], elements: list[Any] | None, settings: Any) -> list[str]:
    """The same chunks, each with its position when the file's type has one."""
    position = _POSITIONS.get(path.suffix.lower())
    if position is None or not elements:
        return chunks
    texts = [_compared(str(element)) for element in elements]
    text = "".join(texts)
    starts = [0, *accumulate(len(t) for t in texts)][:-1]
    # These two repeat up to chunk_overlap characters of the chunk before.
    overlap = settings.chunk_overlap if settings.strategy in _REPEATING else 0
    end = 0
    previous = ""

    def find(piece: str) -> tuple[int, int] | None:
        nonlocal end, previous
        needle = _compared(piece)
        repeated = len(_compared(previous[-overlap:])) if overlap else 0
        previous = piece
        if not needle:
            return None
        # From where the repeat can start, and never a match that ends before
        # the previous chunk did.
        begin = text.find(needle, max(end - repeated, end - len(needle), 0),
                          end + _AHEAD + len(needle))
        if begin < 0:
            return None
        end = begin + len(needle)
        return begin, end

    located = []
    for chunk in chunks:
        found = [span for piece in getattr(chunk, "pieces", [chunk]) if (span := find(piece))]
        chunk = Located(chunk)
        chunk.position = {}
        if found:
            # An element with nothing to compare shares its start with the next
            # one; bisect_right takes the one the character is in.
            first = elements[bisect_right(starts, found[0][0]) - 1]
            last = elements[bisect_right(starts, found[-1][1] - 1) - 1]
            chunk.position = position(first, last)
        located.append(chunk)
    return located
