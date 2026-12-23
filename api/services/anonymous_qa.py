"""Anonymous questions to one collection (#1109): the saved setting, the daily
count and the limits.

The setting is one file, `<upload_dir>/anonymous_qa/settings.json`, naming the
one collection that may be asked without signing in and whether its sources are
shown. An AI Engineer writes it (routers/anonymous_qa.py); deleting or
restricting the collection removes it (`forget`). A file that can't be used
means nothing is open. No export, import, rebuild or recovery copies the folder.

The limits: questions admitted from one client address and from all addresses
in any 60 seconds, and anonymous questions being answered at once, are held in
this process's memory (the API runs one uvicorn process). The questions
admitted per UTC day are counted on disk, in `usage.json`, before any model is
asked, so a restart doesn't reset them; a usage file that can't be used refuses
every anonymous question until an operator removes it.

Nothing here takes or records a question, an answer or a client address: an
address is held only in memory, with the times of its questions in the last 60
seconds, and dropped once it has none.
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from config import settings
from services import settings_store
from services.collection_writes import canonical
from services.folder_sync import sync_folder as _sync_folder  # shared helper (#488)

log = logging.getLogger(__name__)

_FOLDER = "anonymous_qa"
WINDOW = 60.0                      # seconds, for the per-address and per-minute limits
RUNNING_RETRY = 5                  # Retry-After when too many are being answered

# The (modification time, size) of the last unusable settings file logged, so
# a damaged file is logged once until it changes, not at every request.
_logged_damage: tuple | None = None


class Unusable(Exception):
    """The settings or usage file can't be read or doesn't hold what it should."""


def _dir() -> Path:
    return Path(settings.upload_dir) / _FOLDER


def settings_path() -> Path:
    return _dir() / "settings.json"


def usage_path() -> Path:
    return _dir() / "usage.json"


def _now() -> float:
    """The one clock: the limits' windows and the UTC day (the tests patch it)."""
    return time.time()


def _today(now: float) -> str:
    return datetime.fromtimestamp(now, timezone.utc).strftime("%Y-%m-%d")


