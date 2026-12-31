"""The export job: lifecycle, progress, the one-at-a-time guard and the writer guard.

Format lives in `packager.py`. This module only decides when a build runs, what
its status looks like while it does, and that two builds of the same collection
never overlap — they would race on the staging directory and the temporary
archive. A build runs under its collection's writer guard (#509).
"""
from __future__ import annotations
from services import telemetry

import asyncio
import logging
import threading
import uuid
from datetime import datetime, timezone

from services import collection_writes, jobstore, package_retention, packager

_log = logging.getLogger(__name__)

# Job records survive an API restart (#23); see jobstore.py.
_jobs = jobstore.JobStore("export")
# collection name -> job_id of the export currently running for it
_active: dict[str, str] = {}
# job_id -> a future done once that start has stored its record or released its
# slot. A start that finds the slot taken by one of these waits for it, so a 409
# never names a job that reads 404, or one that never comes to exist (#326).
_starting: dict[str, asyncio.Future] = {}
# The longest a start waits for another start's record, in seconds. A stalled
# write then gets EXPORT_STARTING instead of holding every later request (#338).
START_WAIT = 30.0
_lock = threading.Lock()
# Export workers that have started, and jobs settled before their worker
# could start (#529): whichever comes first wins, under _lock.
_started: set[str] = set()
_abandoned: set[str] = set()


class ExportStartingError(Exception):
    """Another start of this collection hadn't stored its record within
    START_WAIT, so there is no job to name yet (#338)."""


class ExportInProgressError(RuntimeError):
    """An export of this collection is already running; `job_id` names it. Its
    own type, so the router never answers another RuntimeError as
    EXPORT_IN_PROGRESS (#657)."""

    def __init__(self, job_id: str) -> None:
        super().__init__(job_id)
        self.job_id = job_id


def get_job(job_id: str) -> dict | None:
    return _jobs.get(job_id)


def job_records() -> list[tuple[str, dict, float | None]]:
    """Copies of every export record, for GET /export/jobs (#617)."""
    return _jobs.snapshot()


def active_job_for(collection: str) -> str | None:
    with _lock:
        return _active.get(collection)


