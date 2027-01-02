from __future__ import annotations

import logging

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from auth import access

from models.schemas import QueryRequest, QueryResponse
from config import settings
from services import audit, input_filter, metrics, pii_patterns, spend
from services.answer_config import InvalidAnswerSettings
from services.reference_source import InvalidReferenceSource
from services import rag_pipeline
from services import weaviate_client as wc
from services.anthropic_client import AnswerModelError
from utils import answer_settings_invalid, api_error, collection_check_unavailable, reference_source_invalid

router = APIRouter(prefix="/query")
_log = logging.getLogger(__name__)


def _unavailable(collection: str, exc: rag_pipeline.ServiceUnavailable) -> JSONResponse:
    """The 503 for a dependency failure, naming the embedder too when there is one (#411)."""
    service, embedder = exc.service, exc.embedder
    if embedder is None:
        _log.exception("Query on %r failed: %s did not answer", collection, service)
        message = (f"The question was not answered: {service} could not be reached, "
                   f"timed out or returned an error. Try again when {service} is available.")
    else:
        _log.exception("Query on %r failed: %s (or %s, embedding the question for it) "
                       "did not answer", collection, service, embedder)
        message = (f"The question was not answered: {service} could not be reached, "
                   f"timed out or returned an error, or {embedder} could not embed the "
                   f"question for it. Try again when {service} and {embedder} are available.")
    return api_error(503, "SERVICE_UNAVAILABLE", message, detail={"collection": collection})


# A failure of the hosted answer model (#1105): status, code and what went wrong,
# by AnswerModelError.reason. Never 401 or 403, which mean the caller's own login.
_HOSTED_FAILURES = {
    "unavailable": (503, "SERVICE_UNAVAILABLE",
                    "the Anthropic API could not be reached, timed out or returned an error. "
                    "Try again when the Anthropic API is available."),
    "rate_limited": (503, "ANSWER_MODEL_ERROR",
                     "the Anthropic API's rate limit for this instance's key is reached. Try again later."),
    "key_refused": (502, "ANSWER_MODEL_ERROR",
                    "the Anthropic API refused this instance's API key. Its operator has to check the key."),
    "billing": (502, "ANSWER_MODEL_ERROR",
                "the Anthropic API reported a billing problem. This instance's operator has to check "
                "its Anthropic account."),
    "model_not_found": (502, "ANSWER_MODEL_ERROR",
                        "the Anthropic API doesn't offer the configured model to this instance's key. "
                        "Its operator has to check ANTHROPIC_MODEL."),
    "request_refused": (502, "ANSWER_MODEL_ERROR",
                        "the Anthropic API refused the request. The API log has its status and request ID."),
    "declined": (502, "ANSWER_MODEL_ERROR", "the hosted model declined to answer it."),
    "incomplete": (502, "ANSWER_MODEL_ERROR", "the hosted model's answer was cut off or empty. Try again."),
}


def _spend_cap(collection: str) -> JSONResponse:
    """Today's hosted spending cap is reached (#1110); services/spend.py logged a damaged file."""
    response = api_error(503, "SPEND_CAP_REACHED", "The question was not answered: today's spending limit "
                         "for the hosted answer model is reached. Try again after midnight UTC.",
                         detail={"collection": collection})
    response.headers["Retry-After"] = str(spend.seconds_to_midnight())
    return response


def _hosted_failure(collection: str, exc: AnswerModelError) -> JSONResponse:
    """The error for a failed hosted call; services/anthropic_client.py logged its cause."""
    status, code, message = _HOSTED_FAILURES[exc.reason]
    detail = {"collection": collection}
    if exc.reason != "unavailable":
        detail["reason"] = exc.reason
    return api_error(status, code, f"The question was not answered: {message}", detail=detail)


