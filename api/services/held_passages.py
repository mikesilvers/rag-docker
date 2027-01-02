"""Held passages (#1118): the chunks the ingest passage check held for review.

One JSON file per collection, `<UPLOAD_DIR>/held_passages/<name>.json`, the
canonical name (first letter upper case) made safe as ingest settings do:

    {"held": [<passage>, ...], "released": {"<file>": ["<sha256>", ...]}}

A passage: `id` (32 hex), `file` (the file's stored name), `source_file` (its
part name when the file was split, else the name), `reason`
(`injection_pattern`, `instructions` or `check_failed`), `pattern` (the pattern
id or null), `check_reason` (the model's reason or null), `text` (the chunk's
text after the scan's redactions), `held_at` (UTC ISO time) and `properties`
(the chunk's stored properties other than `content` and `chunk_index`).
`released` keeps, per file, the SHA-256 of text released from review, so a
re-chunk stores it without holding it again.

Writes are atomic (settings_store.publish); interrupted saves are removed at
startup. One lock in the process serializes reads and writes. An unreadable
or invalid file reads as empty (logged, without text) and the next write
replaces it. The store is never exported, and no text goes to the logs.
"""
from __future__ import annotations

import hashlib
import json
import logging
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable

from config import settings
from services import collection_writes, ingest_config, settings_store

log = logging.getLogger(__name__)

_FOLDER = "held_passages"
_lock = threading.Lock()


def _dir() -> Path:
    return Path(settings.upload_dir) / _FOLDER


def _path(collection: str) -> Path:
    # Both spellings of a name (Foo, foo) share one store.
    name = collection_writes.canonical(collection)
    return _dir() / f"{ingest_config._safe_name(name)}.json"


def text_hash(text: str) -> str:
    """The SHA-256 (hex) of a passage's text, as released hashes keep it."""
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()


def entry(text: str, reason: str, pattern: str | None, check_reason: str | None,
          file: str, source_file: str, properties: dict) -> dict:
    """A new held passage."""
    return {
        "id": uuid.uuid4().hex,
        "file": file,
        "source_file": source_file,
        "reason": reason,
        "pattern": pattern,
        "check_reason": check_reason,
        "text": text,
        "held_at": datetime.now(timezone.utc).isoformat(),
        "properties": {k: v for k, v in properties.items() if k not in ("content", "chunk_index")},
    }


def _valid(data: object) -> bool:
    if not isinstance(data, dict) or set(data) != {"held", "released"}:
        return False
    held, released = data["held"], data["released"]
    if not isinstance(held, list) or not isinstance(released, dict):
        return False
    for passage in held:
        if not isinstance(passage, dict) or not isinstance(passage.get("id"), str) \
                or not isinstance(passage.get("file"), str) \
                or not isinstance(passage.get("text"), str) \
                or not isinstance(passage.get("properties"), dict):
            return False
    return all(isinstance(v, list) and all(isinstance(h, str) for h in v)
               for v in released.values())


def _read(collection: str) -> dict:
    """The store, with the lock held. Missing, unreadable or invalid: empty."""
    path = _path(collection)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"held": [], "released": {}}
    except (OSError, ValueError) as exc:
        log.warning("Held passages of %r can't be read (%s); read as none",
                    collection, type(exc).__name__)
        return {"held": [], "released": {}}
    if not _valid(data):
        log.warning("Held passages of %r are invalid; read as none", collection)
        return {"held": [], "released": {}}
    return data


def _write(collection: str, data: dict) -> None:
    """Replace the store, with the lock held (creates the folder)."""
    _dir().mkdir(parents=True, exist_ok=True)
    settings_store.publish(_path(collection), data)


def replace_file(collection: str, file: str, passages: list[dict]) -> None:
    """A file completed (re-ingest, S7.1): its held passages become `passages`
    and its released hashes are cleared. Writes nothing when there is no
    store and nothing to hold."""
    with _lock:
        if not passages and not _path(collection).exists():
            return
        data = _read(collection)
        data["held"] = [p for p in data["held"] if p["file"] != file] + list(passages)
        data["released"].pop(file, None)
        _write(collection, data)


def replace_all(collection: str, passages: list[dict], files_read: Iterable[str]) -> None:
    """A re-chunk rebuilt the collection: the held list becomes `passages`,
    and released hashes stay only for the files it read."""
    files = set(files_read)
    with _lock:
        if not passages and not _path(collection).exists():
            return
        data = _read(collection)
        data["held"] = list(passages)
        data["released"] = {f: h for f, h in data["released"].items() if f in files}
        _write(collection, data)


def released(collection: str, file: str) -> set[str]:
    """The released hashes of a file."""
    with _lock:
        return set(_read(collection)["released"].get(file, []))


def list_held(collection: str) -> list[dict]:
    """Every held passage, oldest first."""
    with _lock:
        return list(_read(collection)["held"])


def get(collection: str, passage_id: str) -> dict | None:
    with _lock:
        for passage in _read(collection)["held"]:
            if passage["id"] == passage_id:
                return passage
    return None


def mark_released(collection: str, passage_id: str) -> dict | None:
    """Remove a released passage from the held list and keep its text's hash
    for its file. The passage, or None when it isn't held."""
    with _lock:
        data = _read(collection)
        for n, passage in enumerate(data["held"]):
            if passage["id"] == passage_id:
                del data["held"][n]
                hashes = data["released"].setdefault(passage["file"], [])
                digest = text_hash(passage["text"])
                if digest not in hashes:
                    hashes.append(digest)
                _write(collection, data)
                return passage
    return None


def discard(collection: str, passage_id: str) -> dict | None:
    """Remove a passage from the held list. The passage, or None."""
    with _lock:
        data = _read(collection)
        for n, passage in enumerate(data["held"]):
            if passage["id"] == passage_id:
                del data["held"][n]
                _write(collection, data)
                return passage
    return None


def exists(collection: str) -> bool:
    """Whether the collection has a store (held passages or released hashes)."""
    return _path(collection).exists()


def delete(collection: str) -> None:
    """Remove a collection's store (collection delete, create and import)."""
    with _lock:
        _path(collection).unlink(missing_ok=True)


def remove_interrupted_saves() -> None:
    """At startup: remove the temporary files of interrupted saves. The folder
    isn't created."""
    settings_store.remove_interrupted_saves(_dir())
