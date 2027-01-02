"""Prompt-injection patterns (#1118): one built-in list for the input filter
(questions) and the ingest passage check (passages).

The list is `api/guardrails/injection_patterns.json`: `version` (an integer,
1 or more) and `patterns`, each with an `id`, a case-insensitive regular
expression and `applies` (`question`, `passage` or both). It is read when the
module is imported; a missing or invalid file raises RuntimeError, so the API
doesn't start with a broken list. No pattern nests an unbounded repetition, so
the time is linear in the text.
"""
import json
import re
from pathlib import Path

PATH = Path(__file__).resolve().parent.parent / "guardrails" / "injection_patterns.json"

APPLIES = ("question", "passage")
_ID = re.compile(r"[a-z0-9][a-z0-9_]{0,63}")


def _load(path: Path) -> tuple[int, list[tuple[str, re.Pattern, frozenset]]]:
    def bad(problem: str) -> RuntimeError:
        return RuntimeError(f"{path.name}: {problem}")

    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise bad(f"can't be read ({type(exc).__name__})") from None
    except ValueError:
        raise bad("isn't valid JSON") from None
    if not isinstance(data, dict) or set(data) != {"version", "patterns"}:
        raise bad("needs exactly the keys version and patterns")
    version = data["version"]
    if type(version) is not int or version < 1:
        raise bad("version must be an integer of 1 or more")
    items = data["patterns"]
    if not isinstance(items, list) or not items:
        raise bad("patterns must be a non-empty list")
    seen: set[str] = set()
    patterns = []
    for n, item in enumerate(items, 1):
        if not isinstance(item, dict) or set(item) != {"id", "pattern", "applies"}:
            raise bad(f"pattern {n} needs exactly the keys id, pattern and applies")
        pid, text, applies = item["id"], item["pattern"], item["applies"]
        if not isinstance(pid, str) or not _ID.fullmatch(pid):
            raise bad(f"pattern {n} has an invalid id")
        if pid in seen:
            raise bad(f"pattern id {pid} appears twice")
        seen.add(pid)
        if not isinstance(text, str) or not text:
            raise bad(f"pattern {pid} has no expression")
        try:
            compiled = re.compile(text, re.IGNORECASE)
        except re.error:
            raise bad(f"pattern {pid} isn't a valid regular expression") from None
        if (not isinstance(applies, list) or not applies
                or len(set(map(str, applies))) != len(applies)
                or any(a not in APPLIES for a in applies)):
            raise bad(f"pattern {pid}: applies must list question and/or passage, once each")
        patterns.append((pid, compiled, frozenset(applies)))
    return version, patterns


VERSION, PATTERNS = _load(PATH)


def match(text: str, applies: str) -> str | None:
    """The id of the first pattern for `applies` that `text` matches, else None."""
    for pid, compiled, where in PATTERNS:
        if applies in where and compiled.search(text):
            return pid
    return None