# Unset, not null: a citation leaves out what isn't known of its origin (#1108).
@router.post("", response_model=QueryResponse, response_model_exclude_unset=True)
async def run_query(body: QueryRequest, request: Request = None):
    # How often the caller asks comes first, so every question it sends,
    # refused or not, counts and no guardrail event is written past its limit
    # (#1110). A call without a request, from code, isn't limited.
    sent = body.question
    where = {"request": request, "question": sent, "collection": body.collection}
    if request is not None:
        refusal = await input_filter.limiter.admit(input_filter.principal_key(request),
                                                   input_filter.address_of(request))
        if refusal is not None:
            # A question over the length limit isn't scrubbed or stored, as for too_long.
            limit = settings.query_max_question_chars
            input_filter.block(refusal.code.lower(),
                               **(where if not limit or len(sent) <= limit else {**where, "question": None}))
            return input_filter.limited_response(refusal)
    # The input filter (#1110): the length, on the question as sent.
    limit = settings.query_max_question_chars
    if limit and len(body.question) > limit:
        input_filter.block("too_long", request=request, collection=body.collection)
        return input_filter.too_long_response(limit)
    # The audit record's parameters (#29); the question only when the operator
    # turned AUDIT_LOG_QUESTIONS on, PII-scrubbed (#1115), and never the answer.
    audit.note(collection=body.collection, retrieval_mode=body.retrieval_mode, top_k=body.top_k,
               alpha=body.alpha, response_format=body.response_format, include_citations=body.include_citations,
               **({"question": pii_patterns.scrub(body.question)} if settings.audit_log_questions else {}))
    # Its characters and words; the cleaned text is what is answered. The
    # events hold the question as sent, scrubbed by audit.
    cleaned = input_filter.clean(sent)
    if cleaned.refused:
        input_filter.block(cleaned.refused, **where)
        return input_filter.refusal_response(cleaned.refused)
    input_filter.events(cleaned, **where)
    body = body.model_copy(update={"question": cleaned.text})
    # A collection the caller may not use answers as one that doesn't exist (#606).
    if not await access.check(request, body.collection):
        return api_error(404, "COLLECTION_NOT_FOUND", f"Collection '{body.collection}' not found.")
    try:
        exists = await wc.collection_exists(body.collection)
    except Exception:                                 # noqa: BLE001
        # Weaviate couldn't be asked; the cause is logged, not sent (#366).
        _log.exception("Could not check whether %r exists for a query", body.collection)
        return collection_check_unavailable(body.collection, "No query was run")
    if not exists:
        return api_error(404, "COLLECTION_NOT_FOUND", f"Collection '{body.collection}' not found.")

    try:
        result = await rag_pipeline.run_query(
            question=body.question,
            collection=body.collection,
            retrieval_mode=body.retrieval_mode,
            top_k=body.top_k,
            alpha=body.alpha,
            include_citations=body.include_citations,
            response_format=body.response_format,
        )
    except rag_pipeline.ServiceUnavailable as exc:
        # The cause is logged, not sent (#373).
        return _unavailable(body.collection, exc)
    except AnswerModelError as exc:
        if exc.reason == "spend_cap":
            input_filter.block("spend_cap", **where)
            return _spend_cap(body.collection)
        return _hosted_failure(body.collection, exc)
    except InvalidAnswerSettings:
        # Logged where it was read; an answer without the rules would be wrong (#1106).
        return answer_settings_invalid(body.collection, "The question was not answered")
    except InvalidReferenceSource:
        # Also logged where it was read. Without the source a model would write
        # the text of a reference itself (#1107).
        return reference_source_invalid(
            body.collection, f"The reference source of '{body.collection}' can't be used. The question was not "
                             "answered. The API's log says what is wrong with it.")

    # The question gate's refusal (#1113), never part of the response.
    blocked = result.pop(rag_pipeline.QUESTION_GATE, None)
    if blocked is not None:
        audit.guardrail("question_gate", "block", blocked, **where)
    # The retrieval gate's decisions (#1111), never part of the response.
    gate = result.pop(rag_pipeline.GATE_EVENTS, ())
    for decision, reason in gate:
        audit.guardrail("retrieval_gate", decision, reason, **where)
    refused = blocked is not None or any(decision == "block" for decision, _ in gate)
    # A reply without a model call has no latency to count (#1107), a refusal
    # by the retrieval gate included (#1111).
    if not refused and result["answer"] != result.get("reference_text"):
        await metrics.record(
            collection=body.collection,
            retrieval_mode=body.retrieval_mode,
            retrieval_ms=result["retrieval_latency_ms"],
            llm_ms=result["llm_latency_ms"],
            chunks_retrieved=result["chunks_retrieved"],
        )

    return QueryResponse(**result)
