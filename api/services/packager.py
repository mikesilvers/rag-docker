"""The on-disk export package format: naming, digests, manifest, assembly.

Deliberately separate from the export *job* (`exporter.py`): import reuses the
reader here rather than reimplementing it, which is what keeps the two halves
from drifting.

Format reference: RAG_EXPORT_SPECIFICATIONS.md §4.
"""
from __future__ import annotations
from services import telemetry

import errno
import fnmatch
import hashlib
import json
import logging
import os
import re
import shutil
import stat
import tarfile
import tempfile
import threading
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Iterator

from pydantic import ValidationError

from config import settings
from models.schemas import SEARCH_EF_MAX, SEARCH_EF_MIN
from services import age_stream
from services import answer_config
from services import goldstandard
from services import ingest_config
# One copy of the cap text, shared with the ZIP caps (#599).
from services.ingest_pipeline import _limit_text
from services import model_bundle
from services import parts
from services import retrieval_config
from services import sources
from services import weaviate_client as wc

_log = logging.getLogger(__name__)

# The highest format this version reads. A package is written as 1 unless a chunk
# has a source_url, source_date, page, start_seconds or end_seconds (#1108), so a
# version from before them can import it.
PACKAGE_FORMAT = 2
# The chunks' added dates by source_file (#1108). A file of their own, which a
# version from before them ignores, so they don't change the format.
ADDED_DATES = "added_dates.json"
ADDED_DATES_MAX_BYTES = 16 * 1024 * 1024
_TEMPLATE_DIR = Path(__file__).resolve().parent.parent / "templates"

# Files generated *from* the manifest, so they cannot appear in its `files` map:
# the manifest cannot contain its own digest, and `<id8>` is the manifest digest,
# which README.md and retrieve.py both embed. Including them would be circular.
UNDIGESTED = ("manifest.json", "README.md", "retrieve.py")


def exports_dir() -> Path:
    p = Path(settings.exports_dir)
    p.mkdir(parents=True, exist_ok=True)
    return p


# ── Leftovers of a killed job (#377) ─────────────────────────────────────────
# A build removes its staging directory and temporary archive in a `finally`,
# which a hard kill skips: each killed export left them in ./exports for good,
# hidden and root-owned, about 2.3 GB with models. Matched by exact name pattern
# and by kind, never by age; anything else in the folder is left alone.
# Staging is now `{UPLOAD_DIR}/export-*`, swept with the other work directories
# there (#549); `.build-*` is staging left here by earlier versions.
_BUILD_DIR = ".build-*"
# An encrypted export is written as `.<stem>.tar.gz.age.partial` (#27), and a
# key export's key file as `.<stem>.tar.gz.age.key.partial` (#676).
_PARTIAL_ARCHIVES = (".*.tar.gz.partial", ".*.tar.gz.age.partial", ".*.tar.gz.age.key.partial")


def remove_leftover(entry: Path, *, directory: bool = False,
                    regular_file: bool = False) -> int | None:
    """Remove one thing a killed job left behind and return the bytes it held.

    `directory` and `regular_file` say what its name promises. Anything else,
    a symlink included, is kept, and no link is followed: not to check it, size
    it or remove it. None when it was kept or could not be removed (logged).
    """
    try:
        info = entry.lstat()
        if directory and stat.S_ISDIR(info.st_mode):
            size = 0
            for parent, _dirs, files in os.walk(entry):     # does not follow links
                for name in files:
                    found = os.lstat(os.path.join(parent, name))
                    if stat.S_ISREG(found.st_mode):
                        size += found.st_size
            # Removes links inside without following them, and refuses a link.
            shutil.rmtree(entry)
            return size
        if regular_file and stat.S_ISREG(info.st_mode):
            entry.unlink()
            return info.st_size
        return None
    except OSError:
        _log.exception("Could not remove %s", entry)
        return None


def sweep_build_leftovers() -> list[str]:
    """Remove the staging directories and temporary archives of killed exports.

    Startup only, before this process can have an export of its own running.
    A missing exports folder is not created.
    """
    root = Path(settings.exports_dir)
    removed: list[str] = []
    if not root.is_dir():
        return removed
    for entry in sorted(root.iterdir()):
        as_dir = fnmatch.fnmatchcase(entry.name, _BUILD_DIR)
        as_file = any(fnmatch.fnmatchcase(entry.name, p) for p in _PARTIAL_ARCHIVES)
        if not (as_dir or as_file):
            continue
        size = remove_leftover(entry, directory=as_dir, regular_file=as_file)
        if size is not None:
            removed.append(f"{entry.name} ({size // (1024 * 1024)} MB)")
    return removed


# ── Naming (spec §4.1) ────────────────────────────────────────────────────────

def slug(collection: str) -> str:
    """Lossy label for the filename. Never parsed back — see spec §4.1."""
    s = re.sub(r"[^a-z0-9]+", "-", collection.lower()).strip("-")
    return s or "collection"


def timestamp(when: datetime) -> str:
    return when.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def package_stem(collection: str, when: datetime, id8: str) -> str:
    return f"ragpkg-{slug(collection)}-{timestamp(when)}-{id8}"


def _now() -> datetime:
    """The build's clock: the one place it is read, so a test can fix it."""
    return datetime.now(timezone.utc)


# Two exports of one collection with the same content that start in the same
# second have the same plain stem. The second gets `-2` (then `-3`, ...), so
# both packages and both key files are kept (#860, spec §4.1).
MAX_NAME_SUFFIX = 1000
_names_lock = threading.Lock()
# Stems this process has given to an export: never given twice, even once the
# files are downloaded and deleted.
_given: set[str] = set()
_DELIVERED = (".tar.gz", age_stream.ENCRYPTED_SUFFIX, age_stream.ENCRYPTED_SUFFIX + ".key")
# No hard links in the folder: placement checks and renames under the lock.
_NO_LINKS = {errno.EPERM, errno.ENOTSUP, errno.EOPNOTSUPP, errno.EMLINK, errno.ENOSYS, errno.EXDEV}


def _stem_taken(out_dir: Path, stem: str) -> bool:
    """Whether any file of `stem`, or its temporary, is in the folder (a link counts)."""
    return any(os.path.lexists(out_dir / name)
               for suffix in _DELIVERED
               for name in (stem + suffix, f".{stem}{suffix}.partial"))


def reserve_stem(out_dir: Path, collection: str, when: datetime, id8: str) -> str:
    """The package's stem: the plain one when it is free, else the first free
    `-<n>` from 2 (#860). Chosen and reserved under one lock."""
    base = package_stem(collection, when, id8)
    with _names_lock:
        for n in range(1, MAX_NAME_SUFFIX + 1):
            stem = base if n == 1 else f"{base}-{n}"
            if stem not in _given and not _stem_taken(out_dir, stem):
                _given.add(stem)
                return stem
    raise RuntimeError(f"No free package name for {base} up to -{MAX_NAME_SUFFIX}: "
                       "delete old packages from ./exports and export again.")


def _taken(final: Path) -> FileExistsError:
    return FileExistsError(errno.EEXIST, f"{final.name} is already in the exports folder; it was "
                           "left as it is and this export wasn't put in place", str(final))


