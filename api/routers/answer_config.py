"""Per-collection answer settings (#1106).

Mirrors the retrieval-config endpoints: GET takes the collection in the path,
POST takes it in the body and replaces the whole set.
"""
from __future__ import annotations

import asyncio

from fastapi import APIRouter, Request

from models.schemas import AnswerConfigResponse, CollectionName, SaveAnswerConfigBody
from services import answer_config, audit, reference_source
from utils import answer_settings_invalid, reference_source_invalid, usable_collection

router = APIRouter(prefix="/answer")


@router.get("/config/{collection}", response_model=AnswerConfigResponse)
async def get_answer_config(collection: CollectionName, request: Request = None):
    # A missing collection, or one the caller may not use, is a 404 (#606).
    refusal = await usable_collection(request, collection, "No settings were read")
    if refusal is not None:
        return refusal
    try:
        cfg, is_default = await asyncio.to_thread(answer_config.resolve, collection)
    except answer_config.InvalidAnswerSettings:
        return answer_settings_invalid(collection, "No settings were read")
    return AnswerConfigResponse(is_default=is_default, **cfg)


@router.post("/config", response_model=AnswerConfigResponse, status_code=201)
async def save_answer_config(body: SaveAnswerConfigBody, request: Request = None):
    audit.note(collection=body.collection)        # the audit record's collection (#29), never the text
    refusal = await usable_collection(request, body.collection, "No settings were saved")
    if refusal is not None:
        return refusal
    if body.reference_source:
        # Checked now, so a mistake shows here and not at the next question (#1107).
        try:
            await asyncio.to_thread(reference_source.load, body.reference_source)
        except reference_source.InvalidReferenceSource as exc:
            return reference_source_invalid(body.collection, f"{exc} No settings were saved.")
    cfg = body.model_dump()
    await asyncio.to_thread(answer_config.save, cfg)
    return AnswerConfigResponse(is_default=False, **cfg)
