"""The input filter of the answer guardrails (#1110): what a question may hold
before any model sees it, and how often it may be asked.

clean() is pure. It normalizes a question to NFC, refuses the code points no
question needs (unpaired surrogates, private-use and unassigned ones), removes
the invisible ones (control and format characters, stray variation selectors),
refuses a word that mixes Latin letters with Cyrillic or Greek ones, as
look-alike text does, and flags runs that look encoded (base64, hex, percent or
backslash escapes) and text that matches a question pattern of the built-in
prompt-injection list (#1118, services/injection_patterns.py), which pass: a
pattern match is logged, never refused. It runs on POST /query and on POST
/anonymous-qa/query, and the cleaned text is what is answered. Any other
script, language, emoji or punctuation is kept as it is.

QueryLimiter holds the signed-in `/query` limits per user and per client
address in memory, in 60-second windows (services/rate_window.py): a restart
resets them. Each decision that refuses, or flags, a question writes a
guardrail event of gate `input_filter` (services/audit.py).
"""
from __future__ import annotations

import asyncio
import re
import time
import unicodedata
from dataclasses import dataclass

from auth import access
from config import settings
from services import audit, injection_patterns, rate_window
from utils import api_error

GATE = "input_filter"

# Kept control characters; every other one (Cc) is removed.
_KEPT_CONTROLS = frozenset("\t\n")
_REFUSED_CATEGORIES = {"Cs": "surrogate", "Co": "private_use", "Cn": "unassigned"}
_EMOJI_SELECTORS = frozenset("\ufe0e\ufe0f")
_EMOJI_BASES = frozenset("0123456789#*")

CHARACTER_REASONS = ("surrogate", "private_use", "unassigned")
MIXED_SCRIPT = "mixed_script"

_CHARACTERS_MESSAGE = ("The question holds characters that can't be used: private-use, unassigned or "
                       "unpaired surrogate code points. Remove them and ask again.")
_MIXED_MESSAGE = ("A word in the question mixes Latin letters with Cyrillic or Greek ones, as look-alike "
                  "text does. Write each word in one alphabet and ask again.")

# Runs that look encoded. None nests an unbounded repetition, so the time is
# linear in the text.
_BASE64 = re.compile(r"(?<![A-Za-z0-9+/_-])[A-Za-z0-9+/_-]{40,}={0,2}")
_HEX = re.compile(r"(?:0[xX])?[0-9A-Fa-f]{32,}")
_PERCENT = re.compile(r"(?:%[0-9A-Fa-f]{2}){8,}")
_ESCAPES = re.compile(r"(?:\\u[0-9A-Fa-f]{4}){4,}|(?:\\x[0-9A-Fa-f]{2}){4,}")


@dataclass(frozen=True)
class Cleaned:
    text: str                # the cleaned text; the text as given when refused
    refused: str | None      # a reason in CHARACTER_REASONS or MIXED_SCRIPT, or None
    flags: tuple = ()        # "invisible_removed", "encoded_run", "injection_pattern" (only when not refused)


def _is_selector(ch: str) -> bool:
    code = ord(ch)
    return 0xFE00 <= code <= 0xFE0F or 0xE0100 <= code <= 0xE01EF


def _script(ch: str) -> str:
    return unicodedata.name(ch, "").split(" ", 1)[0]


def _mixed(text: str) -> bool:
    """Whether a word (a run of letters and marks) holds Latin letters and
    Cyrillic or Greek ones."""
    scripts: set = set()
    for ch in text + " ":
        if unicodedata.category(ch)[0] in "LM":
            scripts.add(_script(ch))
            continue
        if "LATIN" in scripts and ("CYRILLIC" in scripts or "GREEK" in scripts):
            return True
        scripts.clear()
    return False


def _base64_run(text: str) -> bool:
    for match in _BASE64.finditer(text):
        run = match.group()
        if (any(c.isdigit() for c in run) and any("a" <= c <= "z" for c in run)
                and any("A" <= c <= "Z" for c in run)):
            return True
    return False


def _encoded(text: str) -> bool:
    return bool(_HEX.search(text) or _PERCENT.search(text) or _ESCAPES.search(text) or _base64_run(text))