def _place(tmp: Path, final: Path) -> None:
    """Move `tmp` to `final`, never replacing an existing entry (#860)."""
    try:
        os.link(tmp, final)
    except FileExistsError:
        raise _taken(final) from None
    except OSError as exc:
        if exc.errno not in _NO_LINKS:
            raise
        # Every export chooses and places names under this lock.
        with _names_lock:
            if os.path.lexists(final):
                raise _taken(final) from None
            os.rename(tmp, final)
        return
    try:
        os.unlink(tmp)
    except BaseException:
        final.unlink(missing_ok=True)
        raise


# ── Digests ───────────────────────────────────────────────────────────────────

def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for block in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def _json_default(value: Any) -> Any:
    """Weaviate returns DATE properties as datetime, which json cannot encode."""
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return str(value)


# ── Reading the collection (spec §4.5) ────────────────────────────────────────

def read_chunks(collection: str, documents: dict | None = None,
                shipped: dict | None = None) -> Iterator[dict]:
    """One record per chunk, streamed. Never materialises the collection.

    A 100k-chunk corpus is roughly 880 MB of JSON, so nothing here accumulates.
    `documents` is the collection's whole source index, by digest (None loads
    it), and `shipped` the retained sources the package ships, by digest (None:
    all of `documents`). A chunk links only to a shipped digest, and only when
    its name is listed under that one digest in the whole index (#509, #520).
    """
    client = wc.get_client()
    col = client.collections.get(collection)
    if documents is None:
        documents = sources.load_index(collection)["documents"]
    if shipped is None:
        shipped = documents

    # digests_for_filename() reloads the index on every call, which would be
    # O(chunks x documents). Build the reverse map once.
    by_filename: dict[str, list[str]] = {}
    for digest, entry in documents.items():
        for name in entry.get("filenames", []):
            by_filename.setdefault(name, []).append(digest)

    for obj in telemetry.iterate(col.iterator, include_vector=True):
        vector = obj.vector
        # Verified against the live stack: iterator() yields a dict keyed by
        # vector name, not a bare list. Code written for a list breaks here.
        if isinstance(vector, dict):
            vector = vector.get("default") or next(iter(vector.values()), None)

        # Every chunk has the eight standard properties; a citation property only
        # when it is known (#1108).
        props = {name: value for name, value in (obj.properties or {}).items()
                 if value is not None or name not in wc.CITATION_FIELDS}
        # source_sha256 is a sibling field, not a stored property: spec §4.5
        # keeps the chunk properties unchanged. Resolve it from retention.
        # A part `<name> (part N)` links to its original `<name>` (#621).
        source_file = props.get("source_file")
        listed = parts.resolve(source_file, by_filename) if isinstance(source_file, str) else None
        digests = by_filename.get(listed, []) if listed is not None else []
        yield {
            "id": str(obj.uuid),
            "vector": vector,
            "properties": props,
            # More than one digest means the same filename was ingested with
            # different content. Recording null is honest; picking one is not,
            # even when only one of those blobs is shipped (#520).
            "source_sha256": digests[0] if len(digests) == 1 and digests[0] in shipped else None,
        }


# ── Assembly ──────────────────────────────────────────────────────────────────

class _Builder:
    """Accumulates files and their digests as they are written."""

    def __init__(self, root: Path):
        self.root = root
        self.files: dict[str, str] = {}

    def add(self, rel: str, write: Callable[[Path], None]) -> Path:
        target = self.root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        write(target)
        self.files[rel] = "sha256:" + sha256_file(target)
        return target

    def add_json(self, rel: str, data: Any) -> Path:
        return self.add(rel, lambda p: p.write_text(
            json.dumps(data, indent=2, sort_keys=True, default=_json_default)))

    def discard(self, rels: list[str]) -> None:
        """Remove files already written, and directories that leaves empty."""
        for rel in rels:
            self.files.pop(rel, None)
            target = self.root / rel
            target.unlink(missing_ok=True)
            parent = target.parent
            while parent != self.root:
                try:
                    parent.rmdir()
                except OSError:
                    break
                parent = parent.parent


def _resolve_includes(text: str, depth: int = 0) -> str:
    """Expand `@@INCLUDE:name@@` from templates/partials/<name>.md.

    Partials are the single source the package README and the in-app help page
    both render from (spec §10). Without that, the two drift — this project has
    already found five places where documentation and implementation had.
    """
    if depth > 5:
        raise RuntimeError("template includes nested too deeply")
    def swap(match: re.Match) -> str:
        name = match.group(1)
        path = _TEMPLATE_DIR / "partials" / f"{name}.md"
        if not path.is_file():
            raise RuntimeError(f"no such template partial: {name}")
        return _resolve_includes(path.read_text().rstrip("\n"), depth + 1)
    return re.sub(r"@@INCLUDE:([a-z_0-9]+)@@", swap, text)


def _render(template: str, values: dict[str, str]) -> str:
    text = _resolve_includes((_TEMPLATE_DIR / template).read_text())
    # Substitute only original template tokens. Inserted data can itself contain
    # token-shaped text and must never be interpreted as another substitution.
    def substitute(match):
        key = match.group()[2:-2]
        if key not in values:
            raise RuntimeError(f"{template}: unsubstituted placeholder {match.group()}")
        return str(values[key])
    return re.sub(r"@@[A-Z_0-9]+(?::[a-z_0-9]+)?@@", substitute, text)


def _render_retrieve(collection: str, cfg: dict, metadata: dict) -> str:
    """Only validated, encoded Python literals may cross into script source."""
    cfg = retrieval_config.validate(cfg, collection)
    return _render("retrieve.py.tmpl", {
        "PACKAGE_METADATA": repr(metadata),
        "COLLECTION_NAME": repr(collection),
        "RETRIEVAL_MODE": repr(cfg["retrieval_mode"]),
        "TOP_K": repr(cfg["top_k"]),
        "ALPHA": repr(cfg["alpha"]),
        "RESPONSE_FORMAT": repr(cfg["response_format"]),
    })


def render_help(embed_dimensions: int | str) -> str:
    """The /help/transfer page, from the same partials as a package README.

    Dimensions are passed in rather than assumed: the only honest source is an
    actual embedding call, which the caller makes.
    """
    return _render("help_transfer.md.tmpl", {
        "EMBED_MODEL": settings.embed_model,
        "EMBED_DIMENSIONS": embed_dimensions,
        "LLM_MODEL": settings.answer_model,
    })


def _export_retrieval_settings(collection: str, warnings: list[str]) -> tuple[dict, bool]:
    """The settings to package, and whether they are defaults.

    Runs before any chunk is read, so bad settings fail the export early with
    a next step instead of a raw validation message. A legacy ef is cleared
    with a warning; the saved file itself is left alone.
    """
    try:
        cfg, is_default = retrieval_config.merged(collection)
        cfg, cleared = retrieval_config.normalize(cfg, collection)
    except TypeError as exc:          # merged(): the saved JSON is not an object
        problems, cause = "the settings file is not a JSON object", exc
    except ValidationError as exc:
        problems = "; ".join(f"{'.'.join(map(str, error['loc']))}: {error['msg']}"
                             for error in exc.errors())
        cause = exc
    else:
        if cleared is not None:
            warnings.append(f"saved retrieval setting ef={cleared} is outside "
                            f"{SEARCH_EF_MIN}-{SEARCH_EF_MAX} and was exported as null; ef is "
                            "no longer used. Save this collection's settings on the Retrieval "
                            "page to clear it.")
        return cfg, is_default
    raise ValueError(f"Saved retrieval settings for '{collection}' are invalid: {problems}. "
                     "Open the Retrieval page, save this collection's settings, then "
                     "export again.") from cause