@telemetry.traced("rag.export")
def _run(job_id: str, collection: str, include_models: bool,
         passphrase: str | None = None, encryption: str | None = None) -> None:
    job = _jobs[job_id]

    def progress(written: int) -> None:
        job["chunks_written"] = written

    # The terminal fields, written by the `finally` once the registration and
    # the collection's slot are free (#1162).
    outcome: dict = {}

    def finish(**fields) -> None:
        # The registration ends before the status turns terminal, so a client
        # that sees the export finish can delete the collection at once (#40).
        collection_writes.end_job("export", job_id)
        outcome.update(fields)

    try:
        # The whole build holds the collection's writer guard (#509), so a
        # re-ingest or tune can't commit between the chunk stream and the sources
        # step: chunks and sources come from one point in time. Guarded writers of
        # this collection wait (generation is refused busy); queries and other
        # collections don't. The job reads `queued` until the guard is ours, and
        # it is released before the terminal status is written.
        with collection_writes.guard(collection):
            job["status"] = "running"
            # `key` only when it is asked for, so a build without one is called as before.
            keyed = {"key": True} if encryption == "key" else {}
            result = packager.build(collection, include_models=include_models, progress=progress,
                                    passphrase=passphrase, **keyed)
    except packager.PackageError as exc:
        telemetry.outcome("error", exc)
        _log.warning("Export of %r refused (%s): %s", collection, exc.code, exc.message)
        finish(status="failed", error=f"PackageError: {exc.message}",
               error_code=exc.code, error_detail=exc.detail)
    except Exception as exc:                       # noqa: BLE001 - reported to the caller
        telemetry.outcome("error", exc)
        _log.exception("Export of %r failed", collection)
        finish(status="failed", error=f"{type(exc).__name__}: {exc}")
    except BaseException as exc:
        # A cancellation (or another non-Exception) ending the build still gives
        # the job a terminal status, so a polling client sees it end (#521). The
        # spec's export states have no `cancelled`; it is a failure that says so.
        # Re-raised so the cancellation propagates; `traced` records the outcome.
        _log.warning("Export of %r cancelled (%s)", collection, type(exc).__name__)
        finish(status="failed", error=f"{type(exc).__name__}: the export was "
               "cancelled before it finished. Start the export again.")
        raise
    else:
        # Recorded before the status turns completed, so a client that sees the
        # export finish also sees when its package expires (#677). A failure
        # leaves the package unrecorded, never expired: the job says so. The
        # collection is recorded too: an encrypted package follows its access (#794).
        # A key export's key file is recorded too, with the same finish time:
        # each is deleted by its own full download, and expiry deletes both (#676).
        # Both in one write, so the package is never recorded without its key (#860).
        warnings = list(result["warnings"])
        key_filename = result.get("key_filename")
        finished = datetime.now(timezone.utc)
        try:
            package_retention.record_export(result["filename"], finished, collection,
                                            key_filename=key_filename)
        except Exception:                          # noqa: BLE001 - reported in the warnings
            _log.exception("Could not record the expiry of package %s", result["filename"])
            if key_filename:
                warnings.append("The expiry of the package and its key file could not be recorded, so "
                                "they won't be deleted automatically. Delete both from ./exports by hand "
                                "once they have been copied.")
            else:
                warnings.append("The package's expiry could not be recorded, so it won't be deleted "
                                "automatically. Delete it from ./exports by hand once it has been copied.")
        finish(
            status="completed",
            filename=result["filename"],
            size_bytes=result["size_bytes"],
            chunks_written=result["chunk_count"],
            source_document_count=result["source_document_count"],
            fidelity=result["fidelity"],
            models_bundled=result["models_bundled"],
            retrieve_script=result["retrieve_script"],
            key_filename=key_filename,
            warnings=warnings,
        )
    finally:
        collection_writes.end_job("export", job_id)
        with _lock:
            # Only clear the slot if it is still ours.
            if _active.get(collection) == job_id:
                del _active[collection]
        # Last, in one write: a client that sees the export end can start the
        # next export of the collection at once, or delete it (#1162).
        if outcome:
            job.update(outcome)


def _worker(job_id: str, collection: str, include_models: bool,
            passphrase: str | None = None, encryption: str | None = None) -> None:
    """The export task's worker: runs `_run` unless the task has already settled
    the job, because it ended before this worker could start (#529)."""
    with _lock:
        if job_id in _abandoned:
            _abandoned.discard(job_id)
            return
        _started.add(job_id)
    _run(job_id, collection, include_models, passphrase, encryption)


