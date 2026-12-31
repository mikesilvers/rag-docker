"""Pattern-based PII scrubber (#1115), phase 1 of the answer guardrails.

find() locates email addresses, phone numbers, street addresses and ID numbers
(US Social Security numbers, card numbers that pass the Luhn check, and any
other run of nine or more digits) in a text; scrub() replaces each with a
placeholder: [EMAIL], [PHONE], [ADDRESS] or [ID].

It is regular expressions only, standard library, no model. It misses names and
unusual formats (an address with no number, a phone number written in words);
the second phase (RD-361) adds a model-based recognizer. It errs toward
scrubbing: a few plain phrases that look like a street address are replaced
too. The guardrail audit log stores questions through scrub(), and the ingest
scan (RD-358) reuses find().

No pattern nests an unbounded repetition, so the time is linear in the text.
"""
import re
from typing import NamedTuple

KINDS = ("email", "phone", "address", "id")
PLACEHOLDER = {"email": "[EMAIL]", "phone": "[PHONE]", "address": "[ADDRESS]", "id": "[ID]"}


class Match(NamedTuple):
    kind: str
    start: int
    end: int


_NB = r"(?<!\d)"          # a number pattern never starts or ends inside a longer number
_NE = r"(?!\d)"

_STREET_TYPES = ("street|st|avenue|ave|road|rd|boulevard|blvd|lane|ln|drive|dr|court|ct|way|place|pl|"
                 "terrace|ter|circle|cir|highway|hwy|parkway|pkwy")
_WORD_ES = r"[A-Za-z\u00C0-\u00FF'-]+"

# (kind, pattern, check): check(text of the match) decides a candidate the
# pattern alone can't (digit counts, Luhn); None keeps every match.
_PATTERNS: list[tuple[str, re.Pattern, object]] = []


def _digits(text: str) -> str:
    return "".join(ch for ch in text if ch.isdecimal())     # \d matches any script's digits


def _luhn(number: str) -> bool:
    total = 0
    for i, ch in enumerate(reversed(number)):
        n = int(ch)
        if i % 2:
            n *= 2
            if n > 9:
                n -= 9
        total += n
    return total % 10 == 0


def _international(text: str) -> bool:
    return 8 <= len(_digits(text)) <= 15


def _card(text: str) -> bool:
    digits = _digits(text)
    return 13 <= len(digits) <= 19 and _luhn(digits)


def _add(kind: str, pattern: str, check=None, flags: int = 0) -> None:
    _PATTERNS.append((kind, re.compile(pattern, flags), check))


# The look-behind starts a match only at the start of a run, so a long run
# with no @ is scanned once, not once per position.
_add("email", r"(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]+@(?:[A-Za-z0-9-]+\.)+[A-Za-z]{2,}")
# North American numbers: an optional +1 or 1, a three-digit area code (in
# parentheses or not), separated by one space, dot or dash, or not at all.
_add("phone", _NB + r"(?:\+?1[\s.-]?)?(?:\(\d{3}\)\s?|\d{3}[\s.-]?)\d{3}[\s.-]?\d{4}" + _NE)
# International: a leading + and 8 to 15 digits in groups.
_add("phone", r"(?<![\w+])\+\d{1,3}(?:[\s.-]?\d{1,4}){2,5}" + _NE, _international)
_add("id", _NB + r"\d{3}([- ])\d{2}\1\d{4}" + _NE)                    # SSN
_add("id", _NB + r"\d(?:[ -]?\d){12,18}" + _NE, _card)                # card numbers
_add("id", _NB + r"\d{9,}" + _NE)                                     # other long numbers
_add("address", _NB + r"\d{1,6}[A-Za-z]?\s+(?:[A-Za-z0-9.'-]+\s+){1,4}?(?:" + _STREET_TYPES + r")\b\.?"
     r"(?:\s*,?\s*(?:apt|suite|unit|#)\.?\s*[A-Za-z0-9-]+)?", flags=re.IGNORECASE)
_add("address", r"\b(?:calle|avenida|carretera|carr|camino)\.?\s+" + _WORD_ES + r"(?:\s+" + _WORD_ES
     + r"){0,3}?\s+#?\s*\d{1,6}" + _NE, flags=re.IGNORECASE)
_add("address", r"\bp\.?\s?o\.?\s+box\s+\d{1,10}" + _NE, flags=re.IGNORECASE)


def find(text: str) -> list[Match]:
    """The PII in `text`, sorted by start, never overlapping. Where candidates
    overlap, the one that starts first wins, then the longer, then the kind
    first in KINDS."""
    candidates = []
    for kind, pattern, check in _PATTERNS:
        for found in pattern.finditer(text):
            if found.end() == found.start() or (check is not None and not check(found.group())):
                continue
            candidates.append(Match(kind, found.start(), found.end()))
    candidates.sort(key=lambda m: (m.start, m.start - m.end, KINDS.index(m.kind)))
    kept: list[Match] = []
    end = 0
    for match in candidates:
        if match.start >= end:
            kept.append(match)
            end = match.end
    return kept


def scrub(text: str) -> str:
    """`text` with every match of find() replaced by its kind's placeholder."""
    parts = []
    last = 0
    for match in find(text):
        parts.append(text[last:match.start])
        parts.append(PLACEHOLDER[match.kind])
        last = match.end
    parts.append(text[last:])
    return "".join(parts)
