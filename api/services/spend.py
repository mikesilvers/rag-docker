"""The daily spending cap for the hosted answer model (#1110).

With DAILY_SPEND_CAP_USD above 0, every call to the Anthropic API
(services/anthropic_client.py) is checked against today's (UTC) total before it
is sent, and its cost is added once it is answered, from the usage the API
returns and the operator's prices per million tokens
(ANTHROPIC_INPUT_USD_PER_MTOK, ANTHROPIC_OUTPUT_USD_PER_MTOK). At the cap, no
call is sent until midnight UTC; calls already sent still finish and are added,
so the total can pass the cap by what they cost. The first addition that
reaches the cap raises an alert (services/alerts.py), once a day.

The total is one file, `<upload_dir>/spend/spend.json`, so a restart keeps it.
A file that can't be used fails closed: no hosted call is sent until an
operator removes it. An addition that can't be saved (the file can't be read,
or the write fails) is kept in this process's memory and counted by `check()`,
so the cap still holds; the next write that succeeds saves it. With the cap at
0, nothing is read or written.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from pathlib import Path

from config import settings
from services import rate_window, settings_store

_log = logging.getLogger(__name__)

_FOLDER = "spend"
# Usage counts billed at the input price, and the one at the output price.
_INPUT_COUNTS = ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
_OUTPUT_COUNT = "output_tokens"

_lock = asyncio.Lock()
# Today's additions not yet saved, and whether their alert was raised.
_unsaved = {"day": None, "usd": 0.0, "alerted": False}


class Unusable(Exception):
    pass


def _dir() -> Path:
    return Path(settings.upload_dir) / _FOLDER


def path() -> Path:
    return _dir() / "spend.json"


def _now() -> float:
    """The cap's clock (the tests patch it)."""
    return time.time()


def seconds_to_midnight() -> int:
    """The Retry-After of a refusal: seconds to the next UTC midnight, at least 1."""
    return rate_window.seconds_to_midnight(_now())


def remove_interrupted_saves() -> None:
    settings_store.remove_interrupted_saves(_dir())


def _number(value) -> bool:
    return type(value) in (int, float) and 0 <= value < float("inf")


def _read(today: str) -> tuple[float, bool]:
    """Today's (usd, alerted): (0, False) with no file or one from an earlier
    day. Raises Unusable for a file that can't be read or isn't
    {"day", "usd", "alerted"}."""
    file = path()
    if not os.path.lexists(file):
        return 0.0, False
    try:
        with open(file, encoding="utf-8") as handle:
            saved = json.load(handle)
    except (OSError, ValueError):
        raise Unusable(str(file)) from None
    if (not isinstance(saved, dict) or set(saved) != {"day", "usd", "alerted"} or not isinstance(saved["day"], str)
            or not _number(saved["usd"]) or type(saved["alerted"]) is not bool):
        raise Unusable(str(file))
    if saved["day"] != today:
        return 0.0, False
    return float(saved["usd"]), saved["alerted"]


def _pending(today: str) -> tuple[float, bool]:
    """The unsaved (usd, alerted) of `today`; (0, False) for another day."""
    if _unsaved["day"] != today:
        return 0.0, False
    return _unsaved["usd"], _unsaved["alerted"]


def _keep(today: str, usd: float, alerted: bool) -> None:
    _unsaved.update(day=today, usd=usd, alerted=alerted)


def _write(today: str, usd: float, alerted: bool) -> None:
    _dir().mkdir(parents=True, exist_ok=True)
    settings_store.publish(path(), {"day": today, "usd": usd, "alerted": alerted})


def cost(usage) -> float | None:
    """The call's cost in USD from the API's usage, or None when it can't be read.
    A missing count is 0."""
    if usage is None:
        return None
    counts = {}
    for name in _INPUT_COUNTS + (_OUTPUT_COUNT,):
        value = getattr(usage, name, None)
        if value is None:
            value = 0
        if type(value) is not int or value < 0:
            return None
        counts[name] = value
    tokens_in = sum(counts[name] for name in _INPUT_COUNTS)
    return (tokens_in * settings.anthropic_input_usd_per_mtok
            + counts[_OUTPUT_COUNT] * settings.anthropic_output_usd_per_mtok) / 1_000_000


async def check() -> None:
    """Raise AnswerModelError("spend_cap") when today's total is at the cap, or
    the file can't be used; return when the call may be sent."""
    cap = settings.daily_spend_cap_usd
    if not cap:
        return
    from services.anthropic_client import AnswerModelError
    async with _lock:
        today = rate_window.utc_day(_now())
        try:
            usd, _ = await asyncio.to_thread(_read, today)
            usd += _pending(today)[0]
        except Unusable as exc:
            _log.error("Hosted answers refused: the spending file %s can't be read; remove it to start "
                       "today's total again", exc)
            raise AnswerModelError("spend_cap") from None
    if usd >= cap:
        raise AnswerModelError("spend_cap")


async def add(usage) -> None:
    """Add an answered call's cost to today's total. Never raises: a failure is logged."""
    cap = settings.daily_spend_cap_usd
    if not cap:
        return
    amount = cost(usage)
    if amount is None:
        _log.warning("The Anthropic API's usage of a call can't be read; its cost isn't counted")
        return
    async with _lock:
        today = rate_window.utc_day(_now())
        unsaved, unsaved_alerted = _pending(today)
        try:
            usd, alerted = await asyncio.to_thread(_read, today)
        except Unusable as exc:
            # check() refuses while the file can't be read; the amount is kept.
            _keep(today, unsaved + amount, unsaved_alerted)
            _log.error("The spending file %s can't be read; the call's cost is kept in memory. Remove it to "
                       "start today's total again", exc)
            return
        usd += unsaved + amount
        alerted = alerted or unsaved_alerted
        alert = usd >= cap and not alerted
        try:
            await asyncio.to_thread(_write, today, usd, alerted or alert)
        except OSError as exc:
            # Kept in memory, so the cap still holds (check() adds it).
            _keep(today, unsaved + amount, alerted or alert)
            _log.error("Could not write the spending file %s: %s; the call's cost is kept in memory until "
                       "a write succeeds", path(), type(exc).__name__)
        else:
            _keep(today, 0.0, False)
    if alert:
        from services import alerts
        alerts.raise_alert("spend_cap", gate="input_filter",
                           details={"spent_usd": round(usd, 2), "cap_usd": round(cap, 2)})