async def start_export_job(collection: str, include_models: bool = False,
                           passphrase: str | None = None, owner: dict | None = None,
                           encryption: str | None = None) -> str:
    """Register the job and run the build off the event loop.

    `encryption` is `"key"` (a new X25519 key per package, #676), `"passphrase"`
    (#27) or `"none"`. Left out, it is `"passphrase"` with a passphrase and
    `"none"` without: the API's own default, a key, is set by POST /export
    (ExportRequest). The passphrase is handed to the worker as an argument
    only: the job record says `encryption` and `encrypted`, never a secret.

    Raises ExportInProgressError carrying the running job id if one is already in flight
    for this collection; that job's record is always stored by then (#326).
    Raises ExportStartingError if that start hasn't stored it within START_WAIT.
    """
    if encryption is None:
        encryption = "passphrase" if passphrase is not None else "none"
    if (encryption == "passphrase") != (passphrase is not None):
        raise ValueError("a passphrase goes with encryption 'passphrase' only")
    job_id = str(uuid.uuid4())[:8]
    deadline = None
    while True:
        with _lock:
            running = _active.get(collection)
            if running is None:
                _active[collection] = job_id
                started = _starting[job_id] = asyncio.get_running_loop().create_future()
                break
            starting = _starting.get(running)
        if starting is None:
            raise ExportInProgressError(running)
        # That start hasn't stored its record yet: wait until it has, or has
        # released the slot, then look again (#326). Holds nothing meanwhile, and
        # gives up once START_WAIT has passed since the first wait (#338).
        loop = asyncio.get_running_loop()
        if deadline is None:
            deadline = loop.time() + START_WAIT
        done, _ = await asyncio.wait({starting}, timeout=max(0.0, deadline - loop.time()))
        if not done:
            raise ExportStartingError(collection)

    try:
        # Lets DELETE /collections refuse while this export reads the collection
        # (#40). Before the job record, so a refusal during a delete leaves none (#302).
        try:
            collection_writes.register_job(collection, "export", job_id)
        except collection_writes.CollectionDeletingError:
            with _lock:
                if _active.get(collection) == job_id:
                    del _active[collection]
            raise

        # The first write is durable, so it runs off the event loop (#309). A start
        # cancelled meanwhile releases its guards; the store removes the record. A
        # second start of this collection waits for this one (#326).
        try:
            await _jobs.create(job_id, {
                "job_id": job_id,
                "status": "queued",
                "collection": collection,
                "chunks_written": 0,
                "filename": None,
                "size_bytes": None,
                "source_document_count": None,
                "fidelity": None,
                "models_bundled": None,
                "retrieve_script": None,
                "encrypted": encryption != "none",
                "encryption": encryption,
                "key_filename": None,
                "warnings": [],
                "error": None,
                "error_code": None,
                "error_detail": None,
                "owner": owner,                 # who started it, for the job lists (#617)
            })
        except BaseException:
            collection_writes.end_job("export", job_id)
            with _lock:
                if _active.get(collection) == job_id:
                    del _active[collection]
            raise
    finally:
        with _lock:
            del _starting[job_id]
        started.set_result(None)

    # to_thread keeps the blocking Weaviate iteration off the event loop, so an
    # export does not stall the API: queries and other collections carry on, and
    # only guarded writes to this collection wait for it (spec §6.1, #509).
    # The task marks itself when its coroutine first runs, before it hands the
    # worker to the executor (#926). A task that ends unmarked was cancelled
    # before its first step: its worker can never run, so its job needs no
    # _abandoned entry. A marked task whose worker hasn't started keeps one, so
    # a worker whose thread starts late finds its job settled (#529). An entry
    # can still stay when a marked task's queued executor item is cancelled
    # before a thread runs it, or when to_thread itself raises (as at executor
    # shutdown): the worker never comes to clear it. Set and read on the loop.
    submitted = False

    async def _submit() -> None:
        nonlocal submitted
        submitted = True
        await asyncio.to_thread(telemetry.admitted(_worker), job_id, collection,
                                include_models, passphrase, encryption)

    task = asyncio.create_task(_submit())

    def _done(task: asyncio.Task) -> None:
        # _run ends the registration first; this also covers a task that never
        # ran its worker. Such a task (cancelled before its thread started, #529)
        # settles the job here: registration, then slot, then status (#40), so a
        # client that sees it fail can delete the collection or export again.
        collection_writes.end_job("export", job_id)
        with _lock:
            if job_id in _started:
                # The worker ran, or is running: it settles its own job.
                _started.discard(job_id)
                return
            if submitted:
                _abandoned.add(job_id)
            if _active.get(collection) == job_id:
                del _active[collection]
        # Retrieving the exception keeps asyncio from reporting it again; the
        # warning carries its traceback instead (#926).
        exc = None if task.cancelled() else task.exception()
        if exc is None:
            _log.warning("Export of %r cancelled before it started", collection)
        else:
            _log.warning("Export of %r failed before it started", collection, exc_info=exc)
        job = _jobs.get(job_id)
        # This write stays on the event loop, as ingest's done callback's does
        # (#309): a done callback is synchronous and saves one small record.
        # error_code stays null, as for a build that is cancelled (#529); an
        # error other than a cancellation records its own type and message, as
        # _run records an unexpected failure (#926).
        if job is not None and job.get("status") not in jobstore.TERMINAL:
            error = ("CancelledError: the export was cancelled before it finished. "
                     "Start the export again." if exc is None else f"{type(exc).__name__}: {exc}")
            job.update(status="failed", error=error)

    task.add_done_callback(_done)
    return job_id