def _seconds_to_midnight(now: float) -> int:
    moment = datetime.fromtimestamp(now, timezone.utc)
    midnight = (moment + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return max(1, math.ceil((midnight - moment).total_seconds()))


# ── The setting ──────────────────────────────────────────────────────────────

def _damaged(path: Path) -> Unusable:
    global _logged_damage
    try:
        stat = path.stat()
        key = (stat.st_mtime_ns, stat.st_size)
    except OSError:
        key = None
    if key is None or key != _logged_damage:
        _logged_damage = key
        log.warning("anonymous Q&A settings can't be used; nothing is open (%s)", path)
    return Unusable(str(path))


def load_settings() -> dict | None:
    """The saved setting, `{"collection", "show_sources"}`; None when there is none.
    Raises Unusable for a file that can't be read or isn't exactly that."""
    path = settings_path()
    if not os.path.lexists(path):
        return None
    try:
        with open(path, encoding="utf-8") as file:
            saved = json.load(file)
    except (OSError, ValueError):
        raise _damaged(path) from None
    if (not isinstance(saved, dict) or set(saved) != {"collection", "show_sources"}
            or not isinstance(saved["collection"], str) or not saved["collection"]
            or not isinstance(saved["show_sources"], bool)):
        raise _damaged(path)
    return saved


def save_settings(collection: str, show_sources: bool) -> None:
    _dir().mkdir(parents=True, exist_ok=True)
    settings_store.publish(settings_path(), {"collection": collection, "show_sources": show_sources})


def _remove() -> None:
    path = settings_path()
    path.unlink(missing_ok=True)
    try:
        _sync_folder(path.parent)
    except OSError:
        log.warning("Could not flush the removal of the anonymous Q&A settings", exc_info=True)


def close() -> str | None:
    """Remove the setting, usable or not. Returns the collection it named, if it
    could be read. An error removing it is raised."""
    try:
        saved = load_settings()
    except Unusable:
        saved = None
    if os.path.lexists(settings_path()):
        _remove()
    return saved["collection"] if saved else None


def forget(collection: str) -> bool:
    """Remove the setting when it names `collection` (deleted or restricted).
    True when it did. An error removing it is raised; the callers log it."""
    try:
        saved = load_settings()
    except Unusable:
        return False
    if saved is None or saved["collection"] != canonical(collection):
        return False
    _remove()
    return True


def remove_interrupted_saves() -> None:
    settings_store.remove_interrupted_saves(_dir())


# ── The daily count ──────────────────────────────────────────────────────────

def read_usage(today: str) -> int:
    """Questions admitted today (UTC): 0 with no file or one from an earlier day.
    Raises Unusable for a file that can't be read or isn't {"day", "questions"}."""
    path = usage_path()
    if not os.path.lexists(path):
        return 0
    try:
        with open(path, encoding="utf-8") as file:
            usage = json.load(file)
    except (OSError, ValueError):
        raise Unusable(str(path)) from None
    if (not isinstance(usage, dict) or set(usage) != {"day", "questions"} or not isinstance(usage["day"], str)
            or type(usage["questions"]) is not int or usage["questions"] < 0):
        raise Unusable(str(path))
    return usage["questions"] if usage["day"] == today else 0


def usage_today() -> tuple[str, int]:
    """Today's (UTC) day and count, for the settings route. Raises Unusable."""
    today = _today(_now())
    return today, read_usage(today)


def _write_usage(today: str, questions: int) -> None:
    try:
        _dir().mkdir(parents=True, exist_ok=True)
        settings_store.publish(usage_path(), {"day": today, "questions": questions})
    except OSError:
        raise Unusable(str(usage_path())) from None


# ── The limits ───────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class Refusal:
    code: str
    message: str
    retry_after: int


def _retry(oldest: float, now: float) -> int:
    return max(1, math.ceil(oldest + WINDOW - now))


class Limiter:
    """The in-memory limits and the daily count, decided under one lock so two
    questions can't both take the last place."""

    def __init__(self):
        self._lock = asyncio.Lock()
        self.per_address: dict[str, deque] = {}
        self.window: deque = deque()
        self.running = 0

    def _prune(self, now: float) -> None:
        since = now - WINDOW
        while self.window and self.window[0] <= since:
            self.window.popleft()
        for address in list(self.per_address):
            times = self.per_address[address]
            while times and times[0] <= since:
                times.popleft()
            if not times:
                del self.per_address[address]

    async def admit(self, address: str) -> Refusal | None:
        """None when the question is admitted: it is counted, today's count is
        on disk and a running place is taken (give it back with `release`).
        Otherwise the refusal, and nothing is counted. Raises Unusable when the
        usage file can't be read or written."""
        async with self._lock:
            now = _now()
            today = _today(now)
            self._prune(now)
            mine = self.per_address.get(address, ())
            if len(mine) >= settings.anonymous_qa_per_address_per_minute:
                return Refusal("ADDRESS_RATE_LIMITED", "Too many questions from your address. "
                               "Wait a minute and try again.", _retry(mine[0], now))
            if len(self.window) >= settings.anonymous_qa_per_minute:
                return Refusal("RATE_LIMITED", "Too many questions are being asked right now. "
                               "Wait a minute and try again.", _retry(self.window[0], now))
            count = await asyncio.to_thread(read_usage, today)
            if settings.anonymous_qa_per_day and count >= settings.anonymous_qa_per_day:
                return Refusal("DAILY_LIMIT_REACHED", "Today's limit of anonymous questions has been reached. "
                               "Try again tomorrow.", _seconds_to_midnight(now))
            if self.running >= settings.anonymous_qa_max_running:
                return Refusal("TOO_MANY_RUNNING", "Too many questions are being answered right now. "
                               "Try again in a few seconds.", RUNNING_RETRY)
            await asyncio.to_thread(_write_usage, today, count + 1)
            self.per_address.setdefault(address, deque()).append(now)
            self.window.append(now)
            self.running += 1
            return None

    async def release(self) -> None:
        async with self._lock:
            self.running = max(0, self.running - 1)


limiter = Limiter()
