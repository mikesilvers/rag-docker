from __future__ import annotations
import asyncio
import logging
from fastapi import APIRouter, Form, Request, UploadFile, File
from pydantic import ValidationError

from models.schemas import (COLLECTION_NAME_MAX, CollectionName, IngestConfig,
                            IngestConfigResponse, IngestJobEntry, IngestJobList,
                            IngestUploadResponse, JobStatusResponse)
from services import audit, ingest_config, ingest_estimate, job_lists
from services import ingest_pipeline
from services import weaviate_client as wc
from services.collection_writes import CollectionDeletingError, canonical
from auth import access
from utils import (api_error, collection_check_unavailable, collection_deleting_error, collection_not_found,
                   usable_collection)

router = APIRouter(prefix="/ingest")
_log = logging.getLogger(__name__)

class SaveIngestConfigBody(IngestConfig):
    collection: CollectionName


@router.post("/upload", response_model=IngestUploadResponse, status_code=202)
async def ingest_upload(
    collection: str = Form(..., max_length=COLLECTION_NAME_MAX),
    strategy: str = Form("overlap"),
    # Strings, so IngestConfig parses them and a non-numeric value is
    # INVALID_SETTINGS like any other invalid setting, not a form error.
    chunk_size: str = Form("1000"),
    chunk_overlap: str = Form("200"),
    similarity_threshold: str = Form("0.85"),
    min_chunk_size: str = Form("100"),
    files: list[UploadFile] = File(...),
    # Injected by FastAPI; None only when a test calls the handler directly.
    request: Request = None,
):
    # A form field's default is not validated through CollectionName, so the
    # stored-name rule is applied here (#372); its length limit is the form
    # field's own max_length (#1197).
    collection = canonical(collection)
    # The audit record's parameters (#29): the uploaded files' names and sizes,
    # never their content.
    audit.note(collection=collection, files=[f.filename for f in files], file_count=len(files),
               total_bytes=sum(f.size or 0 for f in files))
    try:
        return await _ingest_upload(collection, strategy, chunk_size, chunk_overlap,
                                    similarity_threshold, min_chunk_size, files,
                                    job_lists.job_owner(request), request)
    except Exception:
        # Anything not handled below used to reach the client as a plain-text
        # 500, which the Import page could only show as "HTTP 500" (#290).
        # %r: a filename can hold a newline that would forge a log line (#298).
        _log.exception("Upload to collection %r failed unexpectedly (files: %r)",
                       collection, [f.filename for f in files])
        return api_error(500, "INGEST_FAILED",
                         "The upload failed because of an unexpected server error. "
                         "The API log has the details.")


async def _ingest_upload(collection, strategy, chunk_size, chunk_overlap,
                         similarity_threshold, min_chunk_size, files, owner=None, request=None):
    try:
        config = IngestConfig(chunking_strategy=strategy, chunk_size=chunk_size,
                              chunk_overlap=chunk_overlap, similarity_threshold=similarity_threshold,
                              min_chunk_size=min_chunk_size)
    except ValidationError as exc:
        return api_error(422, "INVALID_SETTINGS", "Invalid chunking settings.",
                         detail={"errors": exc.errors(include_context=False, include_input=False)})
    # A collection the caller may not use answers as one that doesn't exist (#606).
    if not await access.check(request, collection):
        return collection_not_found(collection)
    try:
        exists = await wc.collection_exists(collection)
    except Exception:                                 # noqa: BLE001
        # Weaviate couldn't be asked; the cause is logged, not sent (#366).
        _log.exception("Could not check whether %r exists for an ingest upload", collection)
        return collection_check_unavailable(collection, "No job was started")
    if not exists:
        return api_error(404, "COLLECTION_NOT_FOUND", f"Collection '{collection}' not found.")

    try:
        job_id = await ingest_pipeline.start_ingest_job(
            files=files,
            collection=collection,
            strategy=config.chunking_strategy,
            chunk_size=config.chunk_size,
            chunk_overlap=config.chunk_overlap,
            similarity_threshold=config.similarity_threshold,
            min_chunk_size=config.min_chunk_size,
            owner=owner,
        )
    except CollectionDeletingError:
        return collection_deleting_error(collection)
    except ingest_pipeline.UploadRejected as exc:
        return api_error(exc.status, exc.code, exc.message, detail=exc.detail)
    except ingest_pipeline.NoSupportedFiles as exc:
        # Only this type: any other error reaches ingest_upload's handler (#657).
        return api_error(400, "NO_SUPPORTED_FILES", str(exc))

    return IngestUploadResponse(
        job_id=job_id,
        status="queued",
        files_queued=len(files),
        collection=collection,
    )


@router.get("/jobs", response_model=IngestJobList)
async def list_jobs(request: Request):
    """The caller's running and recent ingest jobs (#617; see services/job_lists)."""
    principal = request.state.auth
    def build():
        items = job_lists.job_items(ingest_pipeline.job_records())
        return job_lists.entries(IngestJobEntry, items, principal)
    return IngestJobList(jobs=await asyncio.to_thread(build))


@router.get("/job/{job_id}", response_model=JobStatusResponse)
async def job_status(job_id: str, request: Request = None):
    job = ingest_pipeline.get_job(job_id)
    # A job on a collection the caller may not use answers as a missing one (#606).
    if job is None or (job.get("collection") and not await access.check(request, job["collection"], "JOB_NOT_FOUND")):
        return api_error(404, "JOB_NOT_FOUND", f"Job '{job_id}' not found.")
    # The time estimate (#614) is computed as the status is read; its first
    # read of the saved rate is a file read, so it runs off the event loop.
    estimate = await asyncio.to_thread(ingest_estimate.view, job)
    return JobStatusResponse(**{**job, **estimate})


@router.get("/config/{collection}", response_model=IngestConfigResponse)
async def get_ingest_config(collection: CollectionName, request: Request = None):
    # A missing collection, or one the caller may not use, is a 404 (#606).
    refusal = await usable_collection(request, collection, "No settings were read")
    if refusal is not None:
        return refusal
    cfg, is_default = await asyncio.to_thread(ingest_config.resolve, collection)
    return IngestConfigResponse(is_default=is_default, **cfg)


@router.post("/config", response_model=IngestConfigResponse, status_code=201)
async def save_ingest_config(body: SaveIngestConfigBody, request: Request = None):
    audit.note(collection=body.collection)        # the audit record's collection (#29)
    refusal = await usable_collection(request, body.collection, "No settings were saved")
    if refusal is not None:
        return refusal
    cfg = body.model_dump()
    if "scan" not in body.model_fields_set:
        # A client that sends only the chunking fields never turns a scan off (#1114).
        cfg["scan"] = (await asyncio.to_thread(ingest_config.resolve, body.collection))[0]["scan"]
    await asyncio.to_thread(ingest_config.save, cfg)
    return IngestConfigResponse(is_default=False, **cfg)
