from __future__ import annotations
import asyncio
import json
import logging
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from auth import access, store
from config import settings
from models.schemas import (
    CollectionAccessRequest,
    CollectionAccessResponse,
    CollectionInfo,
    CollectionName,
    CollectionsResponse,
    CreateCollectionRequest,
)
from services import anonymous_qa, answer_config, audit, collection_writes, held_passages
from services import weaviate_client as wc
from services.collection_writes import CollectionInUseError, aliases
from services.folder_sync import sync_folder as _sync_folder  # shared helper (#488)
from utils import api_error, collection_check_unavailable

router = APIRouter(prefix="/collections")
_log = logging.getLogger(__name__)

_REGISTRY_FILE: Path | None = None
_registry_lock = asyncio.Lock()


def _registry_path() -> Path:
    global _REGISTRY_FILE
    if _REGISTRY_FILE is None:
        _REGISTRY_FILE = Path(settings.upload_dir) / "collection_registry.json"
    return _REGISTRY_FILE


class _RegistryUnreadable(Exception):
    """The registry file exists but can't be read as a JSON object (#388)."""


def _load_registry() -> dict:
    """The registry, or {} when the file doesn't exist yet. A file that exists but
    can't be read, isn't JSON or isn't an object raises _RegistryUnreadable, so it
    is never taken for an empty registry and overwritten by the next save (#388)."""
    p = _registry_path()
    try:
        text = p.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeDecodeError) as exc:
        raise _RegistryUnreadable(f"{p} can't be read: {exc}") from exc
    try:
        reg = json.loads(text)
    except ValueError as exc:
        raise _RegistryUnreadable(f"{p} isn't valid JSON: {exc}") from exc
    if not isinstance(reg, dict):
        raise _RegistryUnreadable(f"{p} isn't a JSON object")
    return reg