def _ingest_config(collection: str) -> dict | None:
    """The collection's saved chunking settings, checked as import check 4c does, or None.

    Runs before any chunk is read, like the retrieval settings, so a package never
    holds settings its import would refuse (#510, #515). They are packaged as
    validated; chunk sizes from before the #53 bounds are kept as they are. A file
    that can't be read or isn't JSON counts as none, as it does on the API.
    """
    saved = ingest_config.load(collection)
    if saved is None:
        return None
    try:
        return ingest_config.validate(saved, collection)
    except ValidationError as exc:
        problems = "; ".join(
            f"{'.'.join(map(str, error['loc']))}: {error['msg']}" if error["loc"] else error["msg"]
            for error in exc.errors())
        cause = exc
    except ValueError as exc:          # validate(): the saved JSON is not an object
        problems, cause = "the settings file is not a JSON object", exc
    raise ValueError(f"Saved ingest settings for '{collection}' are invalid: {problems}. "
                     "Open the Chunking Configuration page, save this collection's settings, "
                     "then export again.") from cause


def _answer_config(collection: str) -> dict | None:
    """The collection's answer settings (#1106), or None when it has none saved.

    Runs before any chunk is read, like the others. Settings that can't be used
    fail the export: a package without them would answer without its rules.
    """
    try:
        return answer_config.load(collection)
    except answer_config.InvalidAnswerSettings as exc:
        raise ValueError(f"Saved answer settings for '{collection}' are invalid: {exc.problems}. "
                         "Save this collection's answer settings again, then export again.") from None


def _goldstandard_sessions(collection: str) -> list[dict]:
    # Preserve export's detached on-disk snapshots. The cache contains live
    # generation/edit objects, which must not change during JSON serialization.
    # Disk reads still share schema, identity and regular-file validation.
    # Who generated a session and when stay on this install (#617).
    return [{key: value for key, value in session.items() if key not in goldstandard.LOCAL_FIELDS}
            for session in goldstandard._sessions_on_disk()
            if session["collection"] == collection]


def _fidelity_note(fidelity: str) -> str:
    if fidelity == "with-sources":
        return ("The original documents are included, so the collection can be "
                "re-chunked and re-embedded exactly after import.")
    return ("The original documents are not included. This is normal for a "
            "collection built before source retention existed. Import and query "
            "work; re-chunking does not.")


def _encryption_note(encryption: str, filename: str) -> str:
    """The package README's line on how this package opens (#27, #676)."""
    if encryption == "key":
        return (f"This package is encrypted with its own key, in `{filename}.key`, written "
                "beside it when it was exported. Open it with "
                f"`age -d -i {filename}.key {filename}`, or import it with the key file (the "
                "Transfer page, or the key file's text sent as `key`, for example built with "
                f"`jq -n --rawfile key {filename}.key`). Store the key apart from the package: "
                "anyone with both can read it.")
    if encryption == "passphrase":
        return ("This package is encrypted with the passphrase it was exported with; import "
                "it with that passphrase, or open it with `age -d`.")
    return "This package is not encrypted."


def _retrieve_section(has_script: bool, cfg: dict, collection: str) -> str:
    if not has_script:
        return ("`retrieve.py` is **not** included in this package, because the "
                "collection had no saved retrieval settings when it was exported. "
                "A script carrying stock defaults while claiming to carry tuned "
                "ones would be worse than no script. Query the API directly at "
                "`POST /api/query`, or save retrieval settings and export again.")
    usage = _resolve_includes("@@INCLUDE:retrieve_usage@@")
    return (f"`retrieve.py` queries this collection through a running rag-docker "
            f"API, using the settings it was tuned with.\n\n"
            f"{usage}\n\n"
            f"Baked-in defaults for this package: collection `{collection}`, mode "
            f"`{cfg['retrieval_mode']}`, top-k {cfg['top_k']}, alpha {cfg['alpha']}, "
            f"answer style `{cfg['response_format']}`.")


def _add_members(tar: tarfile.TarFile, stage: Path, stem: str) -> None:
    tar.add(stage, arcname=stem, recursive=False)
    tar.add(stage / "manifest.json", arcname=f"{stem}/manifest.json")
    for entry in sorted(os.listdir(stage)):
        if entry != "manifest.json":
            tar.add(stage / entry, arcname=f"{stem}/{entry}")


def _write_archive(stage: Path, stem: str, dest: Path, passphrase: str | None = None,
                   recipient: bytes | None = None) -> None:
    """Archive the staged package as `<stem>/`, with manifest.json first (#383).

    The directory entry, then the manifest, then everything else in the sorted
    order `tar.add(stage, arcname=stem)` gives, so the listing can stop reading
    at the manifest instead of decompressing chunks.jsonl to reach it.

    With a passphrase (#27) or an X25519 recipient (#676) the same tar.gz stream
    goes through the age encryptor on its way to `dest`: no plaintext archive is
    written, and only one 64 KiB chunk is held at a time, so a package of
    several GB streams.
    """
    if passphrase is None and recipient is None:
        with tarfile.open(dest, "w:gz") as tar:
            _add_members(tar, stage, stem)
        return
    with dest.open("wb") as fh:
        encryptor = age_stream.Encryptor(fh, passphrase, recipient=recipient)
        with tarfile.open(fileobj=encryptor, mode="w|gz") as tar:
            _add_members(tar, stage, stem)
        # Writes the final chunk; an exception above skips it, and build()
        # removes the partial file.
        encryptor.close()


