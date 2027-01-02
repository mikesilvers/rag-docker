"""Anonymous questions to one collection (#1109).

`docker-compose.anonymous-qa.yml` turns the feature on (RAG_ANONYMOUS_QA). An
AI Engineer then opens one collection, that every account may use, with
`PUT /anonymous-qa/settings`; `POST /anonymous-qa/query` answers questions on
it without an account, within the limits of services/anonymous_qa.py.

The anonymous route is public: its refusals name neither the collection nor a
cause inside the server, and nothing in it records or logs the question, the
answer or the client's address.
"""
from __future__ import annotations

import asyncio
import logging

from fastapi import APIRouter, Request

from auth import access, store
from auth.middleware import same_origin
from config import settings
from models.schemas import (AnonymousAnswer, AnonymousQaSettingsRequest, AnonymousQaSettingsResponse,
                            AnonymousQuestion)
from services import anonymous_qa, audit, input_filter, metrics, rag_pipeline, retrieval_config
from services import weaviate_client as wc
from services.answer_config import InvalidAnswerSettings
from services.anthropic_client import AnswerModelError
from services.reference_source import InvalidReferenceSource
from utils import api_error, collection_check_unavailable

router = APIRouter(prefix="/anonymous-qa")
_log = logging.getLogger(__name__)


def _not_here():
    return api_error(404, "NOT_FOUND", "Anonymous questions aren't available here.")


def _busy():
    return api_error(503, "SERVICE_UNAVAILABLE", "Anonymous questions can't be answered right now.")


def _restricted_sync(name: str) -> bool:
    """Whether only some accounts may use the collection, or the copy it was made
    from (#606, #792); True when the access store can't be read."""
    try:
        restricted = store.restricted_collections()
        return any(n in restricted for n in access.scope(name))
    except Exception:                                   # noqa: BLE001
        _log.exception("Could not read the access of %r for anonymous questions", name)
        return True


def _cross_site(request: Request) -> bool:
    """A browser request sent by a page of another site (F6). A request with
    neither Origin nor Sec-Fetch-Site, from a program, isn't one."""
    if request.headers.get("origin") is not None:
        return not same_origin(request.scope)
    return request.headers.get("sec-fetch-site") not in (None, "same-origin", "none")


def _settings_body_sync() -> dict:
    try:
        saved = anonymous_qa.load_settings()
        damaged = False
    except anonymous_qa.Unusable:
        saved, damaged = None, True
    try:
        day, questions = anonymous_qa.usage_today()
        usage_ok = True
    except anonymous_qa.Unusable:
        day, questions = anonymous_qa._today(anonymous_qa._now()), 0
        usage_ok = False
    if damaged:
        state = "unavailable"
    elif saved is None:
        state = "closed"
    elif settings.rag_anonymous_qa and usage_ok and not _restricted_sync(saved["collection"]):
        state = "open"
    else:
        state = "unavailable"
    return {
        "enabled": settings.rag_anonymous_qa,
        "collection": saved["collection"] if saved else None,
        "show_sources": saved["show_sources"] if saved else False,
        "state": state,
        "limits": {
            "per_address_per_minute": settings.anonymous_qa_per_address_per_minute,
            "per_minute": settings.anonymous_qa_per_minute,
            "per_day": settings.anonymous_qa_per_day,
            "max_running": settings.anonymous_qa_max_running,
            "max_question_chars": settings.anonymous_qa_max_question_chars,
        },
        "today": {"day": day, "questions": questions},
    }


@router.get("/settings", response_model=AnonymousQaSettingsResponse)
async def get_settings():
    return await asyncio.to_thread(_settings_body_sync)


def _previous_sync() -> str | None:
    try:
        saved = anonymous_qa.load_settings()
    except anonymous_qa.Unusable:
        return None
    return saved["collection"] if saved else None


@router.put("/settings", response_model=AnonymousQaSettingsResponse)
async def put_settings(body: AnonymousQaSettingsRequest, request: Request = None):
    actor = getattr(access.principal_of(request), "username", "?")
    name = body.collection
    if name is None:
        closed = await asyncio.to_thread(anonymous_qa.close)
        audit.note(collection=closed, opened=False, show_sources=body.show_sources, previous=closed)
        _log.warning("Engineer %r closed anonymous questions (was %r)", actor, closed)
        return await asyncio.to_thread(_settings_body_sync)
    audit.note(collection=name)
    if not settings.rag_anonymous_qa:
        return api_error(409, "ANONYMOUS_QA_OFF", "Anonymous questions are off on this instance. "
                         "Start the stack with docker-compose.anonymous-qa.yml first.")
    if not body.confirm_public:
        return api_error(400, "CONFIRMATION_REQUIRED",
                         f"Anyone who can reach this instance will be able to ask questions of '{name}' "
                         "without signing in. Send confirm_public: true to open it.")
    if len(access.chain(name)) > 1:
        return api_error(409, "COLLECTION_NOT_OPENABLE",
                         f"'{name}' is a staging or recovery copy and can't be opened to anonymous questions.")
    try:
        exists = await wc.collection_exists(name)
    except Exception:                                   # noqa: BLE001
        _log.exception("Could not check whether %r exists to open it to anonymous questions", name)
        return collection_check_unavailable(name, "Nothing was changed")
    if not exists:
        return api_error(404, "COLLECTION_NOT_FOUND", f"Collection '{name}' not found.")
    state = await asyncio.to_thread(store.collection_access, name)
    if state.restricted:
        return api_error(409, "COLLECTION_RESTRICTED",
                         f"Only some accounts may use '{name}'. Open its access to everyone first, "
                         "or pick another collection.")
    previous = await asyncio.to_thread(_previous_sync)
    await asyncio.to_thread(anonymous_qa.save_settings, name, body.show_sources)
    audit.note(opened=True, show_sources=body.show_sources, previous=previous)
    _log.warning("Engineer %r opened collection %r to anonymous questions (replacing %r)", actor, name, previous)
    return await asyncio.to_thread(_settings_body_sync)


