"""The citation properties added to a collection from an earlier release (#1108).

Run inside the verify project's API container:
    docker compose exec -T api python - "$PREFIX" < scripts/verify/citation_fields.py

A scratch collection is created with only the eight properties earlier releases
had, then read, upgraded, written to and reindexed with the app's own functions,
on the real Weaviate. Vectors are supplied; only the near_text and hybrid
queries ask Ollama for an embedding. What Weaviate answers when a write or a
read names a property the collection lacks is printed as INFO: the app relies
on neither answer. The collection is removed afterwards.
"""
import sys
import uuid
from unittest.mock import patch

from services import tuning, weaviate_client as wc

prefix = sys.argv[1] if len(sys.argv) > 1 else "Vfy"
collection = prefix + "Cite" + uuid.uuid4().hex[:12]
assert not wc._collection_exists_sync(collection)
created = False
failures = []

STANDARD = {p.name for p in wc.STANDARD_PROPERTIES}
EVERY = {p.name for p in wc.COLLECTION_PROPERTIES}
FIELDS = {"source_url": "https://example.com/talk", "source_date": "2024-05-01",
          "added_at": "2024-05-02T10:00:00Z", "page": 3,
          "start_seconds": 12.5, "end_seconds": 15.0}
assert set(FIELDS) == set(wc.CITATION_FIELDS), wc.CITATION_FIELDS


def check(name, ok, detail=""):
    print(("PASS " if ok else "FAIL ") + name + ("" if ok else f"  — {detail}"), flush=True)
    if not ok:
        failures.append(name)


def chunk(i, **fields):
    return {"content": f"Inert passage number {i} about harbour lights.", "source_file": f"old{i}.txt",
            "source_type": "txt", "chunk_index": i, "chunk_strategy": "fixed", "chunk_size": 200,
            "chunk_overlap": 0, "created_at": "2024-01-01T00:00:00Z", **fields}


def vector(i):
    return [1.0 if n == i else 0.125 for n in range(768)]


def answer(action):
    """What Weaviate does, as one line."""
    try:
        return f"accepted: {action()!r}"[:400]
    except Exception as exc:                                 # noqa: BLE001
        return f"{type(exc).__name__}: {exc}"[:400]


def properties():
    return {p.name for p in wc.get_client().collections.get(collection).config.get().properties}


def records():
    """Every stored record by id; a property without a value reads as absent."""
    return {r["id"]: (r["vector"], {k: v for k, v in r["properties"].items() if v is not None})
            for r in tuning._existing_records(collection)}


def retrieval(when):
    """The app's three queries each return every record."""
    for mode, run in (
            ("near_vector", lambda: wc._near_vector_query_sync(collection, vector(0), 10)),
            ("near_text", lambda: wc._near_text_query_sync(collection, "harbour lights", 10)),
            ("hybrid", lambda: wc._hybrid_query_sync(collection, "harbour lights", 0.5, 10))):
        try:
            rows = run()
        except Exception as exc:                             # noqa: BLE001
            check(f"{mode} answers {when}", False, f"{type(exc).__name__}: {exc}")
            continue
        check(f"{mode} answers {when}", len(rows) == len(records()), rows)


def reindex():
    """The app's own reindex job, run here instead of on its thread."""
    job_id = "cite-" + uuid.uuid4().hex[:8]
    tuning._jobs[job_id] = {"job_id": job_id, "status": "queued", "chunks_written": 0, "notes": []}
    try:
        tuning._run(job_id, collection, "reindex", {"index_type": "flat", "distance_metric": "cosine"})
        return dict(tuning._jobs[job_id])
    finally:
        tuning._jobs.pop(job_id, None)


try:
    with patch.object(wc, "COLLECTION_PROPERTIES", wc.STANDARD_PROPERTIES):
        wc._create_collection_sync(collection, "hnsw", "cosine", {})
    created = True
    coll = wc.get_client().collections.get(collection)
    for i in range(2):
        coll.data.insert(properties=chunk(i), uuid=str(uuid.uuid4()), vector=vector(i))
    check("the scratch collection has the eight earlier properties", properties() == STANDARD, properties())
    before = records()
    retrieval("before the upgrade")

    # Reported, not judged. An accepted insert is removed again.
    extra = str(uuid.uuid4())
    print("INFO insert naming missing properties: " + answer(
        lambda: coll.data.insert(properties=chunk(9, **FIELDS), uuid=extra, vector=vector(9))), flush=True)
    print("INFO properties after it: " + ", ".join(sorted(properties())), flush=True)
    coll.data.delete_by_id(extra)
    print("INFO query naming a missing property: " + answer(
        lambda: len(coll.query.fetch_objects(
            limit=1, return_properties=["content", "source_url"]).objects)), flush=True)

    added = wc._upgrade_collection_sync(collection)
    check("the upgrade leaves the collection with every property", properties() == EVERY, properties())
    check("the upgrade adds the six citation properties", set(added) == set(FIELDS), added)
    check("a second upgrade changes nothing", wc._upgrade_collection_sync(collection) == [])
    check("ids, vectors and properties are unchanged", records() == before)
    retrieval("after the upgrade")

    new = str(uuid.uuid4())
    coll.data.insert(properties=chunk(2, **FIELDS), uuid=new, vector=vector(2))
    stored = records()
    check("a passage with the citation fields reads back as written",
          {k: stored[new][1].get(k) for k in FIELDS} == FIELDS, stored[new][1])
    row = next((r for r in wc._near_vector_query_sync(collection, vector(2), 1)), {})
    check("the query returns the citation fields", {k: row.get(k) for k in FIELDS} == FIELDS, row)

    try:
        wc._validate_reindex_vectorizer_sync(collection)
        refused = ""
    except Exception as exc:                                 # noqa: BLE001
        refused = f"{type(exc).__name__}: {exc}"
    check("the upgraded collection passes the reindex check", not refused, refused)
    job = reindex()
    check("the upgraded collection reindexes", job["status"] == "completed", job)
    check("the reindex keeps every id, vector and property", records() == stored)
finally:
    if created:
        wc._delete_collection_sync(collection)
    wc.close_client()
assert not wc._collection_exists_sync(collection)
wc.close_client()
print("PASS scratch collection removed", flush=True)
sys.exit(1 if failures else 0)