@telemetry.traced("rag.package")
def build(
    collection: str,
    include_models: bool = False,
    progress: Callable[[int], None] | None = None,
    passphrase: str | None = None,
    key: bool = False,
) -> dict:
    """Write one package and return a summary. Blocking; run it in a thread.

    Assembly order matters (spec §6.2): content first, digests as we go, then
    the manifest from those digests, then README.md and retrieve.py which embed
    the manifest digest. Manifest last is what makes <id8> derivable.

    With a passphrase the package is written encrypted, as `<stem>.tar.gz.age`
    (#27). The passphrase is used, never stored or logged. With `key` it is
    encrypted to a new X25519 key instead (#676), whose secret goes only to the
    key file `<filename>.key` (0600) beside it.
    """
    if key and passphrase is not None:
        raise ValueError("a package takes a passphrase or a key, not both")
    encryption = "key" if key else "passphrase" if passphrase is not None else "none"
    created = _now()
    created_at = created.strftime("%Y-%m-%dT%H:%M:%SZ")
    out_dir = exports_dir()
    warnings: list[str] = []

    # Staged in UPLOAD_DIR, a volume only the container sees (#549): the package's
    # unencrypted files, originals included and for an encrypted export too,
    # never sit in the host's ./exports. Only the archive goes there, written as
    # `.<filename>.partial` and renamed in place.
    upload = Path(settings.upload_dir)
    upload.mkdir(parents=True, exist_ok=True)
    stage = Path(tempfile.mkdtemp(dir=upload, prefix="export-"))
    tmp_archive: Path | None = None
    tmp_key: Path | None = None
    placed_key: Path | None = None
    try:
        b = _Builder(stage)

        # Settings first: a bad config fails before any chunk is streamed.
        retrieval_cfg, is_default = _export_retrieval_settings(collection, warnings)
        ingest_cfg = _ingest_config(collection)
        answer_cfg = _answer_config(collection)

        collection_cfg = wc._collection_config_sync(collection)
        stored_model = collection_cfg.get("embedding_model")
        if not isinstance(stored_model, str) or not stored_model or stored_model != settings.embed_model:
            raise PackageError(
                "EMBEDDING_MISMATCH",
                f"Collection '{collection}' has embedding model {stored_model!r}, "
                f"but this instance is configured for {settings.embed_model!r}. "
                "Export cannot attribute its stored vectors to the configured model. "
                "Re-embed the collection with the configured model before exporting; "
                "unknown or named-vector configurations are not supported.",
                {"collection": collection, "stored_model": stored_model,
                 "configured_model": settings.embed_model})

        # The source index is read once, before the chunk stream, and both the
        # chunk links and sources/ come from it (#509). The exporter holds the
        # writer guard, so no guarded writer changes it meanwhile. A blob missing
        # on disk is not shipped, and chunks naming it get a null source_sha256.
        # The links are resolved against the whole index, so a name listed under
        # more than one digest links nowhere, even when only one blob is on disk (#520).
        index = sources.load_index(collection)
        shipped = {}
        for digest, entry in index["documents"].items():
            blob = sources.blob_path(collection, digest)
            if not blob.exists():
                warnings.append(f"retained source {digest[:12]} is missing on disk")
                continue
            shipped[digest] = entry

        # 1. chunks.jsonl — streamed, one line at a time.
        chunk_count = 0
        dimensions: int | None = None
        first_props: dict | None = None
        unresolved = 0
        package_format = 1
        added_dates: dict[str, str | None] = {}
        differing: set[str] = set()

        def write_chunks(path: Path) -> None:
            nonlocal chunk_count, dimensions, first_props, unresolved, package_format
            with path.open("w", encoding="utf-8") as fh:
                for record in read_chunks(collection, index["documents"], shipped):
                    if dimensions is None and record["vector"]:
                        dimensions = len(record["vector"])
                    if first_props is None:
                        first_props = record["properties"]
                    added_at = record["properties"].pop("added_at", None)
                    name = record["properties"].get("source_file")
                    if isinstance(name, str) and added_dates.setdefault(name, added_at) != added_at:
                        differing.add(name)
                    if not record["properties"].keys().isdisjoint(wc.CITATION_FIELDS):
                        package_format = 2
                    if record["source_sha256"] is None:
                        unresolved += 1
                    fh.write(json.dumps(record, sort_keys=True, default=_json_default))
                    fh.write("\n")
                    chunk_count += 1
                    if progress and chunk_count % 500 == 0:
                        progress(chunk_count)

        b.add("chunks.jsonl", write_chunks)
        if progress:
            progress(chunk_count)

        # 1b. the added date of each name whose chunks all have the same one
        dates = {name: added_at for name, added_at in added_dates.items()
                 if added_at is not None and name not in differing}
        if differing:
            warnings.append(f"{len(differing)} document name(s) have chunks with different added "
                            "dates, or some without one; the package has no added date for them")
        if dates and b.add_json(ADDED_DATES, dates).stat().st_size > ADDED_DATES_MAX_BYTES:
            b.discard([ADDED_DATES])
            warnings.append(f"the added dates are over {ADDED_DATES_MAX_BYTES:,} bytes; "
                            "the package was built without them")

        # 2. collection.json
        b.add_json("collection.json", collection_cfg)

        # 3. configs, checked before the chunks were read
        if ingest_cfg is not None:
            b.add_json("ingest_config.json", ingest_cfg)
        if answer_cfg is not None:
            b.add_json("answer_config.json", answer_cfg)

        has_saved_retrieval = not is_default
        b.add_json("retrieval_config.json", retrieval_cfg)

        # 4. gold standard sessions
        for session in _goldstandard_sessions(collection):
            b.add_json(f"goldstandard/{session['session_id']}.json", session)

        # 5. sources, when they exist, from the index read before the chunks
        fidelity = "with-sources" if shipped else "chunks-only"
        source_document_count = len(shipped)
        if fidelity == "with-sources":
            b.add_json("sources/index.json", {**index, "documents": shipped})
            for digest in shipped:
                blob = sources.blob_path(collection, digest)
                b.add(f"sources/{digest}", lambda p, s=blob: shutil.copyfile(s, p))

        # 5b. bundled models, resolved through each model's manifest
        bundled: list[str] = []
        if include_models:
            # Models are compared by name and tag, so `x` and `x:latest` are one
            # model, copied once (#494). Each copy then has its own
            # models/<name>/<tag>/ folder (#487), so removing a failed copy
            # never removes another model's files.
            wanted: dict[str, str] = {}
            # Only the answer model: an imported collection is queried, never
            # prepared, so the build model stays behind (#671).
            for model in (settings.embed_model, settings.answer_model):
                try:
                    key = model_bundle.model_ref(model)
                except ValueError:
                    key = model  # no path in the store; export_model refuses it below
                wanted.setdefault(key, model)
            if not model_bundle.store_available():
                warnings.append(
                    "models were requested but the Ollama model store is not mounted; "
                    "the package was built without them")
            else:
                for model in wanted.values():
                    attempted: list[str] = []
                    try:
                        for rel, source in model_bundle.export_model(model, stage):
                            attempted.append(rel)
                            b.add(rel, lambda p, s=source: shutil.copyfile(s, p))
                    except (OSError, ValueError) as exc:
                        # Import treats a model whose manifest.json is in the
                        # package as bundled, so leave no part of it behind (#449).
                        b.discard(attempted)
                        warnings.append(f"model '{model}' could not be bundled: {exc}")
                    else:
                        bundled.append(model_bundle.model_ref(model))
        models_bundled = bool(bundled)

        if unresolved:
            warnings.append(
                f"{unresolved} chunk(s) could not be linked to a single source "
                "document; their source_sha256 is null"
            )

        # 6. manifest — written from the digests collected above
        chunking = None
        if ingest_cfg:
            chunking = {
                "strategy": ingest_cfg.get("chunking_strategy"),
                "chunk_size": ingest_cfg.get("chunk_size"),
                "chunk_overlap": ingest_cfg.get("chunk_overlap"),
            }
        elif first_props:
            # No saved config: report what the chunks themselves say.
            chunking = {
                "strategy": first_props.get("chunk_strategy"),
                "chunk_size": first_props.get("chunk_size"),
                "chunk_overlap": first_props.get("chunk_overlap"),
            }

        manifest = {
            "package_format": package_format,
            "created_at": created_at,
            "produced_by": {
                "platform": "rag-docker",
                "weaviate": str(wc._meta_sync().get("version", "unknown")),
            },
            "collection": {
                "name": collection,
                "chunk_count": chunk_count,
                "source_document_count": source_document_count,
            },
            "embedding": {
                "model": settings.embed_model,
                "dimensions": dimensions,
            },
            # `llm` is the answer model, kept for older readers (#671).
            "llm": {"model": settings.answer_model},
            "answer_llm": {"model": settings.answer_model},
            "build_llm": {"model": settings.build_model},
            "chunking": chunking,
            "fidelity": fidelity,
            # What the package actually carries, not what was asked for: a
            # request that could not be honoured is recorded in `warnings`.
            "models_bundled": models_bundled,
            # Only the models whose files were all added; a model that failed
            # is recorded in `warnings` instead.
            "bundled_models": sorted(set(bundled)),
            # False means the collection had no saved retrieval settings, so a
            # script would have carried stock defaults while implying tuned ones.
            "retrieve_script": has_saved_retrieval,
            "files": dict(sorted(b.files.items())),
            "warnings": warnings,
        }
        manifest_path = stage / "manifest.json"
        manifest_path.write_text(json.dumps(manifest, indent=2, sort_keys=True))
        id8 = sha256_file(manifest_path)[:8]

        # 7. the generated pair, which embed <id8>
        # A name no other export has, never replacing a file (#860).
        stem = reserve_stem(out_dir, collection, created, id8)
        # The README and retrieve.py name the file as delivered (#27).
        filename = f"{stem}{age_stream.ENCRYPTED_SUFFIX if encryption != 'none' else '.tar.gz'}"

        if has_saved_retrieval:
            (stage / "retrieve.py").write_text(_render_retrieve(collection, retrieval_cfg, {
                "package_filename": filename,
                "id8": id8,
                "created_at": created_at,
                "embed_model": settings.embed_model,
                "embed_dimensions": dimensions,
            }))
            (stage / "retrieve.py").chmod(0o755)

        (stage / "README.md").write_text(_render("package_readme.md.tmpl", {
            "COLLECTION_NAME": collection,
            "CHUNK_COUNT": chunk_count,
            "SOURCE_DOCUMENT_COUNT": source_document_count,
            "FIDELITY": fidelity,
            "FIDELITY_NOTE": _fidelity_note(fidelity),
            "EMBED_MODEL": settings.embed_model,
            "EMBED_DIMENSIONS": dimensions if dimensions is not None else "unknown",
            "CREATED_AT": created_at,
            "ID8": id8,
            "PACKAGE_FILENAME": filename,
            "IMPORT_SECRET": {"passphrase": ', "passphrase": "<the passphrase>"',
                              "key": ', "key": "<the key file\'s text>"'}.get(encryption, ""),
            "ENCRYPTION_NOTE": _encryption_note(encryption, filename),
            "RETRIEVE_SECTION": _retrieve_section(has_saved_retrieval, retrieval_cfg, collection),
        }))

        # 8. archive under a temporary name, then rename, so a partial file is
        #    never mistaken for a package.
        tmp_archive = out_dir / f".{filename}.partial"
        identity = age_stream.generate_identity() if encryption == "key" else None
        _write_archive(stage, stem, tmp_archive, passphrase,
                       identity.public_bytes if identity is not None else None)
        key_filename = None
        if identity is not None:
            # The key file first, 0600 from its creation (#676); the package is
            # put in place only once its key is. Neither replaces a file (#860):
            # `placed_key` is set only once this build has placed it.
            key_filename = filename + ".key"
            tmp_key = out_dir / f".{key_filename}.partial"
            _write_key_file(tmp_key, age_stream.identity_file(identity, created, filename))
            identity = None
            _place(tmp_key, out_dir / key_filename)
            placed_key = out_dir / key_filename
            tmp_key = None
        final = out_dir / filename
        _place(tmp_archive, final)
        tmp_archive = None
        placed_key = None

        return {
            "filename": filename,
            "size_bytes": final.stat().st_size,
            "chunk_count": chunk_count,
            "source_document_count": source_document_count,
            "fidelity": fidelity,
            "models_bundled": models_bundled,
            "retrieve_script": has_saved_retrieval,
            "id8": id8,
            "encrypted": encryption != "none",
            "encryption": encryption,
            "key_filename": key_filename,
            "warnings": warnings,
        }
    finally:
        shutil.rmtree(stage, ignore_errors=True)
        # A failed build leaves neither the package nor its key (#676).
        for leftover in (tmp_archive, tmp_key, placed_key):
            if leftover is not None:
                leftover.unlink(missing_ok=True)


