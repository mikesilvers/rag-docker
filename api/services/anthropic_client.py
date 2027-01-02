"""The optional hosted answer model (#1105): Claude through the Anthropic API.

Used only with ANSWER_LLM_PROVIDER=anthropic, for the two calls of a question
(its rewrite and its answer), or three with the collection's question gate
(#1113), whose check call comes first. Each question, the passages retrieved
for it (with their source file names in the engineer format), the collection's
answer instructions (#1106) and the names of the references shown (#1107,
never their text) leave this host, and for the check call the question with
the collection's scope and handoff topics; embeddings and every other model
call stay with Ollama.

Nothing here may log, or pass on, the API key, a request's text or Anthropic's
response body: an exception from the SDK holds the body, so none leaves here.
"""
from __future__ import annotations

import asyncio
import logging
import re

from config import settings
from services import spend, telemetry

_log = logging.getLogger(__name__)

# Fixed, so no ANTHROPIC_BASE_URL in the environment can send the key and the
# passages elsewhere.
BASE_URL = "https://api.anthropic.com"
# The model's thinking counts towards it, so it is far above an answer's length.
MAX_TOKENS = 16000
# A retry after an attempt that timed out has under 20 s of CALL_SECONDS left, and
# sends the passages again. The attempt limit stays, as a shorter one would cut
# long answers.
ATTEMPT_SECONDS = 120.0
CONNECT_SECONDS = 5.0
MAX_RETRIES = 2
# One call, its retries and waits included: a question makes two, three with
# the question gate (#1113), and the proxy gives it 300 s.
CALL_SECONDS = 140.0
# The question gate's check call (#1113): short, so a gated question's three
# calls (140 + 140 + 15 s) still fit in the proxy's 300 s.
CHECK_CALL_SECONDS = 15.0

# AnswerModelError.reason by HTTP status. 408, 409 and 5xx are `unavailable`,
# and any other status is `request_refused`.
_REASONS = {401: "key_refused", 403: "key_refused", 402: "billing", 404: "model_not_found",
            429: "rate_limited", 408: "unavailable", 409: "unavailable"}

# The stop reasons a log line may name; anything else is logged without its text.
_STOPS = {"end_turn", "max_tokens", "stop_sequence", "tool_use", "pause_turn",
          "model_context_window_exceeded"}


class AnswerModelError(Exception):
    """The hosted model gave no usable answer. `reason` is one of `unavailable`,
    `rate_limited`, `key_refused`, `billing`, `model_not_found`,
    `request_refused`, `declined`, `incomplete` and `spend_cap` (today's
    DAILY_SPEND_CAP_USD is reached, or its file can't be used: services/spend.py)."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def _sdk():
    """The SDK, imported on first use so that an instance answering with Ollama never loads it."""
    import anthropic
    # At DEBUG these log whole requests, and ANTHROPIC_LOG or a root logger set
    # to DEBUG would turn that on.
    for name in ("anthropic", "httpx2", "httpcore2"):
        logging.getLogger(name).setLevel(logging.WARNING)
    return anthropic


def _http_client(sdk):
    # The SDK's own client follows redirects, which could carry the key to another host.
    # The proxy variables of the api container's environment (HTTPS_PROXY, ALL_PROXY,
    # NO_PROXY) apply, on purpose, for sites that reach the internet only through a
    # proxy; through one, the TLS connection still ends at api.anthropic.com.
    return sdk.DefaultAsyncHttpxClient(follow_redirects=False)


async def _send(sdk, system: str, user: str):
    async with sdk.AsyncAnthropic(
        api_key=settings.anthropic_api_key.get_secret_value(),
        base_url=BASE_URL,
        timeout=sdk.Timeout(ATTEMPT_SECONDS, connect=CONNECT_SECONDS),
        max_retries=MAX_RETRIES,
        http_client=_http_client(sdk),
        # Its own spans, and this stack's trace IDs sent to Anthropic, stay off.
        open_telemetry={"traces": False, "propagation": False},
    ) as client:
        # The SDK adds ANTHROPIC_CUSTOM_HEADERS from the environment after its own headers, so it could
        # replace the key's header or add one of its own: none is sent.
        client._custom_headers = {}
        return await client.messages.create(
            model=settings.anthropic_model,
            # ANSWER_MAX_TOKENS above 0 caps the answer (#1110); a cut one is `incomplete`.
            max_tokens=settings.answer_max_tokens or MAX_TOKENS,
            system=system,
            messages=[{"role": "user", "content": user}],
        )


def _failure(reason: str, kind: str, status=None, request_id=None,
             cause: Exception | None = None) -> AnswerModelError:
    """The error to raise, after its one log line. `cause` is a blank exception
    that only tells telemetry a timeout from a connection failure."""
    if not (isinstance(request_id, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,100}", request_id)):
        request_id = None
    _log.warning("The Anthropic API gave no answer: %s (%s, HTTP status %s, request ID %s)",
                 reason, kind, status or "none", request_id or "none")
    error = AnswerModelError(reason)
    error.__cause__ = cause
    return error


def _failed_call(sdk, exc: Exception) -> AnswerModelError:
    kind = type(exc).__name__
    if isinstance(exc, (TimeoutError, sdk.APITimeoutError)):
        return _failure("unavailable", kind, cause=TimeoutError())
    if isinstance(exc, sdk.APIConnectionError):
        return _failure("unavailable", kind, cause=ConnectionError())
    if isinstance(exc, sdk.APIStatusError):
        status = exc.status_code
        reason = "unavailable" if status >= 500 else _REASONS.get(status, "request_refused")
        return _failure(reason, kind, status, exc.request_id)
    return _failure("unavailable", kind)      # a reply that can't be read


@telemetry.traced("anthropic.chat")
async def chat(system: str, user: str, seconds: float | None = None) -> str:
    """The hosted model's reply to one system and one user text, or AnswerModelError.
    `seconds` limits the whole call, its retries included: CALL_SECONDS when None."""
    await spend.check()         # raises AnswerModelError("spend_cap"), already logged (#1110)
    sdk = await asyncio.to_thread(_sdk)
    failure = None
    try:
        message = await asyncio.wait_for(_send(sdk, system, user), CALL_SECONDS if seconds is None else seconds)
        if not isinstance(message, sdk.types.Message) or getattr(message, "type", None) != "message":
            raise TypeError("not a message")
        stop, request_id = message.stop_reason, message._request_id
        # Only text: a thinking block is never returned, logged or stored.
        text = "".join(block.text for block in message.content if block.type == "text")
    except Exception as exc:                          # noqa: BLE001
        failure = _failed_call(sdk, exc)
    if failure is not None:
        raise failure           # outside the handler, so it doesn't carry the SDK's exception
    # Every answered call is counted, whatever its stop reason (#1110).
    await spend.add(getattr(message, "usage", None))
    if stop == "refusal":
        raise _failure("declined", "refusal", 200, request_id)
    if stop != "end_turn" or not text.strip():
        raise _failure("incomplete", f"stop reason {stop if stop in _STOPS else 'unknown'}", 200, request_id)
    return text
