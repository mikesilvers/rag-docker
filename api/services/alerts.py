"""Operator alerts (#1110): one ERROR log line, a guardrail block event, and,
when ALERT_WEBHOOK_URL is set, a JSON POST to it.

An alert carries a short kind and a few numbers or short strings the caller
gives, never a question, a passage or an answer. The webhook is sent in the
background: 5 s, no redirects followed, no retry. Its URL is a secret: it is
never logged or put in an error. RD-363 raises alerts for block spikes.
"""
from __future__ import annotations

import asyncio
import contextvars
import logging
import time
from datetime import datetime, timezone

from config import settings
from services import audit

_log = logging.getLogger(__name__)

WEBHOOK_SECONDS = 5.0
# Webhook tasks in flight, kept referenced until they end.
_tasks: set = set()
# True inside a webhook POST: httpx logs each request's URL at INFO, and
# httpcore its host at DEBUG, so their lines from the POST are dropped.
_sending = contextvars.ContextVar("alert_webhook_sending", default=False)


class _HideWebhook(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        return not _sending.get()


for _name in ("httpx", "httpcore.connection", "httpcore.http11", "httpcore.http2", "httpcore.proxy",
              "httpcore.socks"):
    logging.getLogger(_name).addFilter(_HideWebhook())


def _body(kind: str, details: dict) -> dict:
    moment = datetime.fromtimestamp(time.time(), timezone.utc)
    return {"kind": kind, "day": moment.strftime("%Y-%m-%d"), "details": details,
            "at": moment.isoformat(timespec="seconds").replace("+00:00", "Z")}


async def _post(body: dict) -> None:
    import httpx
    _sending.set(True)                                # this task's context only
    try:
        async with httpx.AsyncClient(timeout=WEBHOOK_SECONDS, follow_redirects=False) as client:
            response = await client.post(settings.alert_webhook_url.get_secret_value(), json=body)
    except Exception as exc:                          # noqa: BLE001 - logged, never raised
        _log.warning("The alert webhook failed: %s (no response)", type(exc).__name__)
        return
    if not 200 <= response.status_code < 300:
        _log.warning("The alert webhook failed: HTTP status %s", response.status_code)


def raise_alert(kind: str, *, gate: str, details: dict) -> None:
    """Log the alert, write its guardrail event and start its webhook. Never raises."""
    _log.error("Alert %s: %s", kind, " ".join(f"{key}={value}" for key, value in details.items()))
    audit.guardrail(gate, "block", "alert." + kind)
    if not settings.alert_webhook_url.get_secret_value():
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        _log.warning("The alert webhook wasn't sent: no event loop is running")
        return
    task = loop.create_task(_post(_body(kind, details)))
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)