def _write_key_file(path: Path, text: str) -> None:
    """Create `path` with mode 0600 (the umask can only narrow it), never
    following a link and never over an existing file, and write `text` (#676)."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    with os.fdopen(fd, "w", encoding="ascii") as fh:
        fh.write(text)
        fh.flush()
        os.fsync(fh.fileno())


# ── Reading a package back ────────────────────────────────────────────────────

class PackageError(Exception):
    """A package that cannot be used, carrying the spec §11 error code."""

    def __init__(self, code: str, message: str, detail: Any = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.detail = detail


# The listing reads only the manifest (#383). It holds one `files` entry per file
# in the package, so 16 MiB is far more than any real package needs; a larger
# manifest is refused unread and the package is listed as unreadable.
MANIFEST_MAX_BYTES = 16 * 1024 * 1024


def _is_top_manifest(name: str) -> bool:
    """True for `<top-level directory>/manifest.json`, not one deeper down."""
    parts = PurePosixPath(name).parts
    return len(parts) == 2 and parts[1] == "manifest.json"


def read_manifest(archive: Path) -> dict:
    """Read the top-level manifest.json out of a package, for the listing.

    Members are read one at a time and nothing after the manifest is touched,
    so a package is not decompressed in full (#383). New packages put the
    manifest first; in older ones chunks.jsonl comes before it and is read past.
    Raises when the package has no readable manifest, or one larger than
    MANIFEST_MAX_BYTES or not a JSON object. Headers are read through the same
    bounded reader as import (#908, #1050), so a crafted header record or too
    many bytes of names raises PackageError, and the listing shows the package
    as unreadable. Members are counted as import counts them, implied folders
    included, so a package over the member cap raises PackageError too (#1053).
    tarfile keeps every member it reads; each is dropped once read, so only the
    one being looked at is held (#1062).
    """
    budget = _Budget(archive.name)
    with tarfile.open(archive, "r:gz", tarinfo=_bounded_tarinfo(budget)) as tar:
        while (member := tar.next()) is not None:
            tar.members.clear()
            budget.count(member)
            budget.folders(member)
            if not (_is_top_manifest(member.name) and member.isfile()):
                continue
            if member.size > MANIFEST_MAX_BYTES:
                raise ValueError(f"manifest.json is {member.size} bytes, over the "
                                 f"{MANIFEST_MAX_BYTES}-byte limit")
            fh = tar.extractfile(member)
            if fh is None:
                break
            manifest = json.loads(fh.read(member.size).decode("utf-8"))
            if not isinstance(manifest, dict):
                raise ValueError("manifest.json is not a JSON object")
            return manifest
    raise ValueError("no manifest.json in package")


def listing_fields(manifest: dict) -> dict:
    """The four values the listing shows, from a manifest read_manifest returned.

    An absent or null value is listed as None. A value of the wrong JSON type
    (spec §4.4) raises instead of being coerced, so the package is listed as
    unreadable rather than the whole listing failing (#451).
    """
    collection = manifest.get("collection")
    if collection is None:
        collection = {}
    elif not isinstance(collection, dict):
        raise ValueError("manifest collection is not a JSON object")
    fields = {"collection": collection.get("name"),
              "chunk_count": collection.get("chunk_count"),
              "fidelity": manifest.get("fidelity"),
              "created_at": manifest.get("created_at")}
    for key in ("collection", "fidelity", "created_at"):
        if fields[key] is not None and not isinstance(fields[key], str):
            raise ValueError(f"manifest {key} is not a string")
    count = fields["chunk_count"]
    if count is not None and (not isinstance(count, int) or isinstance(count, bool)):
        raise ValueError("manifest chunk_count is not an integer")
    return fields


# Header records (#908): what tarfile reads for one member beyond its own 512-byte
# header block, before it hands the member over: GNU long-name and long-link
# records, PAX extended and global headers, old GNU sparse extension blocks and a
# PAX 1.0 sparse map. tarfile reads each whole, whatever size it declares, so they
# are bounded as they are read: per member, and over the whole package at twice
# the about 1 KiB the writer uses per member (one PAX header for its mtime).
HEADER_RECORDS_MAX_BYTES = 64 * 1024
HEADER_RECORDS_PER_ENTRY = 2 * 1024
# Member names (#1050): tarfile keeps every member it reads, names included, so a
# package's names and link names, added up as they are read, are bounded at 1 KiB
# for each entry the member cap allows. The writer's longest name is 845 bytes: a
# 248-byte stem, then a bundled model's blob path with a 255-byte name and tag.
NAME_BYTES_PER_ENTRY = 1024


def _check_member(member: tarfile.TarInfo, dest: Path, root: Path) -> None:
    """Refuse a link, anything but a file or directory, a path outside dest, an absolute
    path, a path with a `..` component, a negative size, or a sparse file.

    tarfile makes a member's missing parent folders from its path as written, so a
    `..` lets a path that resolves inside dest name folders outside it, which would
    be made and never removed (#597). An absolute path that leads into dest names its
    folders from `/`, not from dest (#911). No package this project writes has a `..`
    or an absolute path.

    tarfile writes every chunk of a sparse file's map before it truncates the
    file to its size, so a sparse file's size doesn't bound what extracting it
    writes (#317). No package this project writes is sparse.
    """
    if member.issym() or member.islnk():
        raise PackageError(
            "PACKAGE_UNREADABLE",
            f"Package contains a link ('{member.name}'), which is not allowed.",
            {"member": member.name})
    if not (member.isfile() or member.isdir()):
        raise PackageError(
            "PACKAGE_UNREADABLE",
            "Package contains a non-regular archive member.",
            {"member": member.name})
    target = (dest / member.name).resolve()
    if target != root and root not in target.parents:
        raise PackageError(
            "PACKAGE_UNREADABLE",
            f"Package contains a path outside the archive ('{member.name}').",
            {"member": member.name})
    if member.name.startswith("/"):
        raise PackageError(
            "PACKAGE_UNREADABLE",
            f"Package contains an absolute path ('{member.name}'), which is not allowed.",
            {"member": member.name})
    if ".." in member.name.split("/"):
        raise PackageError(
            "PACKAGE_UNREADABLE",
            f"Package contains a path with a '..' component ('{member.name}'), which is not "
            f"allowed.",
            {"member": member.name})
    if member.size < 0:
        raise PackageError(
            "PACKAGE_UNREADABLE",
            f"Package contains an entry with a negative size ('{member.name}').",
            {"member": member.name})
    if member.sparse is not None:
        raise PackageError(
            "PACKAGE_UNREADABLE",
            f"Package contains a sparse file ('{member.name}'), which is not allowed.",
            {"member": member.name})


class _Folder:
    """A folder in a package's folder tree, and whether a directory member has named it."""

    __slots__ = ("children", "named")

    def __init__(self) -> None:
        self.children: dict[str, _Folder] = {}
        self.named = False


def _folder_parts(member: tarfile.TarInfo) -> list[str]:
    """The folders a member's name leads through, as written, with empty and `.` parts skipped.

    For a directory member the last is its own folder; for any other member they
    are the folders before the name's last part.
    """
    parts = member.name.split("/")
    return [part for part in (parts if member.isdir() else parts[:-1]) if part not in ("", ".")]


class _Budget:
    """The member-count and expanded-size caps on one package's TAR (#317).

    A small .tar.gz can expand enough to fill the disk the work directory is
    on. Every member is counted as its header is read, and so is every folder
    extraction would make for it that no earlier member made: tarfile makes
    the missing parent folders of each path, which no header counts. Folders
    are read from the name as written, as os.makedirs makes them, with empty
    and `.` parts skipped. The folder tree starts at the work directory: a name
    with a `..` component or an absolute name is refused before its folders are
    counted (#597), so no counted name leads out of it.

    Each folder counts once (#599). A directory member's own folder is its
    entry, so a directory member whose folder an earlier member's path already
    counted, and that no directory member has named yet, adds nothing. Every
    other member counts one entry, a repeated directory member included, so the
    headers read stay within twice the member cap.

    A member's header size is added to a running total; for a member that isn't
    sparse (sparse files are refused) it is exactly what extraction writes, so
    the total bounds what is written. Equal to a cap is within it.

    The header records tarfile reads for a member (#908) are checked before
    each read, against HEADER_RECORDS_MAX_BYTES for the member and against
    HEADER_RECORDS_PER_ENTRY for each entry the member cap allows for the
    package, so neither a single record nor many small ones read more than that.
    The names and link names of the members read are added up as each header
    is read (#1050), against NAME_BYTES_PER_ENTRY for each entry the member cap
    allows, since tarfile keeps every member it reads.
    """

    def __init__(self, archive_name: str):
        self.archive_name = archive_name
        self.max_members = settings.max_package_members
        self.max_bytes = settings.max_package_expanded_bytes
        self.max_header_bytes = HEADER_RECORDS_PER_ENTRY * self.max_members
        self.max_name_bytes = NAME_BYTES_PER_ENTRY * self.max_members
        self.members = 0
        self.size = 0
        self.header_bytes = 0
        self.name_bytes = 0
        # The work directory. Every folder added later has been counted, so the
        # tree holds no more than the cap's entries.
        self._root = _Folder()

    def count(self, member: tarfile.TarInfo) -> None:
        """Count the member as one entry, unless it names a folder already counted as implied."""
        if member.isdir():
            folder = self._root
            for part in _folder_parts(member):
                folder = folder.children.get(part)
                if folder is None:
                    break
            if folder is not None and folder is not self._root and not folder.named:
                folder.named = True
                return
        self._entry()

    def folders(self, member: tarfile.TarInfo) -> None:
        """Count each folder extracting the member would make that is not made yet.

        A directory member's own folder is its entry, already counted.
        """
        parts = _folder_parts(member)
        last = len(parts) - 1
        folder = self._root
        for i, part in enumerate(parts):
            child = folder.children.get(part)
            if child is None:
                child = folder.children[part] = _Folder()
                if i == last and member.isdir():
                    child.named = True
                else:
                    self._entry()
            folder = child

    def _entry(self) -> None:
        self.members += 1
        if self.members > self.max_members:
            raise PackageError(
                "PACKAGE_TOO_MANY_MEMBERS",
                f"'{self.archive_name}' holds more than {self.max_members:,} entries, the "
                f"most a package may hold (MAX_PACKAGE_MEMBERS), so nothing from it was "
                f"imported.",
                {"limit": self.max_members})

    def add(self, member: tarfile.TarInfo) -> None:
        self.size += member.size
        if self.size > self.max_bytes:
            raise PackageError(
                "PACKAGE_TOO_LARGE",
                f"'{self.archive_name}' expands to more than {_limit_text(self.max_bytes)} "
                f"when unpacked, the most a package may expand to "
                f"(MAX_PACKAGE_EXPANDED_BYTES), so nothing from it was imported.",
                {"limit": self.max_bytes, "member": member.name})

    def check_headers(self, records: int | None) -> None:
        """Refuse a read that would take a member's header records to `records` bytes.

        None is a read with no bound, which would read to the end of the archive.
        """
        if records is None or records > HEADER_RECORDS_MAX_BYTES:
            raise PackageError(
                "PACKAGE_UNREADABLE",
                f"Package contains an entry with more than {HEADER_RECORDS_MAX_BYTES:,} bytes "
                f"of archive header records (long names, PAX records or a sparse map), which "
                f"is not allowed.",
                {"limit": HEADER_RECORDS_MAX_BYTES})
        if self.header_bytes + records > self.max_header_bytes:
            raise PackageError(
                "PACKAGE_UNREADABLE",
                f"'{self.archive_name}' has more than {self.max_header_bytes:,} bytes of archive "
                f"header records ({HEADER_RECORDS_PER_ENTRY:,} for each entry "
                f"MAX_PACKAGE_MEMBERS allows), so nothing from it was imported.",
                {"limit": self.max_header_bytes})

    def add_headers(self, records: int) -> None:
        """Add a member's header records, once they are read, to the package's total."""
        self.header_bytes += records

    def add_names(self, member: tarfile.TarInfo) -> None:
        """Add a member's name and link name, as UTF-8 bytes, to the package's total."""
        self.name_bytes += (len(member.name.encode("utf-8", "surrogatepass"))
                            + len(member.linkname.encode("utf-8", "surrogatepass")))
        if self.name_bytes > self.max_name_bytes:
            raise PackageError(
                "PACKAGE_UNREADABLE",
                f"'{self.archive_name}' has more than {self.max_name_bytes:,} bytes of member "
                f"names ({NAME_BYTES_PER_ENTRY:,} for each entry MAX_PACKAGE_MEMBERS allows), "
                f"so nothing from it was imported.",
                {"limit": self.max_name_bytes})


class _HeaderReader:
    """Stands in for a TarFile's file object while one member's header is read (#908).

    Every read is checked against the budget before it is made, so a header
    record over a bound is refused unread. The member's own header block is
    the first BLOCKSIZE bytes; everything after it is header records.
    """

    def __init__(self, raw: Any, budget: _Budget):
        self._raw = raw
        self._budget = budget
        self.taken = 0

    def read(self, size: int | None = -1) -> bytes:
        if size is None or size < 0:
            self._budget.check_headers(None)
        else:
            self._budget.check_headers(max(0, self.taken + size - tarfile.BLOCKSIZE))
        data = self._raw.read(size)
        self.taken += len(data)
        return data

    def records(self) -> int:
        return max(0, self.taken - tarfile.BLOCKSIZE)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._raw, name)


def _bounded_tarinfo(budget: _Budget) -> type[tarfile.TarInfo]:
    """A TarInfo class that reads each member's header through a _HeaderReader (#908).

    Passed as `tarinfo=` to tarfile.open, whose TarFile calls its public
    `fromtarfile` once for each member; no private tarfile method is replaced.
    A global PAX header is refused: tarfile keeps its records for the rest of
    the archive and copies them into every later member. Each member's parsed
    PAX records are dropped once read: tarfile has applied them to the
    member's fields, and import reads nothing else from them. Each member's
    names are added to the budget's name total as it is read (#1050).
    """

    class BoundedTarInfo(tarfile.TarInfo):
        @classmethod
        def fromtarfile(cls, tar: tarfile.TarFile) -> tarfile.TarInfo:
            if isinstance(tar.fileobj, _HeaderReader):
                return super().fromtarfile(tar)
            raw = tar.fileobj
            reader = _HeaderReader(raw, budget)
            tar.fileobj = reader
            try:
                member = super().fromtarfile(tar)
            finally:
                tar.fileobj = raw
            budget.add_headers(reader.records())
            if tar.pax_headers:
                raise PackageError(
                    "PACKAGE_UNREADABLE",
                    "Package contains a global PAX header, which is not allowed.",
                    {"member": member.name})
            budget.add_names(member)
            member.pax_headers = {}
            return member

    return BoundedTarInfo


def _admit(member: tarfile.TarInfo, dest: Path, root: Path, budget: _Budget) -> None:
    """Count the member, check it, count its new folders, then add its size.

    The first failure refuses the package.
    """
    budget.count(member)
    _check_member(member, dest, root)
    budget.folders(member)
    budget.add(member)


def _safe_extract(tar: tarfile.TarFile, dest: Path, budget: _Budget) -> None:
    """Extract, refusing a package over the caps or any member that would land outside dest.

    A package is a file someone was handed, so it is untrusted input. Python
    3.12 has `filter="data"` for this; doing it explicitly keeps the guarantee
    on 3.11 and makes the refusal auditable. Headers are read one at a time and
    each is checked as it is read, so a refusal stops reading there, holds at
    most twice the member cap's worth of headers, and leaves dest empty (#317,
    #599). `tar` was opened with `_bounded_tarinfo(budget)`, so each header's
    records were bounded as they were read (#908).
    """
    root = dest.resolve()
    for member in tar:
        _admit(member, dest, root, budget)
    tar.extractall(dest)


def _safe_extract_stream(tar: tarfile.TarFile, dest: Path, budget: _Budget) -> None:
    """The same checks for a tar read as a stream, one member at a time (#27).

    A stream can't be read twice, so each member is checked, and counted
    against the caps (#317), just before it is extracted. A refusal part-way
    leaves only the job's own work directory holding the members before it,
    within the caps, and the job removes that directory. As for `_safe_extract`,
    the header records were bounded as they were read (#908).
    """
    root = dest.resolve()
    for member in tar:
        _admit(member, dest, root, budget)
        tar.extract(member, dest)


# Why an encrypted package could not be decrypted, for `error_detail.reason`.
_DECRYPT_REASONS = {"work_factor": "work_factor", "passphrase": "passphrase", "key": "key",
                    "hmac": "header", "payload": "payload", "nonce": "payload"}


def _extract_encrypted(archive: Path, dest: Path, passphrase: str | None,
                       identity: "age_stream.Identity | None" = None) -> None:
    """Check 1 for a `.tar.gz.age` package: decrypt it as a stream into the tar
    reader, then authenticate the rest of the file to its end (#27).

    No decrypted copy of the archive is written. Every failure comes before
    check 2, so nothing outside the work directory has been touched.
    """
    try:
        with archive.open("rb") as fh:
            if identity is not None:
                decryptor = age_stream.open_decrypt(fh, identity=identity)
            else:
                decryptor = age_stream.open_decrypt(fh, passphrase)
            budget = _Budget(archive.name)
            with tarfile.open(fileobj=decryptor, mode="r|gz",
                              tarinfo=_bounded_tarinfo(budget)) as tar:
                _safe_extract_stream(tar, dest, budget)
            # tarfile stops at the end-of-archive blocks; the final chunk, and
            # anything after it, still has to be authenticated.
            decryptor.drain()
    except age_stream.AgeError as exc:
        if exc.kind in ("header", "recipient", "identity"):
            raise PackageError(
                "PACKAGE_UNREADABLE",
                f"'{archive.name}' is not "
                f"{'a key-encrypted' if identity is not None else 'a passphrase-encrypted'} age file.",
                {"reason": str(exc)}) from None
        raise PackageError(
            "DECRYPT_FAILED",
            f"'{archive.name}' could not be decrypted: the "
            f"{'key' if identity is not None else 'passphrase'} is wrong or the file is damaged.",
            {"reason": _DECRYPT_REASONS[exc.kind]}) from None


@telemetry.traced("rag.package")
def open_package(archive: Path, dest: Path, passphrase: str | None = None,
                 identity: "age_stream.Identity | None" = None) -> tuple[Path, dict]:
    """Checks 1 and 2 of spec §6.2: readable archive, understood format.

    A `.tar.gz.age` package is decrypted with `passphrase` (#27), or with the
    X25519 `identity` of its key file (#676), as it is unpacked; everything from check 2 on reads the decrypted files, as for an
    unencrypted package. Returns (package root directory, manifest).
    """
    if not archive.is_file():
        raise PackageError("PACKAGE_UNREADABLE",
                           f"No package named '{archive.name}' in the exports directory.")
    encrypted = age_stream.is_encrypted_name(archive.name)
    try:
        if encrypted:
            _extract_encrypted(archive, dest, None if identity is not None else passphrase or "",
                               identity)
        else:
            budget = _Budget(archive.name)
            with tarfile.open(archive, "r:gz", tarinfo=_bounded_tarinfo(budget)) as tar:
                _safe_extract(tar, dest, budget)
    except PackageError:
        raise
    # os.makedirs recurses once per missing folder, so a path that needs about
    # 1,000 of them at once raises RecursionError (#599).
    except (tarfile.TarError, OSError, EOFError, RecursionError) as exc:
        raise PackageError("PACKAGE_UNREADABLE",
                           f"'{archive.name}' is not a readable "
                           f"{'encrypted ' if encrypted else ''}.tar.gz archive.",
                           {"reason": f"{type(exc).__name__}: {exc}"}) from exc

    roots = [p for p in dest.iterdir() if p.is_dir()]
    # §4.1 requires exactly one top-level directory.
    if len(roots) != 1:
        raise PackageError("PACKAGE_UNREADABLE",
                           f"'{archive.name}' does not expand to a single directory.",
                           {"found": sorted(p.name for p in roots)})
    pkg = roots[0]

    manifest_path = pkg / "manifest.json"
    if not manifest_path.is_file():
        raise PackageError("PACKAGE_FORMAT_UNSUPPORTED",
                           f"'{archive.name}' has no manifest.json, so it is not a RAG package.")
    try:
        manifest = json.loads(manifest_path.read_text())
    except ValueError as exc:
        raise PackageError("PACKAGE_FORMAT_UNSUPPORTED",
                           f"The manifest in '{archive.name}' is not valid JSON.",
                           {"reason": str(exc)}) from exc

    fmt = manifest.get("package_format")
    if not isinstance(fmt, int) or fmt > PACKAGE_FORMAT:
        raise PackageError(
            "PACKAGE_FORMAT_UNSUPPORTED",
            f"Package format {fmt!r} is newer than this instance understands "
            f"(supported: {PACKAGE_FORMAT}). Upgrade rag-docker to import it.",
            {"package_format": fmt, "supported": PACKAGE_FORMAT})
    return pkg, manifest


def _contained_file_key(root: Path, rel: str) -> bool:
    """True when a manifest `files` key names a file inside the package.

    The manifest is untrusted: an absolute key, a `..` key or a key through a
    link would otherwise make check 3 hash a file outside the package and
    report its digest (#371). `root` is the resolved package directory.
    """
    if not rel or rel.startswith("/") or ".." in rel.split("/"):
        return False
    if PurePosixPath(rel).as_posix() != rel:
        return False
    try:
        target = (root / rel).resolve()
    except (OSError, ValueError, RuntimeError):
        return False
    return root in target.parents


@telemetry.traced("rag.validate")
def verify_digests(pkg: Path, manifest: dict) -> None:
    """Check 3 of spec §6.2. Names the first file that fails.

    Every key is checked to be inside the package before anything is hashed.
    """
    files = manifest.get("files", {})
    root = pkg.resolve()
    if not all(_contained_file_key(root, rel) for rel in files):
        raise PackageError(
            "PACKAGE_CORRUPT",
            "The manifest lists a file outside the package; the package is damaged "
            "or was modified after export.",
            {"file": "manifest.json"})
    for rel, expected in sorted(files.items()):
        target = pkg / rel
        if not target.is_file():
            raise PackageError("PACKAGE_CORRUPT",
                               f"'{rel}' is listed in the manifest but missing from the package.",
                               {"file": rel})
        actual = "sha256:" + sha256_file(target)
        if actual != expected:
            raise PackageError(
                "PACKAGE_CORRUPT",
                f"'{rel}' does not match its manifest digest; the package is damaged "
                "or was modified after export.",
                {"file": rel, "expected": expected, "actual": actual})


def iter_chunks_file(pkg: Path) -> Iterator[dict]:
    """Stream chunks.jsonl back. Mirrors read_chunks() on the way in."""
    path = pkg / "chunks.jsonl"
    with path.open("r", encoding="utf-8") as fh:
        for number, line in enumerate(fh, 1):
            line = line.strip()
            if not line:
                continue
            try:
                yield json.loads(line)
            except ValueError as exc:
                raise PackageError("PACKAGE_CORRUPT",
                                   f"chunks.jsonl line {number} is not valid JSON.",
                                   {"file": "chunks.jsonl", "line": number}) from exc