def clean(text: str) -> Cleaned:
    """The question as it is answered, or the reason it is refused."""
    normal = unicodedata.normalize("NFC", text)
    kept: list[str] = []
    removed = False
    for ch in normal:
        category = unicodedata.category(ch)
        reason = _REFUSED_CATEGORIES.get(category)
        if reason is not None:
            return Cleaned(text, reason)
        if _is_selector(ch):
            if ch in _EMOJI_SELECTORS and kept and (
                    kept[-1] in _EMOJI_BASES or unicodedata.category(kept[-1]) == "So"):
                kept.append(ch)
            else:
                removed = True
            continue
        if (category == "Cc" and ch not in _KEPT_CONTROLS) or category == "Cf":
            removed = True
            continue
        if category in ("Zl", "Zp"):
            kept.append("\n")
            removed = True
            continue
        kept.append(ch)
    cleaned = "".join(kept)
    if _mixed(cleaned):
        return Cleaned(text, MIXED_SCRIPT)
    flags = []
    if removed:
        flags.append("invisible_removed")
    if _encoded(cleaned):
        flags.append("encoded_run")
    if injection_patterns.match(cleaned, "question"):
        flags.append("injection_pattern")
    return Cleaned(cleaned, None, tuple(flags))


def refusal_response(reason: str):
    """The 422 for a question clean() refused."""
    if reason == MIXED_SCRIPT:
        return api_error(422, "QUESTION_MIXED_SCRIPT", _MIXED_MESSAGE)
    return api_error(422, "QUESTION_CHARACTERS_REFUSED", _CHARACTERS_MESSAGE, detail={"reason": reason})


def too_long_response(limit: int):
    return api_error(422, "QUESTION_TOO_LONG", f"The question is longer than {limit} characters.",
                     detail={"max_chars": limit})


def limited_response(refusal: rate_window.Refusal):
    response = api_error(429, refusal.code, refusal.message)
    response.headers["Retry-After"] = str(refusal.retry_after)
    return response


# ── Guardrail events ─────────────────────────────────────────────────────────

def block(reason: str, **where) -> None:
    """One block event; `where` is what audit.guardrail takes (question,
    collection, request, anonymous)."""
    audit.guardrail(GATE, "block", reason, **where)


def events(cleaned: Cleaned, **where) -> None:
    """A pass event for each flag of an admitted question."""
    for flag in cleaned.flags:
        audit.guardrail(GATE, "pass", flag, **where)


# ── The signed-in limits ─────────────────────────────────────────────────────

def _now() -> float:
    """The limits' clock (the tests patch it)."""
    return time.time()


def principal_key(request):
    """The signed-in caller's user id (a service key's too), or None."""
    principal = access.principal_of(request)
    return principal.user_id if principal is not None else None


def address_of(request):
    """The proxy sets X-Real-IP to the client's address; X-Forwarded-For is never read."""
    if request is None:
        return None
    return request.headers.get("x-real-ip") or (request.client.host if request.client else None)


class QueryLimiter:
    """Questions admitted per user and per client address in any 60 seconds,
    decided under one lock. A limit of 0 is off; a missing key isn't counted."""

    def __init__(self):
        self._lock = asyncio.Lock()
        self.per_user = rate_window.Windows()
        self.per_address = rate_window.Windows()

    async def admit(self, user, address) -> rate_window.Refusal | None:
        """None when admitted (and counted); otherwise the refusal, and nothing is counted."""
        async with self._lock:
            now = _now()
            self.per_user.prune(now)
            self.per_address.prune(now)
            user_limit = settings.query_per_user_per_minute
            address_limit = settings.query_per_address_per_minute
            count_user = bool(user_limit) and user is not None
            count_address = bool(address_limit) and address is not None
            if count_user and self.per_user.count(user) >= user_limit:
                return rate_window.Refusal(
                    "USER_RATE_LIMITED", "Too many questions from your account. Wait a minute and try again.",
                    rate_window.retry_after(self.per_user.oldest(user), now))
            if count_address and self.per_address.count(address) >= address_limit:
                return rate_window.Refusal(
                    "ADDRESS_RATE_LIMITED", "Too many questions from your address. Wait a minute and try again.",
                    rate_window.retry_after(self.per_address.oldest(address), now))
            if count_user:
                self.per_user.add(user, now)
            if count_address:
                self.per_address.add(address, now)
            return None


limiter = QueryLimiter()
