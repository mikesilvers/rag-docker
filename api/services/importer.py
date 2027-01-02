"""The import job: validate a package, then build a collection from it.

Reads the package through `packager.py` so the format has exactly one
implementation. Validation order is spec §6.2 and stops at the first failure.

**Atomicity, and where it departs from the plan.** The plan said to build into a
temporary collection and rename it on success. Weaviate has no rename:
`client.collections` offers create/delete/exists/get/list_all and nothing else,
confirmed against 4.23.1. So the guarantee in spec §6.5 — a failed import leaves
no partial collection and never destroys the target — is met differently
depending on whether there is anything to protect:

* `abort` and `rename` produce a collection name that does not yet exist, so the
  build goes straight into it and is deleted on failure. Nothing pre-existing is
  at risk, and there is no second pass.
* `replace` builds into a temporary collection first, to prove the package
  inserts cleanly, and only then deletes the existing collection and builds the
  real one. That costs a second insert pass, which is the price of a
  staged replace with a recoverable failure path in a database that cannot rename. If the second pass
  fails, the temporary collection is *kept* and named in the error, so the data
  is recoverable rather than lost.
"""
from __future__ import annotations
from services import telemetry

import asyncio
import json
import logging
import os
import stat
import re
import shutil
import tempfile
import threading
import uuid
from pathlib import Path
from contextlib import nullcontext

from auth import access
from auth import store as auth_store
from config import settings
from models.schemas import SEARCH_EF_MAX, SEARCH_EF_MIN
from services import age_stream
from services import answer_config
from services import goldstandard
from services import held_passages
from services import ingest_config
from services import model_bundle
from services import origins
from services import packager
from services import retrieval_config
from services import sources
from services import weaviate_client as wc
from services import batch_write, collection_recovery, collection_writes, jobstore
from services.packager import PackageError

_log = logging.getLogger(__name__)

ON_CONFLICT = ("abort", "rename", "replace")

# Job records survive an API restart (#23); see jobstore.py.
_jobs = jobstore.JobStore("import")
# Package names being imported: the file the worker opens, whatever the path
# spelling sent (#391).
_active: set[str] = set()
# Target collections claimed by an import job, canonical name -> job id. A second
# import into the same target is refused whatever its conflict mode, so two
# imports never build, mark or clean up one collection at once (#391).
_targets: dict[str, str] = {}
_lock = threading.Lock()
# A cancelled import's error (#871); its code is IMPORT_FAILED, as for an
# unexpected failure.
_CANCELLED = ("CancelledError: the import was cancelled before it finished. "
              "Start the import again.")
# Import workers that have started, and jobs settled before their worker
# could start (#871): whichever comes first wins, under _lock.
_started: set[str] = set()
_abandoned: set[str] = set()

# Weaviate capitalises the first character of a collection name and rejects
# anything outside [A-Za-z0-9_]. Both were confirmed against the live server.
_NAME_OK = re.compile(r"^[A-Za-z][A-Za-z0-9_]*$")