def _save_registry(reg: dict) -> None:
    """Publish the whole registry atomically (#388): a uniquely named temporary file
    in the same folder, fsynced, then os.replace, then the folder fsynced (#445). A
    failure before the replace leaves the old file whole and no temporary file, and
    raises; a failed folder fsync raises with the new file in place. Callers hold
    _registry_lock."""
    p = _registry_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(reg, indent=2)
    # mkstemp creates the file 0600, like the job and session files.
    fd, tmp = tempfile.mkstemp(prefix=f".{p.name}.", suffix=".tmp", dir=p.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as output:
            output.write(payload)
            output.flush()
            os.fsync(output.fileno())
        os.replace(tmp, p)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    _sync_folder(p.parent)


def remove_interrupted_saves() -> None:
    """Remove the temporary files of registry saves a crash interrupted (#445).
    The registry itself is whole: a save replaces it only once its temporary file
    is complete. Called once at startup, before any request, so no save is in
    progress. A leftover that can't be removed is logged and kept."""
    p = _registry_path()
    for leftover in p.parent.glob(f".{p.name}.*.tmp"):
        try:
            leftover.unlink()
        except OSError:
            _log.exception("Could not remove interrupted registry write %s", leftover)


@router.get("", response_model=CollectionsResponse)
async def list_collections(request: Request = None):
    try:
        raw = await wc.get_collections()
    except Exception:                                 # noqa: BLE001
        # Weaviate couldn't be read; the cause is logged, not sent (#373).
        _log.exception("Could not list the collections")
        return api_error(503, "SERVICE_UNAVAILABLE",
                         "Cannot list the collections: Weaviate could not be read. "
                         "Try again when Weaviate is available.")
    try:
        registry = await asyncio.to_thread(_load_registry)
    except _RegistryUnreadable as exc:
        # Listed without created_at; the file is left for someone to fix (#388).
        _log.warning("The collection registry can't be read, so created_at is null "
                     "for every collection: %s", exc)
        registry = {}
    # Only the collections the caller may use (#606); Engineers see all.
    visible = await asyncio.to_thread(access.visible_filter, access.principal_of(request))
    items = [
        CollectionInfo(
            name=c["name"],
            object_count=c["object_count"],
            index_type=c["index_type"],
            distance_metric=c["distance_metric"],
            created_at=registry.get(c["name"]),
            hnsw_config=c.get("hnsw_config"),
        )
        for c in raw
        if visible(c["name"])
    ]
    return CollectionsResponse(collections=items)


# How long a create waits for a writer that holds its name, such as an import
# creating it (#1106).
_LEFTOVER_WAIT_SECONDS = 30


def _clear_leftover_answers(name: str) -> bool:
    """Remove the answer settings (#1106) and held passages (#1118) an earlier
    collection of this name left; False when the collection exists after all,
    and nothing is removed.

    A delete that stopped half-way or a swept import can leave them. Looked at
    again under the writer guard, since an import or a rebuild that holds the
    name saves its own settings there."""
    if not answer_config.exists(name) and not held_passages.exists(name):
        return True
    with collection_writes.guard(name, timeout=_LEFTOVER_WAIT_SECONDS):
        if wc._collection_exists_sync(name):
            return False
        answer_config.delete(name)
        held_passages.delete(name)
    return True


@router.post("", status_code=201)
async def create_collection(body: CreateCollectionRequest, request: Request = None):
    audit.note(collection=body.name)              # the audit record's collection (#29)
    try:
        exists = await wc.collection_exists(body.name)
    except Exception:                                 # noqa: BLE001
        # Weaviate couldn't be asked; the cause is logged, not sent (#366).
        _log.exception("Could not check whether %r exists before creating it", body.name)
        return collection_check_unavailable(body.name, "No collection was created")
    if exists:
        return api_error(409, "COLLECTION_EXISTS", f"Collection '{body.name}' already exists.")

    # A new collection never starts with an older one's answer settings (#1106)
    # or held passages (#1118).
    try:
        free = await asyncio.to_thread(_clear_leftover_answers, body.name)
    except Exception:                                 # noqa: BLE001
        _log.exception("Could not clear leftover answer settings of %r; it was not created", body.name)
        return api_error(500, "CREATE_FAILED", "Failed to create collection.")
    if not free:
        return api_error(409, "COLLECTION_EXISTS", f"Collection '{body.name}' already exists.")

    # A new collection starts restricted to the account that created it (#606),
    # written before it exists, so it is never open: if this write fails nothing
    # is created, and if the create fails the state goes back (put_back), but
    # only when the collection is known not to exist: a create Weaviate applied
    # but answered with an error keeps the restriction (#788).
    principal = access.principal_of(request)
    states = None
    if principal is not None:
        try:
            states = await asyncio.to_thread(store.restrict_to, body.name, principal.user_id)
        except Exception:                             # noqa: BLE001
            _log.exception("Could not restrict new collection %r; it was not created", body.name)
            return api_error(500, "CREATE_FAILED", "Failed to create collection.")

    try:
        await wc.create_collection(
            name=body.name,
            index_type=body.index_type,
            distance_metric=body.distance_metric,
            hnsw_config=body.hnsw_config.model_dump(),
        )
    except Exception:                                 # noqa: BLE001
        # The cause is logged, not sent (#373).
        _log.exception("Could not create collection %r", body.name)
        if states is not None:
            try:
                gone = not await wc.collection_exists(body.name)
            except Exception:                         # noqa: BLE001
                _log.exception("Could not check whether %r exists after a failed create", body.name)
                gone = False
            if not gone:
                _log.warning("Collection %r may exist after a failed create; its restriction stays", body.name)
            else:
                try:
                    await asyncio.to_thread(store.put_back, body.name, states[1], states[0])
                except Exception:                         # noqa: BLE001
                    _log.exception("Could not put back the access state of %r after a failed create", body.name)
        return api_error(500, "CREATE_FAILED", "Failed to create collection.")

    async with _registry_lock:
        try:
            registry = await asyncio.to_thread(_load_registry)
        except _RegistryUnreadable:
            # Kept as it is, never overwritten with this one entry (#388).
            _log.exception("Collection %r was created, but its created_at was not recorded: "
                           "the collection registry can't be read and is left unchanged",
                           body.name)
        else:
            registry[body.name] = datetime.now(timezone.utc).isoformat()
            await asyncio.to_thread(_save_registry, registry)

    return JSONResponse(status_code=201, content={"name": body.name, "status": "created"})


# How a refused delete names the job in the way (#40). The UI shows the message
# as it is, so each one reads as a sentence on its own.
_BUSY_PHRASES = {
    "ingest": "An ingest job is running for this collection",
    "export": "An export job is running for this collection",
    "import": "An import job is running for this collection",
    "tune": "A tuning job is running for this collection",
    "goldstandard": "A gold-standard generation job is running for this collection",
}


def _busy_error(name: str, jobs: list[tuple[str, str]]):
    kind, job_id = jobs[0]
    phrase = _BUSY_PHRASES.get(kind, f"A {kind} job is running for this collection")
    return api_error(
        409, "COLLECTION_BUSY",
        f"{phrase} ('{name}', job {job_id}). Delete the collection after the job finishes.",
        detail={"collection": name, "job_kind": kind, "job_id": job_id,
                "jobs": [{"job_kind": k, "job_id": j} for k, j in jobs]})


@router.delete("/{name}", status_code=200)
async def delete_collection(name: CollectionName, confirm: str | None = None):
    # Checked first, before the collection is even looked up, and as text, so a
    # value other than `true` is a 400 like a missing one, never a 422 (#302).
    if (confirm or "").lower() != "true":
        return api_error(400, "CONFIRMATION_REQUIRED", "Add ?confirm=true to confirm deletion.")
    try:
        exists = await wc.collection_exists(name)
    except Exception:                                 # noqa: BLE001
        # Weaviate couldn't be asked; the cause is logged, not sent (#366).
        _log.exception("Could not check whether %r exists before deleting it", name)
        return collection_check_unavailable(name, "Nothing was deleted")
    if not exists:
        return api_error(404, "COLLECTION_NOT_FOUND", f"Collection '{name}' not found.")

    try:
        # Refused, not queued, while a job is active: waiting deleted the job's
        # data after it finished, and a delete that ran first let a queued
        # ingest recreate the collection (#40).
        count = await wc.delete_collection_when_idle(name)
    except CollectionInUseError as exc:
        return _busy_error(name, exc.jobs)
    except Exception:                                 # noqa: BLE001
        # The cause is logged, not sent (#373).
        _log.exception("Could not delete collection %r", name)
        return api_error(500, "DELETE_FAILED", "Failed to delete collection.")

    async with _registry_lock:
        try:
            registry = await asyncio.to_thread(_load_registry)
        except _RegistryUnreadable:
            # Kept as it is, never overwritten without its other entries (#388).
            _log.exception("Collection %r was deleted, but its created_at was not removed: "
                           "the collection registry can't be read and is left unchanged",
                           name)
        else:
            for spelling in aliases(name):
                registry.pop(spelling, None)
            await asyncio.to_thread(_save_registry, registry)

    # A later collection of the same name starts afresh (#606).
    await asyncio.to_thread(store.drop_collection_access, name)
    return {"name": name, "objects_deleted": count}


# ── per-collection access (#606) ─────────────────────────────────────────────

def _access_body(state: store.CollectionAccess) -> CollectionAccessResponse:
    return CollectionAccessResponse(restricted=state.restricted, users=list(state.users),
                                    service_principals=list(state.service_principals), groups=list(state.groups))


async def _missing(name: str, outcome: str):
    """The 503 or 404 when the collection can't be confirmed, else None."""
    try:
        exists = await wc.collection_exists(name)
    except Exception:                                 # noqa: BLE001
        _log.exception("Could not check whether %r exists for its access settings", name)
        return collection_check_unavailable(name, outcome)
    if not exists:
        return api_error(404, "COLLECTION_NOT_FOUND", f"Collection '{name}' not found.")
    return None


@router.get("/{name}/access", response_model=CollectionAccessResponse)
async def get_collection_access(name: CollectionName):
    """Open, or restricted and to whom (Engineers, in a browser session)."""
    missing = await _missing(name, "Nothing was read")
    if missing is not None:
        return missing
    return _access_body(await asyncio.to_thread(store.collection_access, name))


def _names(before: tuple, after: tuple) -> tuple[list, list]:
    return sorted(set(after) - set(before)), sorted(set(before) - set(after))


@router.put("/{name}/access", response_model=CollectionAccessResponse)
async def set_collection_access(name: CollectionName, body: CollectionAccessRequest, request: Request = None):
    """Set who may use the collection, the whole state at once (#606), groups included (#784)."""
    audit.note(collection=name)
    missing = await _missing(name, "Nothing was changed")
    if missing is not None:
        return missing
    try:
        before, after = await asyncio.to_thread(store.set_collection_access, name, body.restricted,
                                                body.users, body.service_principals, body.groups)
    except store.Refused as exc:
        return api_error(422, "INVALID_PARAMETER", str(exc))
    added_users, removed_users = _names(before.users, after.users)
    added_svc, removed_svc = _names(before.service_principals, after.service_principals)
    added_groups, removed_groups = _names(before.groups, after.groups)
    audit.note(restricted_before=before.restricted, restricted_after=after.restricted,
               added={"users": added_users, "service_principals": added_svc, "groups": added_groups},
               removed={"users": removed_users, "service_principals": removed_svc, "groups": removed_groups})
    if after.restricted:
        # Only some accounts may use it now: it is no longer open to anonymous
        # questions (#1109). A failure here still leaves it closed, since
        # every anonymous question checks the access again.
        try:
            closed = await asyncio.to_thread(anonymous_qa.forget, name)
        except OSError:
            _log.exception("Could not close anonymous questions on restricted collection %r", name)
            closed = False
        if closed:
            audit.note(anonymous_qa_closed=True)
    actor = getattr(access.principal_of(request), "username", "?")
    _log.warning("Admin %r set the access of collection %r: %s, %d people, %d service principals and %d groups "
                 "granted", actor, name, "restricted" if after.restricted else "open", len(after.users),
                 len(after.service_principals), len(after.groups))
    return _access_body(after)
