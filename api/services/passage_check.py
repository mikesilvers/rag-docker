"""The model half of the ingest passage check (#1118).

check() asks the local Ollama answer model (ANSWER_MODEL, whatever
ANSWER_LLM_PROVIDER says, so no document text leaves the host) whether a
passage holds instructions aimed at an AI assistant. The patterns
(services/injection_patterns.py) run first, in the ingest scan; this is the
call for a passage they didn't match.

The prompt is `api/prompts/passage_check.md`: `version: <n>`, a blank line, the
system text. It is read at import, and a missing or bad file raises
RuntimeError, so the API doesn't start. The passage goes in the user message
between tags with a new random 16-hex tag per call.

A reply is readable only as one JSON object with exactly `label`
(`instructions` or `clean`) and `reason` (a string of at most 200
characters); anything else, or a reply the token limit cut off, is
`check_failed`, which holds the passage. When Ollama can't be reached, answers
an error status or times out, CheckUnavailable is raised and the file (or the
re-chunk) fails. No passage text, and no model reason, is logged.
"""
from __future__ import annotations

import json
import re
import secrets
from pathlib import Path

import httpx

from config import settings
from services import ollama_client

PROMPT_PATH = Path(__file__).resolve().parent.parent / "prompts" / "passage_check.md"

CLEAN = "clean"
INSTRUCTIONS = "instructions"
CHECK_FAILED = "check_failed"
LABELS = (INSTRUCTIONS, CLEAN)
REASON_MAX = 200
NUM_PREDICT = 256
TIMEOUT_SECONDS = 300.0


class CheckUnavailable(RuntimeError):
    """The model couldn't be asked: the file, or the re-chunk, fails."""

    def __init__(self, cause: BaseException | str):
        kind = cause if isinstance(cause, str) else type(cause).__name__
        super().__init__(f"the passage check (injection_check) can't run: {kind}")


def _load_prompt(path: Path) -> tuple[int, str]:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise RuntimeError(f"{path.name}: can't be read ({type(exc).__name__})") from None
    lines = text.split("\n")
    m = re.fullmatch(r"version: ([1-9][0-9]*)", lines[0])
    if m is None:
        raise RuntimeError(f"{path.name}: the first line must be 'version: <n>'")
    if len(lines) < 3 or lines[1] != "" or not "\n".join(lines[2:]).strip():
        raise RuntimeError(f"{path.name}: a blank line and the prompt text must follow the version")
    return int(m.group(1)), "\n".join(lines[2:]).strip()


PROMPT_VERSION, PROMPT = _load_prompt(PROMPT_PATH)


def parse(reply: object) -> tuple[str, str | None]:
    """(label, reason) from the model's reply: `check_failed` and None for
    anything but the one readable shape."""
    if not isinstance(reply, str):
        return CHECK_FAILED, None
    try:
        data = json.loads(reply.strip())
    except ValueError:
        return CHECK_FAILED, None
    if not isinstance(data, dict) or set(data) != {"label", "reason"}:
        return CHECK_FAILED, None
    label, reason = data["label"], data["reason"]
    if label not in LABELS or not isinstance(reason, str) or len(reason) > REASON_MAX:
        return CHECK_FAILED, None
    return label, reason


def _body(text: str) -> dict:
    tag = secrets.token_hex(8)
    body = {
        "model": settings.answer_model,
        "messages": [
            {"role": "system", "content": PROMPT},
            {"role": "user", "content": f"Passage:\n<passage-{tag}>\n{text}\n</passage-{tag}>"},
        ],
        "stream": False,
        "format": "json",
        "options": {"num_ctx": settings.ollama_num_ctx, "temperature": 0,
                    "num_predict": NUM_PREDICT},
        "keep_alive": ollama_client.keep_alive(),
    }
    if settings.ollama_think:            # as ollama_client._chat (#1214)
        body["think"] = settings.ollama_think == "true"
    return body


def _ask(text: str) -> object:
    """The model's reply text, or None for a 2xx answer with no readable
    message. Raises CheckUnavailable when the model can't be asked."""
    try:
        with httpx.Client(timeout=TIMEOUT_SECONDS) as client:
            resp = client.post(f"{ollama_client._BASE}/api/chat", json=_body(text))
    except httpx.HTTPError as exc:
        raise CheckUnavailable(exc) from None
    if not resp.is_success:
        raise CheckUnavailable(f"HTTP {resp.status_code}")
    try:
        data = resp.json()
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    if data.get("done_reason") == "length":          # cut off by num_predict
        return None
    message = data.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    return content if isinstance(content, str) else None


def check(text: str) -> tuple[str, str | None]:
    """(label, reason) for one passage: `clean`, `instructions` or `check_failed`."""
    return parse(_ask(text))
