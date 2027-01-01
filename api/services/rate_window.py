"""Sliding 60-second windows for the question limits (#1109, #1110).

The anonymous route's per-address limit (services/anonymous_qa.py) and the
signed-in `/query` limits per user and per address (services/input_filter.py)
count questions the same way: the times of the questions admitted for a key in
the last 60 seconds, held in this process's memory (the API runs one uvicorn
process), and a key dropped once it has none. A restart resets them.
"""
from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

WINDOW = 60.0                      # seconds


@dataclass(frozen=True)
class Refusal:
    code: str
    message: str
    retry_after: int


def retry_after(oldest: float, now: float) -> int:
    """Seconds until the oldest time leaves the window, at least 1."""
    return max(1, math.ceil(oldest + WINDOW - now))


def utc_day(now: float) -> str:
    return datetime.fromtimestamp(now, timezone.utc).strftime("%Y-%m-%d")


def seconds_to_midnight(now: float) -> int:
    """Seconds until the next UTC midnight, at least 1."""
    moment = datetime.fromtimestamp(now, timezone.utc)
    midnight = (moment + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return max(1, math.ceil((midnight - moment).total_seconds()))


class Windows(dict):
    """Key -> the times (a deque, oldest first) admitted in the last WINDOW
    seconds. The caller holds its own lock around prune, count and add."""

    def prune(self, now: float) -> None:
        since = now - WINDOW
        for key in list(self):
            times = self[key]
            while times and times[0] <= since:
                times.popleft()
            if not times:
                del self[key]

    def count(self, key) -> int:
        return len(self.get(key, ()))

    def oldest(self, key) -> float:
        return self[key][0]

    def add(self, key, now: float) -> None:
        self.setdefault(key, deque()).append(now)