class PassphraseError(Exception):
    """A passphrase or key missing for an encrypted package, given for one that
    is not encrypted or that takes the other, or a key that isn't one (#27,
    #676). Raised before any job exists; `code` is the API code."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


class ImportInProgressError(RuntimeError):
    """An import of this package file is already running. Its own type, so the
    router never answers another RuntimeError as IMPORT_IN_PROGRESS (#657)."""

    def __init__(self, filename: str) -> None:
        super().__init__(filename)
        self.filename = filename


def get_job(job_id: str) -> dict | None:
    return _jobs.get(job_id)


def job_records() -> list[tuple[str, dict, float | None]]:
    """Copies of every import record, for GET /import/jobs (#617)."""
    return _jobs.snapshot()


# ── Surviving a hard kill ─────────────────────────────────────────────────────
#
# `abort` and `rename` build straight into the target collection, so there is no
# staging name for the startup sweep to recognise. A SIGKILL during the insert
# would leave a half-filled collection that looks like a real one. A marker
# written before the build, and removed after it, lets the next start tell the
# two apart. The marker's instance token is also written into the collection's
# schema description, so a collection created later under the same name is
# never mistaken for the interrupted import.

def _markers_dir() -> Path:
    d = Path(settings.upload_dir) / "imports_in_progress"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _marker_path(collection: str) -> Path:
    return _markers_dir() / f"{_safe_file(collection)}.json"


def _instance_description(instance: str) -> str:
    return f"rag-import:{instance}"


def _read_marker(path: Path) -> tuple[dict, Path]:
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 4096:
        raise ValueError("Import ownership must be a regular metadata file of at most 4096 bytes")
    data = json.loads(path.read_text())
    collection, count = data["collection"], data["expected_chunks"]
    snapshot = data["expected_snapshot"]
    # Version 3 predates the instance identity: it is read so that its cleanup
    # can finish and its snapshot stays named, but it never authorizes deletion.
    if (type(data.get("version")) is not int or data["version"] not in (3, 4)
            or not _NAME_OK.fullmatch(collection) or collection != canonical(collection)
            or path.name != f"{collection}.json" or type(count) is not int or count < 0
            or data["state"] not in ("building", "cleanup")
            or (data["version"] == 4 and (type(data["instance"]) is not str
                                          or not re.fullmatch(r"[0-9a-f]{32}", data["instance"])))
            or not re.fullmatch(r"[0-9a-f]{32}\.sqlite3", snapshot["file"])
            or not re.fullmatch(r"[0-9a-f]{64}", snapshot["sha256"])):
        raise ValueError("Invalid import ownership")
    return data, _markers_dir() / snapshot["file"]


def _mark_started(collection: str, expected_chunks: int, job_id: str, records) -> str:
    """Publish the marker; returns the instance token the target must carry."""
    instance = uuid.uuid4().hex
    snapshot = _markers_dir() / f"{uuid.uuid4().hex}.sqlite3"
    try:
        with batch_write.ExpectedRecords() as expected:
            try:
                expected.capture(records, expected_chunks)
            except (ValueError, KeyError, TypeError) as exc:
                raise PackageError("PACKAGE_CORRUPT", str(exc), {"file": "chunks.jsonl"}) from exc
            expected.snapshot(snapshot)
        with snapshot.open("rb") as data:
            os.fsync(data.fileno())
        collection_recovery._sync_dir(_markers_dir())
        collection_recovery._sync_dir(Path(settings.upload_dir))
        collection_recovery.atomic_json(_marker_path(collection), {
            "version": 4, "collection": collection, "expected_chunks": expected_chunks,
            "job_id": job_id, "state": "building", "instance": instance,
            "expected_snapshot": {"file": snapshot.name, "sha256": packager.sha256_file(snapshot)},
        })
    except Exception:
        try:
            snapshot.unlink(missing_ok=True)
        except OSError:
            _log.exception("Could not remove unpublished expectation snapshot %s", snapshot)
        raise
    return instance


def _mark_finished(collection: str) -> None:
    marker = _marker_path(collection)
    if not marker.exists():
        return
    record, snapshot = _read_marker(marker)
    if record["state"] != "cleanup":
        record["state"] = "cleanup"
        collection_recovery.atomic_json(marker, record)
    snapshot.unlink(missing_ok=True)
    marker.unlink()
    collection_recovery._sync_dir(_markers_dir())


# Extraction workspaces created by an import or a re-chunk, an ingest's upload
# staging (#377), and an export's staging (#549). Each removes its own directory
# in a `finally`, which a hard kill skips -- twelve of these were found holding
# 152 MB after the kill tests, a with-models package would leave 2.3 GB behind
# each time, and an ingest up to 512 MB of upload plus 2 GiB of extracted ZIP
# members.
_WORKDIR_PREFIXES = ("import-", "rechunk-", "batch-verify-", "ingest-", "prepare-",
                     "export-")
# Document preparation also writes two temporary files there (#640): the ZIP of
# a multi-part prepared download (prepare-*.zip) and a decompressed .json.gz
# (prepare-*.json). They are removed as regular files, besides as directories.
_PREPARE_FILE_SUFFIXES = (".zip", ".json")


def sweep_stale_workdirs() -> list[str]:
    """Remove work directories abandoned by a killed job; never follows a link."""
    root = Path(settings.upload_dir)
    removed: list[str] = []
    if not root.is_dir():
        return removed
    for entry in sorted(root.iterdir()):
        if not entry.name.startswith(_WORKDIR_PREFIXES):
            continue
        prepare_file = (entry.name.startswith("prepare-")
                        and entry.name.endswith(_PREPARE_FILE_SUFFIXES))
        size = packager.remove_leftover(entry, directory=True, regular_file=prepare_file)
        if size is not None:
            removed.append(f"{entry.name} ({size // (1024 * 1024)} MB)")
    return removed


def sweep_interrupted_imports() -> list[str]:
    """Remove collections left half-built by a killed import.

    Compare the expected identities, properties and vectors, not just count.
    Only the collection instance the import created, identified by the token
    in its schema description, can be deleted. Unreadable or legacy ownership
    cannot authorize destructive cleanup.
    """
    removed: list[str] = []
    for marker in sorted(_markers_dir().glob("*.json")):
        try:
            data, snapshot = _read_marker(marker)
            collection = data["collection"]
            if data["state"] == "building" and data["version"] == 3:
                # No instance identity: it cannot tell this import's collection
                # from a later one under the same name, so it never deletes.
                _log.warning("Import marker %s has no instance identity; kept, and never "
                             "used to delete %r", marker, collection)
                continue
            if data["state"] == "building":
                if snapshot.is_symlink() or not snapshot.is_file():
                    raise ValueError("Expected-record snapshot is not a regular file")
                if packager.sha256_file(snapshot) != data["expected_snapshot"]["sha256"]:
                    raise ValueError("Expected-record snapshot integrity mismatch")
                with batch_write.ExpectedRecords() as expected:
                    expected.load_snapshot(snapshot, data["expected_chunks"])
                    if wc._collection_exists_sync(collection):
                        col = wc.get_client().collections.get(collection)
                        if telemetry.call("weaviate.config", col.config.get).description != _instance_description(data["instance"]):
                            # Created after the import stopped, for example while
                            # an earlier start could not resolve this marker.
                            _log.warning("Collection %r is not the one the interrupted import "
                                         "created; kept, and its import marker retired", collection)
                        else:
                            try:
                                expected.verify(col, exact=True)
                            except batch_write.BatchVerificationError:
                                telemetry.call("weaviate.delete", wc.get_client().collections.delete, collection)
                                removed.append(f"{collection} (persisted records did not match import)")
            # Cleanup is an explicit durable phase: failure here never converts
            # a verified target back into a candidate for backend deletion.
            _mark_finished(collection)
        except Exception:
            _log.exception("Could not resolve import ownership %s; preserved", marker)
            continue
    _sweep_orphaned_snapshots()
    return removed


def _sweep_orphaned_snapshots() -> None:
    """Remove expectation snapshots that no marker names.

    A kill between writing the snapshot and publishing its marker, or a new
    import overwriting a marker, leaves one behind. A marker that cannot be
    parsed might name any of them, so then nothing is removed.
    """
    directory = _markers_dir()
    referenced: set[str] = set()
    for marker in directory.glob("*.json"):
        try:
            if marker.is_symlink() or not marker.is_file() or marker.stat().st_size > 4096:
                raise ValueError("not a bounded regular file")
            data = json.loads(marker.read_text())
        except (OSError, ValueError):
            _log.warning("Unreadable import marker %s; expectation snapshots preserved", marker)
            return
        snapshot = data.get("expected_snapshot") if isinstance(data, dict) else None
        if isinstance(snapshot, dict) and isinstance(snapshot.get("file"), str):
            referenced.add(snapshot["file"])
    for path in sorted(directory.glob("*.sqlite3")):
        if (path.name in referenced or not re.fullmatch(r"[0-9a-f]{32}\.sqlite3", path.name)
                or path.is_symlink() or not path.is_file()):
            continue
        try:
            path.unlink()
        except OSError:
            _log.exception("Could not remove orphaned expectation snapshot %s", path)
            continue
        _log.warning("Removed orphaned import expectation snapshot %s", path.name)


def canonical(name: str) -> str:
    """The name Weaviate will actually store, so collision checks are honest."""
    return name[:1].upper() + name[1:] if name else name


def _package_key(filename: str) -> str:
    """The package the worker opens, so every spelling of one file is one key."""
    return Path(filename).name


def _claim_package(key: str, filename: str) -> None:
    """Claim the package for this import, or refuse while another import has it.
    Taken under package_retention's lock as well (that lock, then _lock), so an
    expiry sweep or a post-download deletion never removes a package between its
    busy check and the unlink while an import starts (#677)."""
    from services import package_retention
    with package_retention.lock(), _lock:
        if key in _active:
            raise ImportInProgressError(filename)
        _active.add(key)


def _release_package(key: str) -> None:
    with _lock:
        _active.discard(key)


def package_busy(filename: str) -> bool:
    """Whether an import of this package is running (#677: a download is
    refused, and the expiry sweep waits, meanwhile)."""
    with _lock:
        return _package_key(filename) in _active


def _claim_target(job_id: str, target: str, instead_of: str | None = None) -> str:
    """Claim `target` for this import, or refuse while another import holds it.

    `instead_of`, a name this job claimed earlier, is released in the same step:
    a `rename` no longer writes the name it moved away from.
    """
    name = canonical(target)
    with _lock:
        owner = _targets.get(name)
        if owner is not None and owner != job_id:
            raise PackageError(
                "IMPORT_IN_PROGRESS",
                f"Another import into '{name}' is running. Start this import again "
                "once it finishes.",
                {"collection": name})
        if instead_of is not None and _targets.get(canonical(instead_of)) == job_id:
            del _targets[canonical(instead_of)]
        _targets[name] = job_id
    return name


def _release_targets(job_id: str) -> None:
    with _lock:
        for name in [name for name, owner in _targets.items() if owner == job_id]:
            del _targets[name]


def _safe_file(name: str) -> str:
    return re.sub(r"[^a-zA-Z0-9_]", "_", name)


def _rename_target(name: str, id8: str) -> str:
    """Spec §6.4's `rename`, adjusted to a name Weaviate accepts.

    The spec says `<name>-imported-<id8>`; Weaviate rejects hyphens with a 422,
    so the separator is an underscore. A numeric suffix is added only if that
    name is taken too, which happens when the same package is imported twice.
    """
    base = f"{canonical(name)}_imported_{id8}"
    if not wc._collection_exists_sync(base):
        return base
    for n in range(2, 100):
        candidate = f"{base}_{n}"
        if not wc._collection_exists_sync(candidate):
            return candidate
    raise PackageError("COLLECTION_EXISTS",
                       f"Could not find a free name based on '{base}'.")


# ── Validation (spec §6.2) ────────────────────────────────────────────────────

def _check_embedding(manifest: dict) -> None:
    """Check 4. A refusal, not a warning — see spec §6.2."""
    embedding = manifest.get("embedding") or {}
    pkg_model = embedding.get("model")
    pkg_dims = embedding.get("dimensions")
    our_model = settings.embed_model

    if pkg_model != our_model:
        fidelity = manifest.get("fidelity")
        # Nothing re-embeds a refused package, whatever its fidelity (#390).
        remedy = (f"Use an instance running '{pkg_model}', or re-export from one."
                  if fidelity == "with-sources" else
                  "This package is `chunks-only`, so it cannot be re-embedded from "
                  "the original documents. Use an instance running "
                  f"'{pkg_model}', or re-export from one.")
        actual = _probe_dimensions()
        ours = (f"{actual} dimensions" if actual is not None else
                "whose dimension count couldn't be read from Ollama")
        raise PackageError(
            "EMBEDDING_MISMATCH",
            f"The package was embedded with '{pkg_model}' ({pkg_dims} dimensions) "
            f"but this instance uses '{our_model}' ({ours}). Vectors from a different "
            f"model are meaningless here, not merely different, so the import is "
            f"refused. " + remedy,
            {"package_model": pkg_model, "package_dimensions": pkg_dims,
             "instance_model": our_model, "instance_dimensions": actual})

    # Same model name but a different width means one side is not what it claims.
    if pkg_dims is not None:
        actual = _probe_dimensions()
        if actual is not None and actual != pkg_dims:
            raise PackageError(
                "EMBEDDING_MISMATCH",
                f"The package reports {pkg_dims}-dimension vectors from "
                f"'{pkg_model}', but this instance's '{our_model}' produces "
                f"{actual}. The models share a name but not a vector space.",
                {"package_model": pkg_model, "package_dimensions": pkg_dims,
                 "instance_model": our_model, "instance_dimensions": actual})


_probed_dimensions: int | None = None


def _probe_dimensions() -> int | None:
    """Embed a token once to learn this instance's real vector width."""
    global _probed_dimensions
    if _probed_dimensions is None:
        try:
            from services import ollama_client
            vector = asyncio.run(ollama_client.embed("dimension probe"))
            _probed_dimensions = len(vector)
        except Exception as exc:                      # noqa: BLE001
            _log.warning("Could not probe embedding dimensions: %s", exc)
            return None
    return _probed_dimensions


def _ollama_reports(model: str) -> bool | None:
    """Whether Ollama lists the model, matching `name:tag` (tag defaults to latest).

    None means Ollama couldn't be asked. That isn't "absent": saying the model is
    missing would send the user to pull one they may already have.
    """
    from services import ollama_client
    want = ollama_client.tagged(model)
    try:
        return want in asyncio.run(ollama_client.list_models())
    except Exception as exc:                      # noqa: BLE001
        _log.warning("Could not list Ollama models: %s", exc)
        return None


# A model tag split_ref() refuses because the startup sweep would take it for an
# interrupted install's temporary manifest copy (#982); worded on its own (#992).
_TEMP_TAG = ("tag has the shape of an interrupted install's temporary copy "
             "(<tag>.<8 characters>.partial)")


def _ensure_models(pkg: Path, manifest: dict) -> list[str]:
    """Spec §6.3. The embedding model is the one that decides the import.

    Present, bytes intact -> skip; an existing model is assumed deliberate.
    Present, bytes differ -> MODEL_INTEGRITY_FAILED (embedding) or a note (LLM).
    Absent, bundled       -> install, then verify Ollama actually reports it.
    Absent, unbundled     -> EMBEDDING_MODEL_MISSING.
    Namespaced name       -> ask Ollama; it can't be checked or installed here.
    Temporary-copy tag    -> the same, worded as such: use another tag (#992).
    The LLM is this instance's answer model; the build model is neither checked
    nor installed (#671).
    """
    if settings.rag_external_ollama:
        return _ensure_models_external(pkg, manifest)
    notes: list[str] = []
    if not model_bundle.store_available():
        # Nothing can be installed or checked; say so rather than guess.
        notes.append("the Ollama model store is not mounted, so models were not checked")
        return notes

    embed_model = settings.embed_model
    # Only the answer model: a query needs it; the build model is recorded in
    # the manifest for information and never checked or installed (#671).
    llm_model = settings.answer_model
    # `name:tag`; a folder counts only for the tag it holds (#487).
    bundled = model_bundle.bundled_models(pkg, manifest)

    for model, required in ((embed_model, True), (llm_model, False)):
        if not model_bundle.supports_name(model):
            # `user/model` and the like have no path in the store layout that
            # bundles use. Refusing every import over the name would block
            # packages that don't bundle models at all, so defer to Ollama.
            temp = model_bundle.has_temporary_copy_tag(model)
            reported = _ollama_reports(model)
            if reported:
                if temp:
                    notes.append(f"model '{model}' reported by Ollama; its {_TEMP_TAG}, "
                                 "so its files weren't checked: use another tag for it")
                    continue
                notes.append(f"model '{model}' reported by Ollama; a namespaced "
                             "model's files can't be checked, so they weren't")
                continue
            if reported is None:
                if not required:
                    if temp:
                        notes.append(f"model '{model}' wasn't checked: Ollama couldn't be "
                                     f"reached to confirm it is there; its {_TEMP_TAG}: "
                                     "use another tag for it")
                        continue
                    notes.append(f"model '{model}' wasn't checked: Ollama couldn't be "
                                 "reached to confirm it is there")
                    continue
                if temp:
                    raise PackageError(
                        "IMPORT_FAILED",
                        f"Couldn't reach Ollama to confirm the embedding model '{model}' is "
                        f"there. Its {_TEMP_TAG}: use another tag for it. Check that the "
                        f"ollama service is running, then import again.",
                        {"model": model})
                raise PackageError(
                    "IMPORT_FAILED",
                    f"Couldn't reach Ollama to confirm the embedding model '{model}' is "
                    f"there. A namespaced model can only be checked through Ollama. "
                    f"Check that the ollama service is running, then import again.",
                    {"model": model})
            if not required and temp:
                notes.append(f"model '{model}' is absent; its {_TEMP_TAG}, which can't be "
                             "installed from a package: use another tag for it before querying")
                continue
            if not required:
                notes.append(f"model '{model}' is absent; a namespaced model can't be "
                             "installed from a package, so pull it before querying")
                continue
            pkg_model = (manifest.get("embedding") or {}).get("model")
            if temp:
                raise PackageError(
                    "EMBEDDING_MODEL_MISSING",
                    f"This instance does not have the embedding model '{model}'. Its "
                    f"{_TEMP_TAG}, which can't be installed from a package. Use another "
                    f"tag for it.",
                    {"model": model, "package_model": pkg_model, "bundled": bundled})
            raise PackageError(
                "EMBEDDING_MODEL_MISSING",
                f"This instance does not have the embedding model '{model}'. It is "
                f"a namespaced model, which can't be installed from a package. Pull "
                f"it with `docker compose exec ollama ollama pull {model}`.",
                {"model": model, "package_model": pkg_model, "bundled": bundled})

        name = model_bundle.split_ref(model)[0]
        ref = model_bundle.model_ref(model)  # name:tag in every message (#487, #498)
        state = model_bundle.installed_state(model)
        if state == "present":
            notes.append(f"model '{ref}' already present; left untouched")
            continue
        if state == "corrupt":
            # Installing over it could break other models that share the
            # blobs, so restoring it stays an owner action (§6.3).
            if not required:
                notes.append(f"model '{ref}' is installed but its files don't match "
                             "their checksums; restore or re-pull it before querying")
                continue
            raise PackageError(
                "MODEL_INTEGRITY_FAILED",
                f"The embedding model '{ref}' is installed, but its files don't "
                f"match their checksums. Restore it, or re-pull it with "
                f"`docker compose exec ollama ollama pull {ref}`, then import again.",
                {"model": name})
        if ref not in bundled:
            if not required:
                notes.append(f"model '{ref}' is absent and not bundled; "
                             "queries will fail until it is pulled")
                continue
            pkg_model = (manifest.get("embedding") or {}).get("model")
            raise PackageError(
                "EMBEDDING_MODEL_MISSING",
                f"This instance does not have the embedding model '{ref}' and the "
                f"package does not bundle it. The vectors in this package were "
                f"produced by '{pkg_model}', so nothing can embed a query against "
                f"them. Pull it with `docker compose exec ollama ollama pull {ref}`, "
                f"or import a package exported with include_models=true.",
                {"model": name, "package_model": pkg_model, "bundled": bundled})
        try:
            model_bundle.install_model(pkg, model, manifest)
        except (OSError, ValueError) as exc:
            raise PackageError(
                "EMBEDDING_MODEL_MISSING" if required else "IMPORT_FAILED",
                f"Could not install bundled model '{ref}': {exc}",
                {"model": name}) from exc
        # Spec §6.3: confirm through Ollama itself, not the files just written (#390).
        reported = _ollama_reports(model)
        if reported is None:
            raise PackageError(
                "IMPORT_FAILED",
                f"Installed '{ref}' from the package but couldn't reach Ollama to "
                f"confirm it is there. Check that the ollama service is running, "
                f"then import again.",
                {"model": name})
        if not reported:
            raise PackageError(
                "EMBEDDING_MODEL_MISSING" if required else "IMPORT_FAILED",
                f"Installed '{ref}' from the package but Ollama does not report it.",
                {"model": name})
        notes.append(f"model '{ref}' installed from the package")
    return notes


def _ensure_models_external(pkg: Path, manifest: dict) -> list[str]:
    """Spec §6.3 with an external Ollama (#673): check, never install.

    The models are asked of the external Ollama (`/api/tags`, tag-exact); no
    model store is read or written, and models a package bundles are left in it.
    The embedding model decides the import; the answer model is a note.
    """
    from services import ollama_client
    notes: list[str] = []
    try:
        bundled = model_bundle.bundled_models(pkg, manifest)
    except OSError:
        bundled = []
    if bundled:
        notes.append("the package bundles models; with an external Ollama they are not installed")
    embed_ref = ollama_client.tagged(settings.embed_model)
    reported = _ollama_reports(settings.embed_model)
    if reported is None:
        raise PackageError(
            "IMPORT_FAILED",
            f"Couldn't reach the external Ollama to confirm the embedding model "
            f"'{embed_ref}' is there. Run scripts/check-external-ollama.sh, then import again.",
            {"model": embed_ref})
    if not reported:
        pkg_model = (manifest.get("embedding") or {}).get("model")
        raise PackageError(
            "EMBEDDING_MODEL_MISSING",
            f"This instance uses an external Ollama, which does not have the embedding "
            f"model '{embed_ref}'. On the Ollama host, run `ollama pull {embed_ref}`, "
            f"then import again.",
            {"model": embed_ref, "package_model": pkg_model, "bundled": bundled})
    notes.append(f"model '{embed_ref}' reported by the external Ollama")
    if settings.hosted_answers:
        notes.append(f"the Anthropic API ({settings.anthropic_model}) answers questions here, so "
                     "no local answer model was checked")
        return notes
    answer_ref = ollama_client.tagged(settings.answer_model)
    answer = _ollama_reports(settings.answer_model)
    if answer is None:
        notes.append(f"model '{answer_ref}' wasn't checked: the external Ollama couldn't "
                     "be reached to confirm it is there")
    elif answer:
        notes.append(f"model '{answer_ref}' reported by the external Ollama")
    else:
        notes.append(f"model '{answer_ref}' is absent from the external Ollama; pull it "
                     f"there with `ollama pull {answer_ref}` before querying")
    return notes


# ── Building ──────────────────────────────────────────────────────────────────

def _create_from_package(name: str, pkg: Path, instance: str | None = None) -> None:
    cfg_path = pkg / "collection.json"
    cfg = json.loads(cfg_path.read_text()) if cfg_path.is_file() else {}
    wc._create_collection_sync(
        name,
        cfg.get("index_type", "hnsw"),
        cfg.get("distance_metric", "cosine"),
        cfg.get("hnsw_config") or {},
        preserve_hnsw=True,
        description=_instance_description(instance) if instance else None,
    )


def _added_dates(pkg: Path, manifest: dict) -> tuple[dict[str, str], str | None]:
    """The package's valid added dates by source_file (#1108), and a note on what
    couldn't be used. A bad date never refuses the import: its chunks have none."""
    name = packager.ADDED_DATES
    if name not in manifest.get("files", {}):
        return {}, None
    path = pkg / name
    if path.stat().st_size > packager.ADDED_DATES_MAX_BYTES:
        return {}, (f"the package's added dates were left out: {name} is over "
                    f"{packager.ADDED_DATES_MAX_BYTES:,} bytes")
    try:
        stored = json.loads(path.read_bytes())
    except (ValueError, RecursionError):
        stored = None
    if not isinstance(stored, dict):
        return {}, f"the package's added dates were left out: {name} is not a JSON object"
    dates = {}
    for source_file, value in stored.items():
        try:
            dates[source_file] = origins.check_added(value)
        except ValueError:
            pass
    dropped = len(stored) - len(dates)
    return dates, f"{dropped} added date(s) in {name} are not valid and were left out" if dropped else None


def _package_records(pkg: Path, manifest: dict):
    dates, _ = _added_dates(pkg, manifest)
    expected_dims = (manifest.get("embedding") or {}).get("dimensions")
    for record in packager.iter_chunks_file(pkg):
        try:
            uuid.UUID(record["id"])
            if not isinstance(record["properties"], dict):
                raise ValueError("Chunk properties must be an object")
        except (ValueError, KeyError, TypeError, AttributeError) as exc:
            raise PackageError("PACKAGE_CORRUPT", f"Invalid chunk identity or properties: {exc}",
                               {"file": "chunks.jsonl"}) from exc
        vector = record.get("vector")
        if not batch_write._valid_vector(vector):
            raise PackageError("PACKAGE_CORRUPT", f"Chunk {record.get('id')} has no valid vector.")
        if expected_dims and len(vector) != expected_dims:
            raise PackageError("PACKAGE_CORRUPT", f"Chunk {record.get('id')} has the wrong vector width.")
        # The added date comes from added_dates.json only (#1108).
        properties = record["properties"]
        properties.pop("added_at", None)
        source_file = properties.get("source_file")
        if isinstance(source_file, str) and source_file in dates:
            properties["added_at"] = dates[source_file]
        yield record


def _insert_chunks(name: str, pkg: Path, manifest: dict, progress) -> int:
    """Insert every chunk with its original uuid and vector.

    The uuid is preserved deliberately: gold-standard sessions reference chunks
    by id, and that is the reason sessions are exportable at all.
    """
    client = wc.get_client()
    col = client.collections.get(name)
    try:
        written = batch_write.insert(col, lambda: _package_records(pkg, manifest),
                                     expected_count=manifest["collection"]["chunk_count"])
    except (ValueError, KeyError, TypeError) as exc:
        raise PackageError("PACKAGE_CORRUPT", str(exc), {"file": "chunks.jsonl"}) from exc
    if progress:
        progress(written)
    return written


@telemetry.traced("rag.validate")
def _validate_package_sources(pkg: Path, manifest: dict) -> None:
    """Check source identities after verify_digests, before any live mutation."""
    _check_chunk_sources(pkg, _validated_source_digests(pkg, manifest))


def _validated_source_digests(pkg: Path, manifest: dict) -> set[str]:
    """The digests of the package's validated source index; empty without one."""
    source_dir = pkg / "sources"
    if not source_dir.exists():
        if manifest.get("fidelity") == "with-sources":
            raise PackageError("PACKAGE_CORRUPT", "Retained sources are missing.",
                               {"file": "sources/index.json"})
        return set()
    index_path = source_dir / sources.INDEX_NAME
    try:
        if source_dir.is_symlink() or not source_dir.is_dir():
            raise ValueError("Retained source directory is not a regular directory")
        if (not index_path.exists() and not index_path.is_symlink()
                and manifest.get("fidelity") != "with-sources"):
            return set()
        if index_path.is_symlink() or not index_path.is_file():
            raise ValueError("Retained source index is missing or is not a regular file")
        index = sources.validate_index(json.loads(index_path.read_text()))
        for digest in index["documents"]:
            blob = source_dir / digest
            if blob.is_symlink() or not blob.is_file():
                raise ValueError("Retained source blob is missing or is not a regular file")
            # Check 3 already hashed listed files in this private extraction.
            # Match that verified digest to the content-addressed filename;
            # manifest omissions still need their own identity hash.
            files = manifest.get("files", {})
            rel = f"sources/{digest}"
            actual = files[rel] if rel in files else "sha256:" + packager.sha256_file(blob)
            if actual != f"sha256:{digest}":
                raise ValueError("Retained source blob does not match its identity")
    except (OSError, ValueError, TypeError) as exc:
        raise PackageError("PACKAGE_CORRUPT", "Invalid retained source metadata.",
                           {"file": "sources/index.json"}) from exc
    return set(index["documents"])


def _check_chunk_sources(pkg: Path, digests: set[str]) -> None:
    """Every chunk's source_sha256 is null or names a blob in `digests` (#509).

    A package whose chunks name a source it doesn't carry mixes two points in
    time, or was made by an older export that skipped a missing blob; it is
    refused before any live mutation. Other record defects are left to the
    chunk checks at insert.
    """
    path = pkg / "chunks.jsonl"
    if not path.is_file():
        return
    with path.open("r", encoding="utf-8") as fh:
        for number, line in enumerate(fh, 1):
            line = line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except ValueError as exc:
                raise PackageError("PACKAGE_CORRUPT",
                                   f"chunks.jsonl line {number} is not valid JSON.",
                                   {"file": "chunks.jsonl", "line": number}) from exc
            if not isinstance(record, dict):
                continue
            digest = record.get("source_sha256")
            if digest is not None and (not isinstance(digest, str) or digest not in digests):
                raise PackageError(
                    "PACKAGE_CORRUPT",
                    f"chunks.jsonl line {number} names a retained source that is not in "
                    "the package. Export the collection again to get a consistent package.",
                    {"file": "chunks.jsonl", "line": number})


def _read_goldstandard_sessions(pkg: Path, original: str) -> list[dict]:
    """Preflight every evaluation sidecar before touching live state.

    A valid archive and matching digests prove neither metadata validity nor
    safe persistence destinations. Retain these parsed snapshots so restoration
    cannot discover an invalid later session after a replacement has begun.
    """
    gold = pkg / "goldstandard"
    if not gold.exists():
        return []
    if not gold.is_dir():
        raise PackageError("PACKAGE_CORRUPT", "goldstandard must be a directory.",
                           {"file": "goldstandard"})
    sessions: list[dict] = []
    identities: set[str] = set()
    for path in sorted(gold.glob("*.json")):
        try:
            if path.is_symlink() or not path.is_file():
                raise ValueError("Evaluation session must be a regular file.")
            data = json.loads(path.read_text())
            # Source IDs must use the generated grammar. An occupied one is
            # kept as provenance at restore, so only the guarded root is
            # checked here, not the source ID's own file.
            goldstandard.validate_session(data)
            if canonical(data["collection"]) != canonical(original):
                raise ValueError("Evaluation session belongs to a different collection.")
            if data["session_id"] in identities:
                raise ValueError("Duplicate evaluation session identity.")
            goldstandard._session_storage_root()
        except (OSError, ValueError, RuntimeError) as exc:
            raise PackageError(
                "PACKAGE_CORRUPT", "Invalid evaluation session metadata.",
                {"file": f"goldstandard/{path.name}"}) from exc
        identities.add(data["session_id"])
        sessions.append(data)
    return sessions


def _read_retrieval_config(pkg: Path, original: str,
                           notes: list[str] | None = None) -> dict | None:
    """Validate once before live mutation; restore this normalized snapshot.

    A legacy ef (an integer outside the save bounds, from before PR #108) is
    cleared to null, and `notes` records it for the completed job.
    """
    path = pkg / "retrieval_config.json"
    if not path.exists():
        return None
    try:
        if path.is_symlink() or not path.is_file():
            raise ValueError("Retrieval settings must be a regular file")
        validated, cleared = retrieval_config.normalize(json.loads(path.read_text()), original)
    except (OSError, ValueError) as exc:
        raise PackageError("PACKAGE_CORRUPT", "Invalid retrieval settings.",
                           {"file": "retrieval_config.json"}) from exc
    if cleared is not None and notes is not None:
        notes.append(f"the package's retrieval setting ef={cleared} is outside "
                     f"{SEARCH_EF_MIN}-{SEARCH_EF_MAX} and was restored as null; "
                     "ef is no longer used.")
    return validated


def _read_ingest_config(pkg: Path, original: str) -> dict | None:
    """Validate once before live mutation; restore this normalized snapshot (#510).

    Unusable settings would import and then break the collection's Chunking
    Configuration page, so they refuse the import like retrieval settings do.
    """
    path = pkg / "ingest_config.json"
    if not path.exists():
        return None
    try:
        if path.is_symlink() or not path.is_file():
            raise ValueError("Ingest settings must be a regular file")
        return ingest_config.validate(json.loads(path.read_text()), original)
    except (OSError, ValueError) as exc:
        raise PackageError("PACKAGE_CORRUPT", "Invalid ingest settings.",
                           {"file": "ingest_config.json"}) from exc


def _read_answer_config(pkg: Path, collection: str) -> dict | None:
    """The package's answer settings (#1106) bound to `collection`, or None.

    Checked before any live mutation like the others: settings that can't be
    used refuse the import, since the collection would answer without its rules.
    """
    path = pkg / "answer_config.json"
    if not os.path.lexists(path):
        return None
    try:
        if path.is_symlink() or not path.is_file():
            raise ValueError("Answer settings must be a regular file")
        return answer_config.validate(json.loads(path.read_text(encoding="utf-8")), collection)
    except (OSError, ValueError, RecursionError):
        # No cause: it could repeat the settings' text.
        raise PackageError("PACKAGE_CORRUPT", "Invalid answer settings.",
                           {"file": "answer_config.json"}) from None


def _restore_sidecars(target: str, pkg: Path, original: str,
                      validated_sessions: list[dict],
                      restored_sessions: list[dict] | None = None,
                      validated_retrieval: dict | None = None,
                      validated_ingest: dict | None = None) -> list[str]:
    """Sources, configs and gold-standard sessions. Returns notes for the job."""
    notes: list[str] = []

    sources.restore_package(pkg, target)

    if validated_ingest is not None:
        # The preflight snapshot, never the package file read again (#510).
        ingest_config.save({**validated_ingest, "collection": target})

    if validated_retrieval is not None:
        data = {**validated_retrieval, "collection": target}
        try:
            retrieval_config.save(data)
        except Exception as exc:                      # noqa: BLE001
            notes.append(f"retrieval settings could not be restored: {exc}")

    if validated_sessions:
        restored = 0
        for session in validated_sessions:
            data = dict(session)
            # The session points at the collection by name; after a rename that
            # name is different, and a session pointing at nothing is worse than
            # no session.
            data["collection"] = target
            # A restored session is valid again for this collection, so any
            # orphan flag from the collection it replaced no longer applies.
            data.pop("orphaned", None)
            data.pop("orphaned_reason", None)
            data.pop("orphaned_at", None)
            # A package can carry any value here, and a write failure on the
            # source system says nothing about this one's storage.
            data.pop("persistence_error", None)
            # Write through the service: a direct file write leaves the
            # in-memory cache holding the old version, which the next flagging
            # pass would write straight back over this one.
            saved = goldstandard.store_imported_session(data, original)
            mapping = {"source_session_id": session["session_id"],
                       "session_id": saved["session_id"], "collection": target}
            if restored_sessions is not None:
                restored_sessions.append(mapping)
            notes.append(f"evaluation session '{mapping['source_session_id']}' "
                         f"restored as local '{mapping['session_id']}' for '{target}'")
            restored += 1
        if restored:
            notes.append(f"{restored} gold-standard session(s) restored")
            if target != original:
                notes.append(f"their collection was rewritten from '{original}' to '{target}'")
    return notes


@telemetry.traced("rag.rebuild")
@collection_writes.serialized("target")
def _build(target: str, pkg: Path, manifest: dict, progress, instance: str | None = None) -> int:
    """Create and fill `target`. Removes it again if anything fails.

    Its answer settings (#1106) go in before its first chunk, so it never
    answers from its content without them or with an older collection's. They
    are written only once the create succeeded: a create that failed because
    something else made that name first doesn't touch that collection's.
    """
    answers = _read_answer_config(pkg, target)
    _create_from_package(target, pkg, instance)
    try:
        if answers is None:
            answer_config.delete(target)
        else:
            answer_config.save(answers)
        # An imported collection starts with no held passages (#1118).
        held_passages.delete(target)
        return _insert_chunks(target, pkg, manifest, progress)
    except (Exception, asyncio.CancelledError) as original:
        # Spec §6.5: a failure part-way leaves no partial collection, and so does
        # a cancellation (#871).
        try:
            telemetry.call("weaviate.delete", wc.get_client().collections.delete, target)
        except Exception as cleanup:
            if isinstance(original, asyncio.CancelledError):
                # Re-raised as it is: _run finds the target still there and
                # keeps its marker for the startup sweep.
                raise original
            raise PackageError("IMPORT_FAILED", f"{type(original).__name__}: {original}; "
                               f"partial target cleanup failed ({cleanup})",
                               {"collection": target, "cleanup_pending": True}) from original
        try:
            answer_config.delete(target)
        except (OSError, answer_config.InvalidAnswerSettings):
            # The next create or import of the name clears them.
            _log.exception("Could not remove the answer settings of failed import target %r", target)
        raise


def exists_fail_closed(name: str) -> bool:
    """Whether a collection exists; Weaviate failing to answer counts as
    existing, so the access checks below fail closed."""
    try:
        return wc._collection_exists_sync(name)
    except Exception:                                 # noqa: BLE001
        _log.exception("Could not check whether %r exists for a package's access check", name)
        return True


def package_source(original: str) -> str:
    """Whose access a package of `original` follows (#606): the collection
    itself, or for a staging or recovery copy that no longer exists here, the
    nearest collection it was made from that exists here, or the original
    (auth.access.package_source, #792)."""
    return access.package_source(original, exists_fail_closed)


def _refused(owner, source: str) -> bool:
    """True when the package's collection (`package_source`) exists here, is
    restricted, and the job's owner may not use it (#606). For an existing
    staging or recovery copy that means the copy or any collection it was made
    from (access.scope, #788, #792)."""
    names = access.scope(source)
    if owner is None or not any(auth_store.collection_access(n).restricted for n in names):
        return False
    return exists_fail_closed(source) and not all(auth_store.owner_has_access(owner, n) for n in names)


def _start_access(owner, source: str, target: str, operator: bool = False):
    """A collection this import creates (#606): when the package's collection
    (`package_source`) exists here, the new one gets its state, and for a
    staging or recovery copy the narrowest of the copy's and every
    collection's it was made from (#788, #792), so an import can't open what
    any of them restricts; otherwise it starts restricted to the job's owner.
    Written before any data; returns (the state replaced, the state written)
    for auth_store.put_back. A job with no owner (a direct call in tests)
    records nothing and returns None. A load by the operator (`python -m
    loader`, #670) has no owner either: every collection it creates starts
    restricted with no grants (Engineers only, until one opens or grants it),
    and never copies an existing collection's state, a rename or a staging
    copy's package included (maintainer, 2026-11-18)."""
    if operator:
        return auth_store.restrict_to(target, None)
    if owner is None:
        return None
    if source != target and exists_fail_closed(source):
        return auth_store.copy_collection_access(source, target, access.scope(source)[1:])
    return auth_store.restrict_to(target, auth_store.user_id_for(owner))


@telemetry.traced("rag.import")
def _run(job_id: str, filename: str, on_conflict: str, passphrase: str | None = None,
         identity: "age_stream.Identity | None" = None) -> None:
    job = _jobs[job_id]
    job["status"] = "running"
    work = Path(tempfile.mkdtemp(prefix="import-", dir=settings.upload_dir))
    temp_collection: str | None = None
    marked: str | None = None
    # True only while a *successfully built* staging collection is on disk.
    # _build deletes its own collection on failure, so temp_collection being
    # set is not by itself evidence that anything survived to recover.
    staged = False
    ownership: dict | None = None
    new_access = None    # (collection, state replaced, state written) when this job set one (#606)
    built = False        # this job's build of the target finished

    def progress(n: int) -> None:
        job["chunks_written"] = n

    # How the import ended. Published last, once the cleanup is done and the
    # claims are free (#1161); until then the job reads `running`.
    outcome: dict = {}

    try:
        archive = packager.exports_dir() / Path(filename).name
        # checks 1, 2; an identity (#676) only when there is one, so the call is otherwise as before
        pkg, manifest = (packager.open_package(archive, work, passphrase, identity=identity)
                         if identity is not None else packager.open_package(archive, work, passphrase))
        packager.verify_digests(pkg, manifest)                      # check 3
        _validate_package_sources(pkg, manifest)
        _check_embedding(manifest)                                  # check 4

        original = manifest["collection"]["name"]
        # A package of a collection its owner may not use is refused as if it
        # weren't there, before the job names the collection anywhere (#606).
        source = package_source(original) if isinstance(original, str) and original else None
        if source and _refused(job.get("owner"), source):
            job["access_refused"] = True
            raise PackageError("PACKAGE_UNREADABLE",
                               f"No package named '{archive.name}' in the exports directory.")
        id8 = packager.sha256_file(pkg / "manifest.json")[:8]
        job["collection"] = original
        job["fidelity"] = manifest.get("fidelity")

        replace_notes: list[str] = []
        target = canonical(original)
        if not _NAME_OK.match(target):
            raise PackageError("PACKAGE_FORMAT_UNSUPPORTED",
                               f"'{original}' is not a usable collection name.",
                               {"name": original})

        validated_sessions = _read_goldstandard_sessions(pkg, original)
        retrieval_notes: list[str] = []
        validated_retrieval = _read_retrieval_config(pkg, original, retrieval_notes)
        validated_ingest = _read_ingest_config(pkg, original)
        brought_answers = _read_answer_config(pkg, original) is not None    # _build saves them
        _, added_note = _added_dates(pkg, manifest)

        # One import per target, whatever its conflict mode, claimed before any
        # model is installed and before the existence check, so a refused import
        # changes nothing, and held until the job ends (#391, #492).
        _claim_target(job_id, target)

        model_notes = _ensure_models(pkg, manifest)                 # spec §6.3

        # Hold one target guard across conflict check, replacement, and sidecars.
        with (collection_writes.guard(target) if on_conflict == "replace" else nullcontext()):
            # Before the existence check: a target the delete hasn't removed yet
            # would otherwise answer COLLECTION_EXISTS (#324).
            if on_conflict == "abort" and collection_writes.delete_in_progress(target):
                raise PackageError("COLLECTION_DELETING", collection_writes.deleting_message(target),
                                   {"collection": target})
            exists = wc._collection_exists_sync(target)                 # check 5
            if exists and on_conflict == "abort":
                raise PackageError(
                    "COLLECTION_EXISTS",
                    f"A collection named '{target}' already exists. Import with "
                    "on_conflict='rename' to keep both, or 'replace' to overwrite it.",
                    {"collection": target})

            if exists and on_conflict == "rename":
                target = _claim_target(job_id, _rename_target(original, id8), instead_of=target)

            # The target is final: DELETE /collections refuses it from here until
            # this job ends (#40). Replace's own delete of the old target below
            # goes through _delete_collection_sync, which the registry never refuses.
            # A target being deleted refuses the import (#302).
            try:
                collection_writes.register_job(target, "import", job_id)
            except collection_writes.CollectionDeletingError:
                raise PackageError("COLLECTION_DELETING", collection_writes.deleting_message(target),
                                   {"collection": target}) from None

            # A collection this import creates gets its access state before any
            # data is written; a replace keeps the target's (#606).
            if not exists or on_conflict != "replace":
                states = _start_access(job.get("owner"), source or target, target,
                                       operator=job.get("operator") is True)
                if states is not None:
                    before, written = states
                    new_access = (target, written, before)       # put_back's (collection, expected, previous)

            if exists and on_conflict == "replace":
                # Prove the package inserts cleanly before destroying anything.
                ownership = collection_recovery.begin(target, "import", wc.get_client())
                temp_collection = ownership["staging"]
                _build(temp_collection, pkg, manifest, progress)
                job["chunks_written"] = 0
                collection_recovery.retain(ownership, package=pkg)
                staged = True
                # Counted before the delete, because the delete is what orphans them.
                orphaned = len({session["session_id"]
                                for spelling in collection_writes.aliases(target)
                                for session in goldstandard.sessions_for(spelling)})
                wc._delete_collection_sync(target)   # also drops its sources + config
                if orphaned:
                    # Spec §8 rule 4: silently destroying evaluation work is worse
                    # than reporting it, and refusing the import would block a
                    # legitimate operation over data the user may not care about.
                    replace_notes.append(
                        f"{orphaned} gold-standard session(s) from the replaced "
                        "collection were kept; inspect session recovery diagnostics "
                        "if an orphan marker could not be persisted")

            expected = manifest.get("collection", {}).get("chunk_count", -1)
            instance = _mark_started(target, expected, job_id, lambda: _package_records(pkg, manifest))
            marked = target
            written = _build(target, pkg, manifest, progress, instance)
            built = True
            _mark_finished(target)
            marked = None
            job.setdefault("restored_sessions", [])
            notes = model_notes + replace_notes + _restore_sidecars(
                target, pkg, original, validated_sessions, job["restored_sessions"],
                validated_retrieval, validated_ingest) + retrieval_notes
            if brought_answers:
                # Their text is never in a note: it is the owner's (#1158).
                notes.append("the package brought answer settings, which now apply to every answer "
                             f"from '{target}'; check them with GET /api/answer/config/{target}")
            if added_note:
                notes.append(added_note)

            if staged and temp_collection:
                try:
                    collection_recovery.discard(ownership, wc.get_client())
                except Exception:                         # noqa: BLE001
                    _log.exception("Could not remove staging collection %r", temp_collection)
                staged = False

            outcome.update(status="completed", collection=target, original_collection=original,
                           chunks_written=written, renamed=(target != canonical(original)),
                           notes=notes)

    except PackageError as exc:
        telemetry.outcome("error", exc)
        outcome.update(status="failed", error_code=exc.code, error=exc.message,
                       error_detail=exc.detail)
        if staged and temp_collection:
            # The real build failed after the target was deleted. Keeping the
            # staging collection means the data is recoverable, not lost.
            outcome["error"] = (exc.message + f" The imported data is available as "
                                f"'{temp_collection}'.")
            outcome["error_detail"] = {**(exc.detail or {}), "recovered_as": temp_collection,
                                       "sidecar_snapshots": collection_recovery.sidecar_reference(ownership)}
    except Exception as exc:                          # noqa: BLE001
        telemetry.outcome("error", exc)
        _log.exception("Import of %r failed", filename)
        outcome.update(status="failed", error_code="IMPORT_FAILED",
                       error=f"{type(exc).__name__}: {exc}")
        if staged and temp_collection:
            outcome["error"] += f" The imported data is available as '{temp_collection}'."
            outcome["error_detail"] = {"recovered_as": temp_collection,
                                       "sidecar_snapshots": collection_recovery.sidecar_reference(ownership)}
    except asyncio.CancelledError:
        # A cancellation still ends the job (#871), with the code of an
        # unexpected failure. _build removed a partial target; one it could not
        # remove (or that Weaviate can't confirm gone) keeps its marker for the
        # startup sweep. A retained replace copy is reported as on the failure
        # paths. Re-raised so it propagates; `traced` records the outcome.
        detail: dict = {}
        if marked and not built and exists_fail_closed(marked):
            detail.update(collection=marked, cleanup_pending=True)
        error = _CANCELLED
        if staged and temp_collection:
            error += f" The imported data is available as '{temp_collection}'."
            detail.update(recovered_as=temp_collection,
                          sidecar_snapshots=collection_recovery.sidecar_reference(ownership))
        outcome.update(status="failed", error_code="IMPORT_FAILED", error=error,
                       error_detail=detail or None)
        raise
    finally:
        try:
            # A handled failure already removed the partial collection, so the
            # marker has nothing left to describe. Only a hard kill leaves one
            # behind, which is the case the startup sweep exists for.
            if marked and not (outcome.get("error_detail") or {}).get("cleanup_pending"):
                try:
                    _mark_finished(marked)
                except Exception:
                    _log.exception("Could not finish import marker for %r; startup will retry", marked)
            if new_access and not built and outcome.get("status") == "failed":
                # The state this job wrote goes back to what it replaced, unless a
                # create of the same name wrote its own since (#606), but only once
                # the collection is known to be gone: a build whose cleanup failed
                # (cleanup_pending), or a create Weaviate applied but answered with
                # an error, leaves a partial collection, which keeps the
                # restriction (#788). A collection it did build keeps its state.
                if ((outcome.get("error_detail") or {}).get("cleanup_pending")
                        or exists_fail_closed(new_access[0])):
                    _log.warning("Import into %r failed but the collection may still exist; "
                                 "its access state stays", new_access[0])
                else:
                    try:
                        auth_store.put_back(*new_access)
                    except Exception:                         # noqa: BLE001
                        _log.exception("Could not put back the access state of %r after a failed import",
                                       new_access[0])
            if ownership and ownership["state"] == "scratch":
                try:
                    collection_recovery.discard(ownership, wc.get_client())
                except Exception:
                    _log.exception("Could not remove owned scratch collection %r", ownership["staging"])
            shutil.rmtree(work, ignore_errors=True)
        finally:
            # The registration and the claims end before the status turns
            # terminal, so a client that sees the import finish can delete the
            # collection (#40) or import the package again (#1161) at once. They
            # end after the cleanup, so a new import can't race it.
            collection_writes.end_job("import", job_id)
            _release_package(_package_key(filename))
            _release_targets(job_id)
            if outcome:
                job.update(outcome)


def _worker(job_id: str, filename: str, on_conflict: str, passphrase: str | None = None,
            identity: "age_stream.Identity | None" = None) -> None:
    """The import task's worker: runs `_run` unless the task has already settled
    the job, because it ended before this worker could start (#871)."""
    with _lock:
        if job_id in _abandoned:
            _abandoned.discard(job_id)
            return
        _started.add(job_id)
    if identity is not None:
        _run(job_id, filename, on_conflict, None, identity)
    else:
        _run(job_id, filename, on_conflict, passphrase)


def _settle_unstarted(job_id: str, name: str, task: asyncio.Task) -> None:
    """A done callback: settles a job whose task ended before its worker could
    start (#871), freeing the package claim before the status turns terminal,
    so a client that sees it fail can import or download the package again. A
    cancelled task reads the cancelled message; one that ended with another
    error reads that error's type and message, and the warning carries its
    traceback (#932). A worker that started settles its own job."""
    with _lock:
        if job_id in _started:
            _started.discard(job_id)
            return
        _abandoned.add(job_id)
        _active.discard(name)
    # Retrieving the exception keeps asyncio from reporting it again (#932).
    exc = None if task.cancelled() else task.exception()
    if exc is None:
        _log.warning("Import of %r cancelled before it started", name)
    else:
        _log.warning("Import of %r failed before it started", name, exc_info=exc)
    job = _jobs.get(job_id)
    # A small write on the event loop, as ingest's done callback makes (#309).
    if job is not None and job.get("status") not in jobstore.TERMINAL:
        job.update(status="failed", error_code="IMPORT_FAILED",
                   error=_CANCELLED if exc is None else f"{type(exc).__name__}: {exc}")


def package_kind(name: str) -> str | None:
    """`age_stream.header_kind` of a package in ./exports: "passphrase", "key",
    or None when it is missing, not a regular file, or not a header either
    takes. Reads the header only: no scrypt or X25519 work (#676)."""
    try:
        fd = os.open(packager.exports_dir() / Path(name).name,
                     os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except OSError:
        return None
    with os.fdopen(fd, "rb") as fh:
        try:
            if not stat.S_ISREG(os.fstat(fh.fileno()).st_mode):
                return None
        except OSError:
            return None
        return age_stream.header_kind(fh)


async def start_import_job(filename: str, on_conflict: str, passphrase: str | None = None,
                           owner: dict | None = None, *, key: str | None = None) -> str:
    """Register the job and run the import off the event loop.

    An encrypted package is known by its name (`.tar.gz.age`, #27), and whether
    a passphrase or its key file opens it by its age header (#676), so a missing,
    unexpected or invalid secret is refused here, before any job or guard. An
    unreadable header takes either secret, and the job reports why it can't be
    read. The secret reaches the worker as an argument only, never the job record.
    """
    name = _package_key(filename)
    encrypted = age_stream.is_encrypted_name(name)
    if not encrypted and passphrase is not None:
        raise PassphraseError("PASSPHRASE_NOT_EXPECTED",
                              f"'{name}' is not encrypted, so it takes no passphrase. "
                              "Anyone with the file can read it.")
    if not encrypted and key is not None:
        raise PassphraseError("KEY_FILE_NOT_EXPECTED",
                              f"'{name}' is not encrypted, so it takes no key. "
                              "Anyone with the file can read it.")
    identity = None
    if encrypted:
        kind = await asyncio.to_thread(package_kind, name)
        if kind == "key" and key is None:
            raise PassphraseError("KEY_FILE_REQUIRED",
                                  f"'{name}' is encrypted with a key. Send its key file to import it.")
        if kind == "passphrase" and passphrase is None:
            raise PassphraseError("PASSPHRASE_REQUIRED",
                                  f"'{name}' is encrypted with a passphrase. Send its passphrase to import it.")
        if kind is None and passphrase is None and key is None:
            raise PassphraseError("PASSPHRASE_REQUIRED",
                                  f"'{name}' is encrypted. Send its passphrase to import it.")
        if key is not None:
            try:
                identity = age_stream.parse_identity(key)
            except age_stream.AgeError:
                raise PassphraseError("KEY_FILE_INVALID",
                                      "The key isn't the text of an age key file "
                                      "(one AGE-SECRET-KEY-1... line).") from None
            passphrase = None
    encryption = "key" if identity is not None else "passphrase" if passphrase is not None else "none"
    key = None                         # the key's text is not kept past here
    job_id = str(uuid.uuid4())[:8]
    # Off the event loop: the claim waits while a sweep holds the retention lock
    # (#677). A cancellation while it runs still releases it (#794).
    from services import package_retention
    await package_retention.run_claim(lambda: _claim_package(name, filename),
                                      lambda _: _release_package(name))

    # The first write is durable, so it runs off the event loop (#309). A start
    # cancelled meanwhile releases its guard; the store removes the record.
    try:
        await _jobs.create(job_id, {
            "job_id": job_id,
            "status": "queued",
            "filename": filename,
            "on_conflict": on_conflict,
            "collection": None,
            "original_collection": None,
            "chunks_written": 0,
            "fidelity": None,
            "renamed": False,
            "notes": [],
            "restored_sessions": [],
            "error": None,
            "error_code": None,
            "error_detail": None,
            "encrypted": encrypted,
            "encryption": encryption,
            "owner": owner,                     # who started it, for the job lists (#617)
        })
    except BaseException:
        _release_package(name)
        raise
    if identity is not None:
        task = asyncio.create_task(asyncio.to_thread(telemetry.admitted(_worker), job_id, filename,
                                                     on_conflict, None, identity))
    else:
        task = asyncio.create_task(asyncio.to_thread(telemetry.admitted(_worker), job_id, filename,
                                                     on_conflict, passphrase))
    # A task cancelled before its worker starts still ends its job (#871).
    task.add_done_callback(lambda done: _settle_unstarted(job_id, name, done))
    return job_id