def _unavailable(collection: str, exc: rag_pipeline.ServiceUnavailable) -> None:
    """Log a dependency failure as routers/query.py does, without the question."""
    if exc.embedder is None:
        _log.exception("Anonymous question on %r failed: %s did not answer", collection, exc.service)
    else:
        _log.exception("Anonymous question on %r failed: %s (or %s, embedding the question for it) "
                       "did not answer", collection, exc.service, exc.embedder)


@router.post("/query", response_model=AnonymousAnswer)
async def ask(body: AnonymousQuestion, request: Request):
    if not settings.rag_anonymous_qa:
        return _not_here()
    try:
        saved = await asyncio.to_thread(anonymous_qa.load_settings)
    except anonymous_qa.Unusable:
        return _not_here()
    if saved is None:
        return _not_here()
    if _cross_site(request):
        return api_error(403, "CROSS_ORIGIN_REFUSED", "This request came from another site and was refused.")
    name, show_sources = saved["collection"], saved["show_sources"]
    if await asyncio.to_thread(_restricted_sync, name):
        return _not_here()
    question = body.question.strip()
    if not question:
        return api_error(422, "QUESTION_EMPTY", "The question is empty.")
    limit = settings.anonymous_qa_max_question_chars
    if len(question) > limit:
        return api_error(422, "QUESTION_TOO_LONG", f"The question is longer than {limit} characters.",
                         detail={"max_chars": limit})
    # The proxy sets X-Real-IP to the client's address; X-Forwarded-For is never read.
    address = request.headers.get("x-real-ip") or (request.client.host if request.client else None) or "unknown"
    try:
        refusal = await anonymous_qa.limiter.admit(address)
    except anonymous_qa.Unusable as exc:
        _log.error("Anonymous questions refused: the usage file %s can't be read or written; "
                   "remove it to start today's count again", exc)
        return _busy()
    if refusal is not None:
        response = api_error(429, refusal.code, refusal.message)
        response.headers["Retry-After"] = str(refusal.retry_after)
        return response

    try:
        # The input filter (#1110), after the limiter, so a question it refuses
        # is counted and no event is written past the limits; its events keep
        # only the gate, decision, reason and collection.
        cleaned = input_filter.clean(question)
        if cleaned.refused:
            input_filter.block(cleaned.refused, anonymous=True, collection=name)
            return input_filter.refusal_response(cleaned.refused)
        input_filter.events(cleaned, anonymous=True, collection=name)
        question = cleaned.text.strip()
        if not question:
            input_filter.block("empty", anonymous=True, collection=name)
            return api_error(422, "QUESTION_EMPTY", "The question is empty.")
        try:
            exists = await wc.collection_exists(name)
        except Exception:                               # noqa: BLE001
            _log.exception("Could not check whether %r, open to anonymous questions, exists", name)
            return _not_here()
        if not exists:
            _log.warning("Collection %r is open to anonymous questions but doesn't exist", name)
            return _not_here()
        config, _ = await asyncio.to_thread(retrieval_config.resolve, name)
        try:
            result = await rag_pipeline.run_query(
                question=question,
                collection=name,
                retrieval_mode=config["retrieval_mode"],
                top_k=config["top_k"],
                alpha=config["alpha"],
                include_citations=show_sources,
                response_format="end_user",
            )
        except rag_pipeline.ServiceUnavailable as exc:
            _unavailable(name, exc)
            return _busy()
        except (AnswerModelError, InvalidAnswerSettings, InvalidReferenceSource) as exc:
            # Each is logged where it happened, without the question.
            if isinstance(exc, AnswerModelError) and exc.reason == "spend_cap":
                input_filter.block("spend_cap", anonymous=True, collection=name)
            return _busy()
        # The question gate's refusal (#1113), never part of the answer.
        blocked = result.pop(rag_pipeline.QUESTION_GATE, None)
        if blocked is not None:
            audit.guardrail("question_gate", "block", blocked, anonymous=True, collection=name)
        # The retrieval gate's decisions (#1111), never part of the answer.
        gate = result.pop(rag_pipeline.GATE_EVENTS, ())
        for decision, reason in gate:
            audit.guardrail("retrieval_gate", decision, reason, anonymous=True, collection=name)
        refused = blocked is not None or any(decision == "block" for decision, _ in gate)
        # A reply without a model call has no latency to count (#1107), a
        # refusal by the retrieval gate included (#1111).
        if not refused and result["answer"] != result.get("reference_text"):
            await metrics.record(
                collection=name,
                retrieval_mode=config["retrieval_mode"],
                retrieval_ms=result["retrieval_latency_ms"],
                llm_ms=result["llm_latency_ms"],
                chunks_retrieved=result["chunks_retrieved"],
            )
        return AnonymousAnswer(answer=result["answer"], reference_text=result.get("reference_text"),
                               citations=result["citations"] if show_sources else None)
    finally:
        await anonymous_qa.limiter.release()
