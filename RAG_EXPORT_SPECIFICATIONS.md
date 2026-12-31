# RAG Docker — Export / Import Specification

**Status:** specification
**Depends on:** `RAG_EXPORT_ANALYSIS.md` (findings, measurements, rationale)
**Platform contracts:** `SPECIFICATIONS.md`

This document is the contract. Where it conflicts with the analysis, this wins;
where it is silent, the analysis explains the reasoning.

---

## 1. Scope and Settled Decisions

Export one collection as a portable package; import it into another instance and
tune it there.

| Decision | Value | Source |
|---|---|---|
| Package scope | one collection | confirmed |
| Source documents | retained, and exported | confirmed |
| Models in package | optional, off by default | confirmed |
| Tuning after import | retrieval, re-chunk, re-embed, continue ingesting | confirmed |
| Source storage | new `rag_sources` volume | confirmed |
| Transport | mounted `./exports` directory | confirmed |
| Pre-retention collections | declared `chunks-only`, no reconstruction | confirmed |
| Gold-standard sessions | exported; invalidated on re-chunk | confirmed |
| Duplicate documents | content-addressed, stored once per collection | **decided here** (§2.2) |
| Sessions of a replaced collection | retained, marked orphaned, count reported | **decided here** (§8, rule 4) |
| Encryption | on by default with a new X25519 key per package and a key file; a passphrase as the alternative; off only on request and never in LAN mode; age v1 format (§4.6) | maintainer decisions on #27 and #676 |

### Out of scope

Incremental export, signing, merging two corpora into one
collection, migration to another vector store, and cross-version vector
portability guarantees beyond those in §7.2.

---

## 2. Prerequisite A — Source Document Retention

Export cannot ship what the system throws away. This MUST land before export.

### 2.1 Storage

- A new Docker volume **`rag_sources`**, mounted at `/app/sources` in the api
  service. It is separate from `ingest_uploads` because it grows with the corpus
  while that volume holds only small config and session files.
- Layout: `/app/sources/<collection>/<sha256>` — the raw bytes, named by digest,
  no extension.
- A per-collection index `/app/sources/<collection>/index.json` maps each digest
  to its logical filenames, media type, size and first-seen timestamp.
- An entry's optional `origins` maps a filename to the URL and date its latest upload gave it and
  the time of that upload (`{"url": ..., "date": ..., "added": ...}`, `SPECIFICATIONS.md` §3.1.3
  and §5.1.3, #1108), so a re-chunk keeps them.
- `index.json` is only ever replaced whole: each save writes a uniquely named
  temporary file in the collection's folder, fsyncs it and atomically replaces
  the index, so a failed or interrupted save leaves the previous index. Blobs
  are written through uniquely named temporary files too. Each blob is
  published like the index: fsynced, then atomically replaced, before the index
  that names it is saved (#882). At startup the API removes the temporary files
  of interrupted saves (`*.<16 hex>.tmp`, the names these saves make) in each
  collection's folder; a leftover it can't remove is logged and kept, and a
  collection folder it can't list is logged and the sweep goes on to the next
  (#882). One collection's updates (read, update, write, orphan deletion) are
  serialized within the API process, so concurrent ingests can't lose each
  other's entries (#52).

### 2.2 Ingest changes

`api/services/ingest_pipeline.py` currently deletes its temp directory in a
`finally` block (line 108). It MUST instead, for each accepted file, compute the
SHA-256 of the raw bytes and copy it into the collection's source directory
before the temp directory is removed.

**Duplicates are content-addressed and stored once.** A file already present by
digest is not written again; its `index.json` entry gains the additional logical
filename. Rationale: re-ingesting the same document is common, the storage is
proportional to the corpus rather than to upload count, and it makes "have we
seen this document?" answerable. The cost is that the original upload filename is
no longer the storage key, which `index.json` exists to solve.

**Same name, new content replaces (#22).** A logical filename belongs to one digest at a
time. When ingest retains a file, its name is first removed from every other digest's
`filenames`; a digest left with no names is removed from `index.json`, and its blob is
deleted after the index is saved. That release is saved before the new blob is written, so a
failed blob write or a failed final index save still leaves the name released, and a
re-upload whose file can't be read for retention releases the name too (#880): the name never
keeps pointing at the version it replaced (re-chunking would rebuild that; a stored name that
no digest lists is refused instead). This is best effort: when even the release can't be
saved, the failure is logged, saying a re-chunk could rebuild the earlier version, and the
file still counts as ingested.
Ingest replaces the name's chunks the same way (`SPECIFICATIONS.md` §3.1.3), so the
retained originals keep matching the chunks. The same content under two names is still one
blob listing both names. Logical names of ZIP members include their folders inside the
archive (`a/report.pdf`). A name retained under several digests before this rule (a
re-upload) stays so until it is ingested again.

An imported source index MUST name blobs only by lowercase SHA-256 digest.
Import validates the index and its regular content-addressed files before
model installation, collection mutation, or sidecar restoration; a mismatch is
`PACKAGE_CORRUPT`. Export and re-chunking refuse invalid identities or linked
blobs at their read boundaries, so source metadata cannot select an arbitrary
filesystem path. If an indexed blob is missing on disk, export warns and omits
that entry from the shipped index, and a chunk that would link to it is exported
with `source_sha256` `null` (#509); the package remains importable with its
available sources and chunks. Existing valid indexes keep their original fidelity.
An invalid on-disk index makes tuning options return a typed 409
`SOURCE_INDEX_INVALID`, and re-chunking (or re-embedding with chunking
parameters) is refused with the same 409 before any job is created (#389);
re-embedding from stored chunks and re-indexing do not need to read retained
sources. An index that can't be read or isn't valid JSON is invalid too, and is
never treated as empty (#52): ingest leaves it and its blobs exactly as they
are and retains nothing (the failure is logged), the same 409 answers apply,
and export fails rather than shipping the collection as `chunks-only`.
A failed retention write after chunk storage does
not misreport the ingested file as failed.

Retained-source import restores only blobs named by the validated index. Unindexed
files are ignored, including sources in chunks-only packages with no index. Older
packages whose indexes name missing blobs remain rejected as `PACKAGE_CORRUPT`;
re-export from the repaired source rather than silently reducing claimed fidelity.
So are packages whose chunks name a `source_sha256` that isn't in the package's
source index (#509), including those an older export made by skipping a missing
blob while keeping its digest on the chunks: re-export them.
After manifest digest verification, each indexed blob’s manifest digest must equal
`sha256:<filename>`. This preserves content-addressed identity without hashing a
listed blob twice. Indexed blobs not listed in the manifest are hashed separately;
a listed digest that differs from the filename is rejected.
The same indexed-only copy rule applies to replace-mode recovery collections;
unindexed package files cannot survive a failed final cutover.

Retention MUST NOT change chunking, embedding, or any existing response shape.

### 2.3 Deletion

`DELETE /collections/{name}` MUST remove `/app/sources/<collection>/` entirely.
Without this, storage leaks silently and invisibly — the volume is not surfaced
anywhere in the UI.

### 2.4 Pre-existing collections

Collections ingested before this change have no source directory. They are not
reconstructed. Their exports are `chunks-only` (§4.3) and the UI MUST label them
as such wherever export is offered, so the lower fidelity is visible before the
user ships the package, not after. When the UI cannot read a collection's fidelity
(`GET /tune/{collection}` fails), it MUST say the fidelity is unknown and why,
never hide the label.

### 2.5 Disk

Storage becomes proportional to the corpus. `README.md`'s guidance (20 GB
minimum, 32 GB recommended) assumes the current behaviour and MUST be restated as
"plus the size of your document corpus".

---

## 3. Prerequisite B — Retrieval Settings Persistence

Also required before export, because a package ships a script that claims to
carry the corpus's parameters.

### 3.1 Storage

`{UPLOAD_DIR}/retrieval_configs/<collection>.json`, mirroring the existing
`ingest_configs/` convention.

| Field | Type | Default |
|---|---|---|
| `collection` | string | — |
| `retrieval_mode` | enum `hnsw`\|`flat`\|`hybrid`\|`semantic` | `hnsw` |
| `top_k` | integer 1–50 | `5` |
| `alpha` | number 0–1 | `0.75` |
| `ef` | integer 16–512, optional; legacy and inactive: stored and exported in `retrieval_config.json`, but neither query execution nor the exported `retrieve.py` applies it. An integer outside 16–512, which the API stored before PR #108, is exported and imported as `null`, with an export warning or an import note | — |
| `response_format` | enum `end_user`\|`engineer` | `end_user` |

### 3.2 Endpoints

- `GET /retrieval/config/{collection}` → the saved config, or the defaults above
  with `is_default: true`, matching how `/ingest/config/{collection}` behaves. A saved
  file that can't be read, isn't JSON, isn't a JSON object or has a field of the wrong
  type is logged and also answered with the defaults (#439); export still refuses it (§5).
  A non-finite `alpha` counts as the wrong type, and a saved `is_default` key also gives
  the defaults, though export ignores that key like any unknown one (#477).
- `POST /retrieval/config` → upsert; collection in the **body**, not the path.

The path shape deliberately mirrors ingest config, including the asymmetry that
GET takes the collection in the path and POST in the body. `SPECIFICATIONS.md`
documented that asymmetry incorrectly for ingest once already; it is stated
explicitly here so it is not repeated.

### 3.3 UI change

`ui/src/context/QueryConfigContext.tsx` MUST read and write through these
endpoints instead of `sessionStorage`. Settings become per-collection and durable
rather than per-browser-tab.

`POST /query` keeps accepting `retrieval_mode`, `top_k` and `alpha` per request —
saved settings are defaults, not a constraint.

---

## 4. Package Format

### 4.1 Filename (normative)

```
ragpkg-<collection-slug>-<YYYYMMDDTHHMMSSZ>-<id8>[-<n>].tar.gz
ragpkg-<collection-slug>-<YYYYMMDDTHHMMSSZ>-<id8>[-<n>].tar.gz.age    (encrypted, §4.6)
ragpkg-<collection-slug>-<YYYYMMDDTHHMMSSZ>-<id8>[-<n>].tar.gz.age.key  (its key file, for a key package, §4.6)
```

- `<collection-slug>`: stored collection name, lowercased, each run of characters
  outside `[a-z0-9]` replaced by `-`, leading/trailing `-` trimmed.
- `<YYYYMMDDTHHMMSSZ>`: UTC, basic ISO 8601, no separators.
- `<id8>`: first 8 lowercase hex of the manifest digest (§4.4).
- `-<n>` (#860): absent unless the name without it is taken. Two exports of one
  collection with the same content that start in the same second have the same
  name without it; the later one gets `-<n>`, the smallest `<n>` from 2 whose
  name is free, so both packages and both key files are kept. A name is taken
  when a file of it (`.tar.gz`, `.tar.gz.age` or `.tar.gz.age.key`, or the
  temporary `.<file>.partial` of one) is in the exports folder, as any kind of
  entry, or when the running API has already given it to an export. A package
  and its key file are put in place by a step that never replaces an existing
  file: if the name has been taken meanwhile, the export fails and the existing
  file is left as it is.

The archive MUST expand to a single directory of the same name minus `.tar.gz`
(minus `.tar.gz.age` for an encrypted package, once decrypted), `-<n>` included.

**The filename is a label, never an input.** The slug is lossy: it lowercases a
name Weaviate capitalised, and two distinct collections can slug identically.
Import MUST read the collection name from `manifest.json` and MUST NOT parse the
filename.

### 4.2 Layout

```
ragpkg-.../
├── README.md               generated; §9
├── manifest.json           §4.4
├── collection.json         schema, stored embedding_model, index type, distance metric, HNSW params
├── chunks.jsonl            one object per line; §4.5
├── added_dates.json        present if chunks have an added date (#1108)
├── ingest_config.json      present if the collection has one
├── answer_config.json      present if the collection has answer settings (#1106)
├── retrieval_config.json   §3.1
├── retrieve.py             generated; §5
├── goldstandard/
│   └── <session_id>.json   sessions whose `collection` matches
├── sources/                present only when fidelity is `with-sources`
│   ├── index.json
│   └── <sha256>            raw bytes
└── models/                 present only when models are bundled
```

In the archive, `manifest.json` comes right after the directory entry, before
every other file, so a reader that wants only the manifest (the package listing)
can stop there (#383). Readers MUST NOT rely on that order: packages built before
#383 have `README.md`, `chunks.jsonl`, `collection.json`, `goldstandard/` and
`ingest_config.json` before it.
What the listing takes from the manifest, and when a wrongly typed value makes
it list the package as unreadable, is in §4.4 (#451).

An export reads the collection's chunks and its retained sources at one point in
time: it holds the collection's writer guard for its whole run (§6.1, #509), and
every writer of chunks or retained sources takes that guard. The configuration
files (`ingest_config.json`, `answer_config.json`, `retrieval_config.json`) and the evaluation sessions
are written by routes that don't take it, so each of those files in a package is
coherent on its own but may be newer than the chunks.

`added_dates.json` holds the date each document was added (`SPECIFICATIONS.md` §5.1.3, #1108), by
the chunks' `source_file` exactly as stored, so each part of a split file has its own entry:

```json
{"report.pdf": "2026-12-17T10:00:00Z"}
```

- A name is in it only when all its chunks have the same date. When they differ, or some have none,
  it is left out, its chunks import without one, and `warnings` gives the number of such names.
- There is no file when it would be empty, or over 16 MiB (16,777,216 bytes), which `warnings` says.
- It is the only place a package has the chunks' added dates: they are never in `properties` (§4.5).
  With sources, `origins` in `sources/index.json` (§2.1) has the dates a later re-chunk uses; import
  corrects neither from the other.
- It doesn't change `package_format` (§4.4). A release from before #1108 ignores the file and
  imports the package without the dates; it keeps `origins`, so after an upgrade a re-chunk brings
  them back.

`answer_config.json` holds the collection's answer settings (`SPECIFICATIONS.md`
§3.1.4, #1106), in the shape `POST /answer/config` takes. A collection with none has
no such file. Saved settings that can't be used, a file that can't be read or isn't
JSON included, fail the export before any chunk is read: a package without them would
import as a collection that answers without its rules. The job error names the fields
at fault, never their text. It doesn't change `package_format`: an older version imports the
package and ignores the file. `retrieve.py` asks `POST /query`, so the settings of the
collection it asks apply to its answers too. A `reference_source` in them (#1107) is the name of a
file on the exporting machine: the package holds no text of it, and an import saves the name
without checking that the file is there.

`ingest_config.json` holds the collection's saved chunking settings as import
check 4c (§6.2) would restore them (#515): checked with the `POST /ingest/config`
save schema except the chunk bounds, before any chunk is read, with missing
fields filled from the defaults, unknown fields left out and the collection set
to the exported one. A `chunk_size` or `min_chunk_size` from before the bounds
(`SPECIFICATIONS.md` §8) is exported as it is. Invalid saved settings fail the
export without publishing a package; the job error names each failing field and
says to open the Chunking Configuration page, save the collection's settings and
export again, so a package never holds settings its import refuses. A saved file
that can't be read or isn't JSON counts as no saved settings and is left out.

Exported evaluation sessions are validated, detached snapshots read from the persisted session files. They leave out `owner`, `created_at` and `finished_at`, which name who generated a session on this install and when (#617); an import drops those fields from every session it restores, so a restored session never appears in `GET /goldstandard/sessions` (`SPECIFICATIONS.md` §3.1.10). The exporter MUST NOT serialize the live generation/edit cache; later cached pair or counter updates must not change a selected export snapshot. Atomic and serialized session persistence remains separate work.

### 4.3 Fidelity

| Value | Meaning |
|---|---|
| `with-sources` | `sources/` present; every tuning path in §7 available |
| `chunks-only` | no `sources/`; re-chunking unavailable, re-embedding approximate |

Fidelity is recorded in the manifest and MUST be shown by the UI before export
and on import.

### 4.4 `manifest.json`

```json
{
  "package_format": 1,
  "created_at": "2026-09-18T14:30:22Z",
  "produced_by": {"platform": "rag-docker", "weaviate": "1.39.4"},
  "collection": {
    "name": "Policies",
    "chunk_count": 1842,
    "source_document_count": 37
  },
  "embedding": {"model": "nomic-embed-text", "dimensions": 768},
  "llm": {"model": "llama3.1:8b"},
  "answer_llm": {"model": "llama3.1:8b"},
  "build_llm": {"model": "llama3.1:8b"},
  "chunking": {"strategy": "overlap", "chunk_size": 1000, "chunk_overlap": 200},
  "fidelity": "with-sources",
  "models_bundled": false,
  "bundled_models": [],
  "retrieve_script": true,
  "files": {"chunks.jsonl": "sha256:...", "collection.json": "sha256:..."},
  "warnings": []
}
```

`collection.name` is authoritative. `embedding` is the field import checks
hardest (§6.2).

`answer_llm` and `build_llm` are the exporting instance's answer and build
LLMs (#671); `llm` is the answer model, kept for older readers. Import reads
none of them: it checks this instance's answer model, and the build model is
for information only. `include_models` bundles the answer model, never the
build model.

`bundled_models` lists each model the package carries whole, as `name:tag`
(a name with no tag is `name:latest`), sorted; it is `[]` when none is, and
`models_bundled` is true exactly when it isn't empty (§6.3, #425, #487).

`retrieve_script` is true exactly when the package carries `retrieve.py` (§5.2).
`warnings` lists the export's warnings as strings, `[]` when there are none.

`GET /packages` lists only files named `ragpkg-*.tar.gz` and
`ragpkg-*.tar.gz.age` (§4.1). A package renamed to any other name is not listed,
so the Transfer page doesn't offer it, though `POST /import` still imports it by
its filename.

The package listing (`GET /packages`) shows `collection.name` and
`collection.chunk_count`, `fidelity` and `created_at`, with the types above:
`collection` an object, `chunk_count` an integer, the other three strings. A
value that is absent or `null` is listed as `null`; any other type is not
coerced, and the package is listed `readable: false` (#451). Each entry also
carries `expires_at`, set only for a package this instance exported, and
`GET /packages/{filename}` downloads a package and deletes one exported here once
the download is complete (#677; `SPECIFICATIONS.md`, `GET /packages/{filename}`).

`files` covers every file except `manifest.json`, `README.md` and `retrieve.py`.

**Correction.** An earlier revision of this section excluded only the first two.
That is impossible: `<id8>` (§4.1) is the manifest digest, and both `README.md`
and `retrieve.py` embed it (§5.1.4), so putting their digests in `files` would
make the manifest depend on files that depend on the manifest. The assembly
order in the implementation plan already had it right. The three excluded files
are exactly the ones generated from the manifest, and the package `README.md`
states which they are, so nothing is silently unverified.

Every other file in the package MUST appear in `files`; an unlisted file is a
defect, because import verifies only what is listed.

**`package_format` (#1108).** 1, or 2 when any chunk has a `source_url`, `source_date`, `page`,
`start_seconds` or `end_seconds` (§4.5); the added date (§4.2) doesn't count. Import accepts
both. A release from before #1108 imports format 1 and refuses format 2
(`PACKAGE_FORMAT_UNSUPPORTED`), because its collections have no place for those properties.

### 4.5 `chunks.jsonl`

One JSON object per line:

```json
{"id":"<uuid>",
 "properties":{"chunk_index":14,"chunk_overlap":200,"chunk_size":1000,
 "chunk_strategy":"overlap","content":"…","created_at":"2026-09-10T14:23:01Z",
 "source_file":"policy.pdf","source_type":"pdf"},
 "source_sha256":"…","vector":[0.92,1.23,"…768 floats"]}
```

- `properties` carries the eight standard stored properties, unchanged, and any of these five
  citation properties the chunk has: `source_url`, `source_date`, `page`, `start_seconds`,
  `end_seconds` (#1108). One that isn't known is left out, not written as `null`. The sixth,
  `added_at`, is never in `properties`: it is in `added_dates.json` (§4.2).
- `source_sha256` links the chunk to its file in `sources/`, and is `null` in
  `chunks-only` packages. It is also `null` when the chunk's file name maps to
  more than one retained digest, or to a blob missing on disk at export. A
  non-null value always names a blob the package carries (#509). A part of a
  file stored as parts, `source_file` `<name> (part N)` (`SPECIFICATIONS.md`
  §5.1.1, #621), links to the file retained under `<name>` when no retained
  file is listed under the part's own name.
- Vectors are JSON numbers. A packed float32 sidecar was measured at only ~12%
  smaller after gzip and is rejected (`RAG_EXPORT_ANALYSIS.md` §6).
- Each line is written with its keys sorted, at every level (`properties` too),
  so the same chunks always give the same bytes and the same `chunks.jsonl`
  digest in `files` (§4.4), whatever order the vector store returns the
  properties in (#863).

### 4.6 Encryption (#27, #676)

A package is encrypted unless it was exported with `encryption: "none"`. Its
plaintext is exactly the `.tar.gz` byte stream §4.1 to §4.5 describe; the file is
an age v1 file (https://c2sp.org/age), binary (not armored), named
`<stem>.tar.gz.age`, with exactly one recipient stanza of one of two kinds:

- **A new key** (the default, #676): one `X25519` stanza, to a key pair generated
  for this package alone. The secret key is written once, to the key file
  `<stem>.tar.gz.age.key` beside the package, mode 0600, in age's identity file
  layout: `# created: <UTC>`, `# public key: age1...`, a comment naming the package
  and saying to store the key apart from it, then the `AGE-SECRET-KEY-1...` line
  (Bech32, BIP 173). `age -d -i <key file>` opens the package. The key file is
  written as `.<stem>.tar.gz.age.key.partial` and renamed before the package is,
  and a failed export removes both; the start-up sweep removes such partial key
  files too. The key file follows the package download and expiry rules on its own
  (SPECIFICATIONS.md, `GET /packages/{filename}`). Import takes the key file's
  text (`key`, at most 4096 characters), which must hold exactly one
  `AGE-SECRET-KEY-1...` line besides blank and `#` lines; a post-quantum key is
  refused. Decryption tries the X25519 stanzas in order, skips other types,
  refuses a scrypt stanza beside them and a malformed or all-zero-secret stanza as
  a header failure, and fails `DECRYPT_FAILED` (`reason` `key`) when none opens.
- **A passphrase** (#27): one `scrypt` stanza. `age -d` opens it with the same
  passphrase. The rules below are for this kind.

- **Encryption.** A random 16-byte file key, a random 16-byte scrypt salt, work
  factor (log2 N) 18 with r=8 and p=1 (age's default), the file key wrapped with
  ChaCha20-Poly1305, the header MAC, a random 16-byte payload nonce and the STREAM
  payload in 64 KiB plaintext chunks with ChaCha20-Poly1305, all as the age
  specification defines. The tar.gz writer streams through the encryptor into the
  temporary file: no unencrypted archive is written, and only one chunk is held in
  memory. The package's files are staged unencrypted in `{UPLOAD_DIR}/export-*`,
  inside the API container's volume and never in the `./exports` bind mount,
  while the export runs (§6.1), for every export, encrypted or not (#549); the
  folder is removed when the export ends or by the next start-up's sweep, which
  also removes `.build-*` staging left in `./exports` by earlier versions.
- **Decryption** accepts only a header that parses under the age grammar and
  holds one stanza, of type `scrypt`, with a canonical 16-byte salt, a work
  factor, and a 32-byte body. A work factor that is not a decimal without a sign
  or leading zero (for example `0x12`, `018`, `+18` or `0`) makes the header
  malformed and is refused `PACKAGE_UNREADABLE` (maintainer decision of
  2026-11-16 on #549, under #27's decision 7). A work factor
  above 20 (about 1 GiB of scrypt memory; a maintainer decision on #27, below
  age's own limit of 22, about 4 GiB), a decimal of more than two digits
  included, is refused `DECRYPT_FAILED` (`reason` `work_factor`) without
  deriving anything; a field longer than two digits is never converted, so no
  field length can cause an unhandled error. At most one scrypt derivation runs
  at a time in the API.
  The header MAC is checked before any plaintext is released, and every payload
  chunk is authenticated before it is; a file that ends inside the payload nonce,
  a truncated payload, a missing or
  misplaced final chunk, or data after it fails.
- **Passphrase.** 12 to 1024 characters, any characters, checked at export. It is
  encoded as UTF-8; a passphrase that has no UTF-8 form (a lone surrogate, which
  JSON can carry) is refused `422 INVALID_PARAMETER` by `POST /export` and
  `POST /import` alike. It is never stored, logged, attached to telemetry or returned.
- **Implementation.** `api/services/age_stream.py`, on `cryptography` (a direct
  dependency since #27, at its locked version). It passes every applicable vector
  of the C2SP CCTV age testkit, vendored in `scripts/tests/fixtures/age-testkit`.
- **Listing.** No metadata is kept beside an encrypted package; `GET /packages`
  lists it with `encrypted: true` and null metadata. A file that can't be read or
  parsed is listed `readable: false`; it never fails the listing of the others.

---

## 5. The Retrieval Script

`retrieve.py` is generated at export from `manifest.json` and
`retrieval_config.json`. Saved settings MUST satisfy the same typed contract as
`POST /retrieval/config` before export, checked before any chunk is read. Invalid
saved settings fail the export without publishing a package; they are not copied
into executable syntax. The job error names each failing field and says to open
the Retrieval page, save the collection's settings and export again. A legacy
out-of-range integer `ef` (§3.1) is not a failure: it is exported as `null` with a
warning.
All generated Python defaults and package metadata MUST be encoded Python
literals, and substitution MUST NOT interpret tokens inside inserted data.

### 5.1 Requirements

1. **Standard library only.** `urllib.request`, `json`, `argparse` (and, for the
   login, `getpass`, `os` and `urllib.parse`). Anything needing `pip install` fails
   in the air-gapped case this project targets.
2. **Targets the RAG API** (`POST /query`), not Weaviate and Ollama directly.
   Reimplementing the pipeline would drift from `rag_pipeline.py`.
3. **Baked defaults, overridable by flags:**

```
python retrieve.py "who approves overtime?"
python retrieve.py --top-k 10 --mode hybrid "who approves overtime?"
python retrieve.py --api-url http://localhost:9090/api "..."
python retrieve.py --timeout 900 "..."
```

   Defaults: collection and parameters from the package; `--api-url` defaults to
   `http://localhost:8080/api`; `--timeout` defaults to 600 seconds, because
   generation runs on CPU and a single answer was measured at 236 s.

   The query flags are `--collection` (default: the package's collection),
   `--mode`, `--top-k`, `--alpha` (the hybrid keyword/meaning balance, 0 to 1),
   `--format` (`end_user` or `engineer`, the answer style), `--citations` (also
   print the source chunks behind the answer) and `--json` (print the raw API
   response instead of formatted text). `--mode`, `--top-k`, `--alpha` and
   `--format` default to the package's saved settings.
3a. **Logs in (#25).** The API needs an account. `--username` (default
   `$RAG_USERNAME`) names it; the password is asked for with `getpass`, or read
   from the first line of standard input with `--password-stdin`, and is never a
   flag or an environment variable. The script logs in (`POST /auth/login`),
   sends the query with the session cookie and an `Origin` matching
   `--api-url`, and logs out. A refused login is exit `5`, quoting the API; so is
   a query refused for want of a login (`AUTH_REQUIRED`, whose hint names
   `--username`) or a password change due (`PASSWORD_CHANGE_REQUIRED`, whose
   hint says to log in to the web UI once). `--password-stdin` without
   `--username`, or an empty password, is `2`. Scripts in packages exported
   before #25 send no login and get `AUTH_REQUIRED`; export again for one that
   logs in.
4. **Records its provenance** — the source manifest's `id8` and `created_at` in the
   script's `PACKAGE_METADATA` literal, beside `package_filename`, `embed_model` and
   `embed_dimensions`, so a script separated from its package can still be traced.
5. **Exit codes:** `0` success, `2` bad usage, `3` API unreachable, `4` collection
   absent, `5` API returned an error.

   Three cases are less obvious than they look and are normative:

   - A **gateway status** (502/503/504) is `3`, not `5`. The reference deployment
     puts nginx in front of the API, so a stopped API answers with a gateway
     error rather than refusing the connection. Reporting that as "the API
     rejected your query" sends the user to debug a query when the fix is to
     start the stack.
   - A **timeout** is `3`, with its own message naming the elapsed limit. It is
     not a connection failure and must not be reported as one.
   - A **404 without the error envelope** is `5`, not `4`. Only a body carrying
     `error.code == "COLLECTION_NOT_FOUND"` means the collection is absent; a
     bare 404 means something else answered, usually a mistyped `--api-url`.
6. **Legible failures.** Unreachable API, missing collection and a non-200
   response each produce one sentence naming the cause and the next step — not a
   traceback.

### 5.2 Generation is conditional

The exporter generates `retrieve.py` only when the collection has saved
retrieval settings (§3.1, `retrieval_configs/<collection>.json`). Without them it
MUST omit `retrieve.py` and record `"retrieve_script": false` in the manifest and
in the export job. A script carrying API defaults
while claiming to carry the corpus's tuned parameters is worse than no script,
because nothing signals the discrepancy.

---

## 6. Export and Import

Both are long-running and both follow the existing job-and-poll pattern used by
`/ingest/upload`.

**Who may call them (#25).** `POST /export`, `GET /export/job/{job_id}`, `POST /import`,
`GET /import/job/{job_id}`, `GET /packages` and `GET /help/transfer` need the Developer role or
higher; without a session they answer `401 AUTH_REQUIRED`, and for an End User `403 FORBIDDEN`
(SPECIFICATIONS.md §3.1.8). A `with-sources` package carries the original documents, so any
Developer can take every document out of a collection.

### 6.1 Export

`POST /export` with `{"collection": "<name>", "include_models": false}` → `202`
and `{"job_id": "..."}`. `GET /export/job/{job_id}` reports progress and, on
completion, the written filename.

- `encryption` (#676): `"key"` (the default), `"passphrase"` with a `passphrase`
  (12 to 1024 characters; one outside those bounds is refused `422
  INVALID_PARAMETER` before any job, without being echoed), or `"none"`, refused
  `400 ENCRYPTION_REQUIRED` in LAN mode. Left out, a request with a passphrase is a
  passphrase export (#27) and one without is a key export (§4.6). The job reports
  `encrypted`, `encryption` and a key export's `key_filename`, and never holds the
  passphrase or the key.

- Export of a collection that does not exist fails immediately with
  `COLLECTION_NOT_FOUND`, before any job is created.
- When Weaviate can't be read to check whether the collection exists, the export
  fails with HTTP 503 `SERVICE_UNAVAILABLE` before any job is created; `detail` is
  `{"collection": "<name>"}`. The cause is logged, not returned (#366).
- The requested name is first replaced by the name as stored, its first character
  upper-cased (`SPECIFICATIONS.md` §3.1, #372), so `policies` exports `Policies`
  with its retained originals and gold-standard sessions. Originals and sessions
  saved under the lowercase spelling before #372 are not migrated and are not
  included.
- Only one export per collection may run at a time, whichever first-letter spelling
  each request uses (#372); a second request while one is
  in flight fails with `EXPORT_IN_PROGRESS`, naming the running `job_id`. Two
  concurrent exports would race on the temporary file described below. A request
  that arrives while that export is still storing its first record waits for it,
  at most 30 s, so the named `job_id` can always be read; if that start is
  cancelled instead, or its record write fails, the request starts its own
  export (#326, #347). If it is still storing that record after 30 s, the
  request fails with `EXPORT_STARTING`, with no `job_id`, and can be retried
  shortly (#338). Once `GET /export/job/{id}` reports a terminal status, that
  export's slot is free, so a new export of the collection is accepted (#1162).
- The package is written to `/app/exports` (host `./exports`), never streamed.
- Chunks are read with `include_vector=True`, paged, so memory does not scale
  with collection size.
- Export MUST refuse `EMBEDDING_MISMATCH` before reading chunks or publishing a
  package when the collection’s stored embedding model differs from this instance
  or its vectorizer configuration is unsupported. Re-embed into a supported
  collection with this instance’s model before exporting. `collection.json` and
  the manifest bind vectors to that stored model.
- Failed export jobs expose typed package refusal fields `error_code` and
  `error_detail`, alongside the human-readable `error`. An export whose build is
  cancelled ends `failed`, with an `error` saying it was cancelled before it
  finished and to start it again, never staying `running` (#521). Its `error_code`
  and `error_detail` stay `null`: there is no dedicated code. An export whose task
  is cancelled before its worker starts ends `failed` the same way, with its
  collection's export slot and delete registration released first (#529); one
  whose task fails with an error before its worker starts is settled the same
  way, with an `error` giving that error's type and message (#926).
- Export holds the collection's writer guard, the lock its ingest, tuning and
  import writers share, for its whole run, from before the settings and chunks are read until the archive
  is renamed into place, so the chunks and retained sources come from one point
  in time (#509). The job reads `queued` while it waits for the guard. Guarded
  writes to that collection wait for the export, as they wait for any other
  guard holder: ingest, re-ingest and tuning jobs stay `queued`, a replace-import
  waits before its conflict check,
  gold-standard generation answers `409 COLLECTION_BUSY` after its one-second
  wait, and a delete is refused as for any active job. An export never blocks
  queries, unguarded saves (§4.2), or anything for another collection. The build
  runs off the event loop.
- Writing is atomic: build under a temporary name in the same directory and
  rename on success, so a partial file is never mistaken for a package.

### 6.2 Import validation order

`POST /import` with `{"filename": "<name in ./exports>", "on_conflict": "..."}`
→ `202` + `job_id`.

A package whose filename ends in `.tar.gz.age` is encrypted, and its age header
says which secret it needs (#676). A key package needs `"key"`, its key file's
text: without one the request is refused `400 KEY_FILE_REQUIRED`, and a `key` that
isn't an age key file `400 KEY_FILE_INVALID`. A passphrase package needs
`"passphrase"`: without one the request is refused `400 PASSPHRASE_REQUIRED`, as
is an encrypted file whose header can't be read and that comes with no secret. A
secret sent for any other package is refused `400 PASSPHRASE_NOT_EXPECTED` or
`400 KEY_FILE_NOT_EXPECTED`. All are decided by the filename and the header before any
job is created (#27). The job reports `encrypted` and `encryption` and never holds
the passphrase or the key.

Checks run in this order and stop at the first failure:

| # | Check | On failure |
|---|---|---|
| 1 | File exists and is a readable `.tar.gz`; for a `.tar.gz.age` package, it has a valid age header and decrypts with its secret: the key file for a key package (one `X25519` stanza, the default) or the passphrase for a passphrase package (one `scrypt` stanza) (§4.6) | `PACKAGE_UNREADABLE`; `DECRYPT_FAILED` for a wrong key or passphrase, damaged or truncated encrypted data, or a work factor above 20; `PACKAGE_TOO_MANY_MEMBERS` or `PACKAGE_TOO_LARGE` over the extraction caps below (#317) |
| 2 | `manifest.json` present, `package_format` understood | `PACKAGE_FORMAT_UNSUPPORTED` |
| 3 | Every `files` key is a normalised relative path inside the package, and every `files` digest matches | `PACKAGE_CORRUPT`, naming the file (`manifest.json` for a key outside the package) |
| 3a | Retained-source index names only valid digest identities and matching regular blobs; every chunk's `source_sha256` is `null` or a digest of that index (#509) | `PACKAGE_CORRUPT`, naming `sources/index.json`, or `chunks.jsonl` and the line for a chunk's digest |
| 4 | **Embedding model and dimensions match this instance** | `EMBEDDING_MISMATCH` — refuse |
| 4a | Every evaluation sidecar has a valid session schema, generated session ID, matching collection and unique identity within the package; the local session storage directory is a regular directory inside the upload directory | `PACKAGE_CORRUPT`, naming the sidecar |
| 4b | Optional retrieval settings are a JSON object satisfying the API save schema, normalized with its defaults and numeric conversion | `PACKAGE_CORRUPT`, naming `retrieval_config.json` |
| 4c | Optional ingest settings are a JSON object satisfying the API save schema, except the chunk bounds, normalized with its defaults and numeric conversion | `PACKAGE_CORRUPT`, naming `ingest_config.json` |
| 4d | Optional answer settings are a JSON object satisfying the API save schema, in a regular file (#1106) | `PACKAGE_CORRUPT`, naming `answer_config.json` |
| 5 | Collection name collision | resolved per `on_conflict` |

Check 1 for an encrypted package decrypts it as a stream into the tar reader:
each member is checked (no links, only files and directories, nothing outside
the work directory, no absolute path and no `..` component in its path) just
before it is extracted, and once the archive ends the rest of the file is read and
authenticated to its final chunk. No decrypted copy
of the archive is written. A file that is not an age passphrase file is
`PACKAGE_UNREADABLE`; a failure to decrypt is `DECRYPT_FAILED` with
`error_detail.reason` `passphrase`, `header` (the header MAC), `payload` or
`work_factor`. Either way nothing outside the job's work directory is touched,
and every later check reads the decrypted files exactly as for an unencrypted
package (#27).

Check 1 also caps what a package may expand to (#317), because a small `.tar.gz`
can otherwise fill the disk the job's work directory is on. Every member counts
as one entry, directories included, and so does every folder extraction would
make for it that no earlier member made: the missing parent folders of its path,
read as written. Each folder counts once; a directory member's own folder is its
entry. A member's header size is
added to a running total; for a member that isn't sparse that size is exactly
what extraction writes. A sparse file isn't allowed: extraction writes every
chunk of its map before truncating it to its size, so its size doesn't bound
what is written. The caps are API settings: `max_package_members` (env
`MAX_PACKAGE_MEMBERS`, default 100,000 entries) and `max_package_expanded_bytes` (env `MAX_PACKAGE_EXPANDED_BYTES`,
default 17,179,869,184 bytes = 16 GiB), set in `docker-compose.yml`. Exactly at a
cap is within it. Members are taken one at a time as their headers are read,
never collected first, and for each one: it is counted (over the member cap:
`PACKAGE_TOO_MANY_MEMBERS`), checked for links, type and path as above (a path
with a `..` component is refused even when it resolves inside the work directory:
tarfile makes the folders a path names as written, so a `..` could name folders
outside the work directory that are made and never removed, #597; an absolute
path is refused too, even one that leads into the work directory, since its folders
are named from `/`, #911), for a
negative header size, which would otherwise lower the total, and for a sparse file
(`PACKAGE_UNREADABLE`), then its new folders are counted (over the member cap:
`PACKAGE_TOO_MANY_MEMBERS`), then its size is added (over the size cap:
`PACKAGE_TOO_LARGE`). The first member to fail decides, and no header after it is
read. For a `.tar.gz` every header is checked this way before anything is
extracted, so a refusal extracts nothing; for a `.tar.gz.age` each member is
checked just before it is extracted, so a refusal leaves at most the cap's bytes
in the job's work directory, which the job removes. The messages are
`'<file>' holds more than 100,000 entries, the most a package may hold
(MAX_PACKAGE_MEMBERS), so nothing from it was imported.` with `detail`
`{"limit": 100000}`, and `'<file>' expands to more than 16,384 MB when unpacked,
the most a package may expand to (MAX_PACKAGE_EXPANDED_BYTES), so nothing from it
was imported.` with `detail` `{"limit": 17179869184, "member": "<member that went
over>"}` (each with the configured cap; a cap that isn't a whole number of MiB is
given in bytes). There is no per-member cap: the total bounds every member.

Before a member is counted, the header records tarfile reads for it are bounded
as they are read (#908): GNU long-name and long-link records, PAX extended and
global headers, old GNU sparse extension blocks and a PAX 1.0 sparse map, which
tarfile would otherwise read whole, whatever size they declare. Everything read
for a member beyond its own 512-byte header block counts. A read that would take
one member's records over 65,536 bytes is refused, unread, as
`PACKAGE_UNREADABLE` with the message `Package contains an entry with more than
65,536 bytes of archive header records (long names, PAX records or a sparse map),
which is not allowed.` and `detail` `{"limit": 65536}`; a read with no size is
refused the same way. A read that would take the package's records, added up over
its members, over 2,048 bytes for each entry `max_package_members` allows
(204,800,000 bytes by default; twice what this project's writer uses per member)
is refused as `PACKAGE_UNREADABLE` with `'<file>' has more than 204,800,000 bytes
of archive header records (2,048 for each entry MAX_PACKAGE_MEMBERS allows), so
nothing from it was imported.` and `detail` `{"limit": 204800000}` (with the
configured cap). A global PAX header that sets any record is refused as
`PACKAGE_UNREADABLE`, `Package contains a global PAX header, which is not
allowed.`, with `detail` `{"member": "<the member after it>"}`: tarfile would keep
its records for the rest of the archive and copy them into every later member.
Then the member's name and link name, as UTF-8 bytes, are added to the package's
total of names (#1050): tarfile keeps every member it reads, so a total over
1,024 bytes for each entry `max_package_members` allows (102,400,000 bytes by
default; this project's writer names are at most 845 bytes) is refused as
`PACKAGE_UNREADABLE` with `'<file>' has more than 102,400,000 bytes of member
names (1,024 for each entry MAX_PACKAGE_MEMBERS allows), so nothing from it was
imported.` and `detail` `{"limit": 102400000}` (with the configured cap). The
package listing reads headers with the same bounds (#1050), and counts entries
as check 1 does, refusing a package over `max_package_members` as
`PACKAGE_TOO_MANY_MEMBERS` (#1053).
Exactly at a bound is within it. A member's parsed PAX records are not kept once
tarfile has applied them to its fields. As for the caps above, the first failure
decides and no header after it is read.

Check 3 checks every `files` key before it hashes anything (#371). A key that is
empty, absolute, has a `..` component, isn't in normalised form (`./a`, `a//b`,
`a/`) or resolves, links followed, to the package directory itself or outside it
is refused as `PACKAGE_CORRUPT` with `detail` `{"file": "manifest.json"}`; the
message and `detail` carry neither the key nor any digest, so a package can't
make import hash, or report the digest of, a file outside it.

Check 3a runs before embedding-model checks and all live mutation. It reads
`chunks.jsonl` once: a chunk whose `source_sha256` is not `null` and is not a
digest of the validated source index (any non-null value when the package has no
index) is refused with `detail` `{"file": "chunks.jsonl", "line": <n>}` (#509). Check 4b runs before model installation, collection creation/replacement, recovery
ownership, or sidecar publication. Keep its normalized snapshot for restoration;
do not reread unvalidated settings after building the collection. Rebind the
collection to the actual import target. Missing fields retain API defaults,
valid historical `ef` values are preserved, and unknown fields are ignored as
on API saves. A legacy integer `ef` outside 16–512 (§3.1) is restored as `null`,
and the completed job notes it. A missing settings file remains supported.
Invalid JSON, non-object settings, invalid enum values, booleans in numeric fields
(including `ef`), other out-of-range values, and non-finite alpha are refusals in
every conflict mode.

Check 4c applies the same rules to `ingest_config.json` (#510), with the
`POST /ingest/config` save schema. It runs right after check 4b, before the same
mutations, and its normalized snapshot, rebound to the actual import target, is
what restoration publishes; the package file is not read again. Missing fields
retain API defaults and unknown fields are ignored. The chunk bounds don't apply:
a `chunk_size` or `min_chunk_size` saved before them (`SPECIFICATIONS.md` §8) is
restored as it is, never clamped, so `chunk_size` only has to be an integer of at
least 1 and `min_chunk_size` one of at least 0. A missing settings file remains
supported. Invalid JSON, non-object settings, a non-regular file, an unknown
`chunking_strategy`, booleans or non-integers in the size fields, a negative
`chunk_overlap`, a `similarity_threshold` outside 0-1 or not finite, and a
`chunk_overlap` not smaller than `chunk_size` for `overlap` or `language` are
refusals in every conflict mode, with the message `Invalid ingest settings.`.
Without this check such a package imported as `completed` and left the
collection's chunking configuration unreadable.

Check 4d does the same for `answer_config.json` (#1106), with the `POST
/answer/config` save schema and the message `Invalid answer settings.`, which never
repeats their text. Unlike the other two kinds, the settings are saved when a
collection is created and before its first chunk, for the staging copy as for the
target, bound to its name; with no file in the package, any left under that name are
removed at the same point. So neither ever answers from the package's chunks without
the package's rules or with an older collection's. Nothing is saved or removed when
the create fails, and a failed build removes them with the collection it built. A
completed import's `notes` say that the package brought answer settings, with the
target's name and never their text (#1158).

The added dates (#1108) are read from `added_dates.json` (§4.2) when the manifest lists it, and set
on the chunks by `source_file` as they are stored. An `added_at` in a chunk's `properties` is
ignored. A bad date never refuses the import: an entry that isn't a real time in the exact format is
left out, and a file over 16 MiB, or that isn't a JSON object, gives no dates; the job's `notes` say
so. A wrong digest or a missing file is `PACKAGE_CORRUPT`, as for any listed file.

Check 4a runs before bundled-model installation, collection creation/deletion,
or restoring any sidecar. All sessions MUST be preflighted together, including
later files, and the validated snapshots used for restoration. Invalid JSON or
metadata is a refusal, not a skipped session. Session IDs use the locally
generated `gs_[0-9a-f]{8}` grammar; malformed IDs are refused, never rewritten.
A well-formed ID that is already used locally is kept as import provenance and
the restored session gets a new local ID (`SPECIFICATIONS.md` §3.1.5). The
persistence boundary also enforces resolved-path containment and refuses
redirected storage directories and non-regular destinations. Archive extraction
accepts only regular files and directories, so special members cannot block a
later metadata read. Existing review work remains unchanged on validation
failure, including `replace`. Optional legacy progress fields retain their
existing defaults, and historical validity metadata is preserved. A restored
session's `persistence_error` is removed: a write failure on the source system
says nothing about this instance's storage.

Startup loading, collection flagging and export use the same session-record
validation. Invalid legacy files (including filename/identity mismatch) remain
untouched on disk with diagnostics and are excluded from the active cache and
exports. They MUST NOT abort flagging after a collection has been deleted.

Check 4 is a refusal, not a warning. Vectors from a different model are
meaningless rather than merely different, and a collection built from them
answers every query confidently and wrongly. The error MUST name both models and
both dimension counts, in the message and in `detail` (`package_model`,
`package_dimensions`, `instance_model`, `instance_dimensions`). This instance's
count comes from an embedding call; when Ollama can't answer it, the import is
still refused, `instance_dimensions` is `null` and the message says the count
couldn't be read. A refused package is not re-embedded, whatever its fidelity, so
the error offers no re-embedding: the remedy is an instance running the package's
model, or a re-export from one (#390).

### 6.3 Bundled models

`include_models` defaults to `false`. When `true`, `models/` contains the
**embedding model and the answer LLM named in the manifest** (`llm` and
`answer_llm`; the build LLM is never bundled, #671), as the Ollama manifest and
blob files required to serve them, in a folder per name and tag,
`models/<name>/<tag>/` (a name with no tag has tag `latest`):

```
models/
├── nomic-embed-text/
│   └── latest/
│       ├── manifest.json      the Ollama manifest, verbatim
│       └── blobs/
│           └── sha256-<hex>   config and layer blobs it names
└── llama3.1/
    └── 8b/
        ├── manifest.json
        └── blobs/
            └── sha256-<hex>
```

Blobs are resolved **through each model's manifest**, never by copying the blob
store: the store is shared by every model on the machine, so a naive copy would
bundle unrelated weights. Ollama writes blob filenames with a hyphen
(`sha256-<hex>`) while manifests reference them with a colon (`sha256:<hex>`).

Every model file appears in the package manifest's `files` map and is digest
verified on import like any other file.

A model is bundled whole or not at all. If any of its files can't be copied,
the files of that model already copied are removed from the package and from
`files`, and a warning names the model (#449). Import takes a model with a
`models/<name>/<tag>/manifest.json` as bundled, so a partly copied model must
never be left behind. A model used for both embedding and the answer LLM is copied
once; the two are compared by name and tag, so `x` and `x:latest` are one
model (#494).

Two tags of one name (an embedding model `foo:a` and an answer LLM `foo:b`) are both
bundled, each in its own folder (#487). Import uses a folder only for the name
and tag it holds: a package that bundles `bar:x` doesn't bundle `bar:y`, so an
instance whose answer LLM is `bar:y` gets the "absent, not bundled" outcome below,
never `bar:x`'s files under the name `bar:y`.

Packages built before #487 put a model in `models/<name>/`, without the tag.
Import reads such a folder's tag from the package manifest: when
`embedding.model` and `llm.model` name exactly one tag of that name, the folder
holds that tag. When they name two tags of it, the two models shared the
folder and one overwrote the other's manifest, so the folder counts as not
bundled for either. An instance from before #487 that imports a newer package
doesn't find its models, and gives its "absent, not bundled" outcome.
`package_format` didn't change for it.

**The API service must mount the Ollama model volume** (`ollama_models:/ollama`)
for any of this to work. Installing a model means writing its exact manifest and
blobs: offline there is no registry to pull from, and rebuilding the model
through Ollama's HTTP API would reconstruct its template, params and license
from the config blob — a reproduction, not the model that produced the vectors.
Where the volume is not mounted, export records a warning and bundles nothing,
and import reports that models were not checked rather than assuming.

The embedding model is the one that matters: vectors are meaningless without the
model that produced them. The answer LLM is included for completeness so a
package can stand alone to answer questions, and is the larger share of the
package's size; the build LLM, which only prepares documents and writes gold
standard pairs, is not (#671).

On import, "the LLM" below is this instance's answer LLM (`ANSWER_LLM_MODEL`,
else `LLM_MODEL`); the build LLM is neither checked nor installed (#671):

| Target state | Behaviour |
|---|---|
| Model present and its files match their checksums | skip; do not overwrite. A target's existing model is assumed deliberate |
| Model present but a file is missing or doesn't match its checksum | embedding model: fail with `MODEL_INTEGRITY_FAILED`, naming the model and saying to restore or re-pull it. LLM: note it on the import and continue. Never overwrite it: blobs are shared, and replacing one could affect other models |
| Model absent, package bundles it | install into the `ollama_models` volume, then verify it appears in `ollama list` before proceeding. If Ollama doesn't report it: the embedding model fails `EMBEDDING_MODEL_MISSING`, the LLM `IMPORT_FAILED`. If Ollama can't be reached, either fails `IMPORT_FAILED`, saying so rather than calling the model missing |
| Model absent, package does not bundle it | fail with `EMBEDDING_MODEL_MISSING`, naming the model and stating that it must be pulled or a `with-models` package used |
| Namespaced model name (`user/model`) | it has no path in the model store, so it can't be checked or installed from a package. If Ollama reports it, note that its files weren't checked and continue. If not: the embedding model fails `EMBEDDING_MODEL_MISSING`, saying to pull it; the LLM gets a note. If Ollama can't be reached, the embedding model fails `IMPORT_FAILED`, saying so rather than calling the model missing; the LLM gets a note |
| Model tag shaped like an interrupted install's temporary copy (`<tag>.<8 characters>.partial`, #982) | it has no path in the model store either, and is handled as a namespaced name, except that every note and error says the tag has that shape and to use another tag, never to pull it (#992) |

**With an external Ollama** (`RAG_EXTERNAL_OLLAMA=true`, SPECIFICATIONS §2.7,
#673) rag-docker runs no Ollama of its own and never writes to the one it uses,
which may be shared with other apps. No model store is read or written, whatever
is mounted (`store_available()` is false):

- export with `include_models: true` is refused before any job, **400
  `MODELS_NOT_EXPORTABLE`**; export without models is unchanged;
- import and the loader check the embedding model and the answer LLM through
  Ollama (`/api/tags`, by exact `name:tag`) and install nothing, bundled or not:
  the embedding model present is a note; absent, `EMBEDDING_MODEL_MISSING`, saying
  to run `ollama pull <name:tag>` on the Ollama host; Ollama unreachable,
  `IMPORT_FAILED`; the answer LLM absent or unchecked is a note. A package that
  bundles models gets the note that they aren't installed. The embedding model
  and dimensions check (§6.2) is unchanged.

`EMBEDDING_MODEL_MISSING` is distinct from `EMBEDDING_MISMATCH` (§6.2): one means
the target has nothing to embed with, the other means it has the wrong thing. The
remedies differ, so the errors must too. `MODEL_INTEGRITY_FAILED` is a third case:
the model is there but damaged, so pulling a model the user already has is not the
fix; restoring or re-pulling it is.

Blobs are written before the manifest. The manifest is what makes Ollama
consider a model present, so writing it last means an interrupted install leaves
unreferenced blobs rather than a model that cannot be served. Each referenced
address must be `sha256:` plus 64 lowercase hex digits. Import stream-hashes
bundled bytes and existing shared bytes against that address before publishing
any manifest. A matching filename alone is not evidence of matching bytes.
Healthy existing blobs are reused without replacement. A mismatched existing
blob is refused with an explicit integrity error; restoring that shared content
is an owner action, because automatic replacement could affect other models.
Model names and tags must be simple path components, and package/store paths
must remain under their roots without symlink components. A copied blob is
hashed again while writing a unique temporary file, then published atomically
without replacing a concurrently published blob. The captured, validated
manifest is written atomically last, after confirming every destination blob.
The installed-model check also verifies referenced byte hashes. Hashes prove
content consistency, not trusted model provenance or safe model parsing.

Because models are content-addressed, a model that travels in a package and is
installed on the target is **byte-identical** to the one that produced the
vectors, and Ollama reports the same model ID.

Bundling models does not change fidelity (§4.3), which describes source documents
only.

### 6.4 Conflict handling

`on_conflict` is required and has no default:

| Value | Behaviour |
|---|---|
| `abort` | fail with `COLLECTION_EXISTS` |
| `rename` | import as `<name>_imported_<id8>`; the new name is reported |
| `replace` | delete the existing collection and its sources, then import |

**Correction — the separator is an underscore, not a hyphen.** An earlier
revision specified `<name>-imported-<id8>`. Weaviate rejects that name with a
422: collection names must match `[A-Za-z][A-Za-z0-9_]*`. Verified against the
live server, along with two related facts that import relies on:

- Weaviate **capitalises the first character** of a collection name and stores
  it that way, so `policies` and `Policies` are the same collection. Collision
  checks MUST compare the canonical form or `abort` will miss a collision and
  the import will fail later, less clearly.
- Only the first character is normalised: `CASETEST` is a different collection
  from `Casetest`.

If the renamed target is also taken — which happens when the same package is
imported twice — a numeric suffix is appended (`..._2`, `..._3`, up to
`..._99`). If `<name>_imported_<id8>` and every suffix up to `_99` are taken, the
import fails with `COLLECTION_EXISTS`.

### 6.5 Atomicity

A failed new-target build MUST remove its partial collection. `replace` MUST
retain a verified recovery copy before deleting the original. There is no atomic
swap: a final create or write failure can leave the original name unavailable,
and the error MUST identify the retained incoming data.

All writers MUST check the supported completed-batch failure list after context
exit, then confirm the persisted UUID set, properties and vectors. Duplicate IDs,
partial acceptance and manifest count mismatches MUST fail. Supplied vectors are
compared by their float32 encoding; generated vectors must be finite and nonempty.
`chunks_written` and ingest stored counts represent confirmed objects, not enqueue
attempts; ingest's `chunks_submitted` and `chunks_accepted` are the unconfirmed
counts, reported beside them (#302). Verification MUST stream records with disk-backed UUID/property/vector
fingerprints rather than retain a full decoded corpus in memory. Failed ingestion
MUST remove only UUIDs generated by that attempt; cleanup failure MUST preserve
the original error and explicitly report that accepted chunks may remain.

**Correction — "promote" is not available.** An earlier revision required
building into a temporary collection and renaming it on success. **Weaviate has
no rename**: `client.collections` exposes create, delete, exists, get, list_all
and export_config, and `config.update` cannot change a name (verified against
weaviate-client 4.23.1). The guarantee is therefore met differently depending on
whether anything is at risk:

| `on_conflict` | Strategy |
|---|---|
| `abort` | Fails before any build if the name is taken, so the build target is always new. Built directly; deleted on failure. |
| `rename` | The target name is new by construction. Built directly; deleted on failure. |
| `replace` | Built into `<name>__importing_<operation-id>` first. Only once that succeeds is the existing collection deleted and the real one built. |

`replace` therefore performs **two insert passes**. That is the cost of a
non-destructive replace in a database that cannot rename, and it is paid only
when there is an existing collection to protect.

If the second pass fails, the staging collection MUST be kept and named in the
error, so the imported data is recoverable rather than lost. It MUST NOT be
named when the staging build itself failed — there is nothing there to recover,
and pointing the user at a collection that does not exist is worse than silence.

A cancellation of the import job (`asyncio.CancelledError`) is handled as a
failure: the partial collection is removed (one whose removal fails keeps its
marker for the startup sweep, §6.5.1), a retained copy is named in the error with
`recovered_as` and `sidecar_snapshots`, and the job reads `failed`
`IMPORT_FAILED` with "CancelledError: the import was cancelled before it
finished. Start the import again." (#871). An import whose task fails with an
error before its worker starts frees its package claim, then reads `failed`
`IMPORT_FAILED` with an `error` giving that error's type and message (#932).

### 6.5.1 Surviving a hard kill

The guarantees above rely on cleanup code running. A `SIGKILL`, an OOM kill or
`docker compose kill` skips it entirely, so the API MUST also repair the damage
at startup. Nothing can legitimately be mid-import before the app serves its
first request, which is what makes this safe.

| Left behind by | Detected at startup by | Action |
|---|---|---|
| Owned import/tuning scratch | a valid durable `collection_operations/<operation-id>.json` record with state `scratch` | delete the recorded scratch collection and its copied sidecars |
| Verified recovery | a durable record with state `recovery`, written before deleting the target | preserve the collection and all sidecars; log its identity and metadata snapshot directory |
| Interrupted tuning cutover | a `recovery` record with `cutover_pending: true`, written before tuning deletes its target | check once and delete nothing. A missing recovery collection or a failed backend read leaves the check pending. A missing target, or a target with the operation's `rag-tune:<operation-id>` description whose records don't match the recovery exactly, flags the collection's sessions `stale`; a matching complete target flags nothing; a target without that description is another instance and is left alone. The decision (`complete`, `stale` or `other-instance`) is recorded (`cutover_pending: false`, `cutover_checked`) and never checked again |
| Successful/intentional cleanup interrupted by I/O failure | durable `cleanup` phase, written before deletion | retry only that authorized backend/sidecar/metadata cleanup until complete |
| Unowned marker-like name or unreadable ownership | insufficient ownership evidence | preserve; a substring or age is never deletion authority |
| New-target partial import | a small version-4 marker bound by SHA-256 to a compact SQLite expectation snapshot, and by a random instance token to the schema description (`rag-import:<token>`) the import gives the collection it creates | only for the collection carrying the marker's token: verify the full stored records and delete a proven mismatch. A collection without the token was created later under that name: keep it and retire the marker. Preserve on unreadable/legacy metadata or backend read failure. A version-3 marker carries no token and never deletes: in state `building` it is kept and logged; in state `cleanup` its cleanup is finished |
| Orphaned expectation snapshot | a `<32 hex>.sqlite3` file in the markers folder that no marker names | delete it; if any marker cannot be parsed, delete none |
| Extraction workspace (`import-*`, `rechunk-*` under `UPLOAD_DIR`) | the directory name prefix | delete the abandoned workspace; recovery sidecars are stored outside it |
| Interrupted export (#377, #423) | the name at the top of the folder: an `export-*` staging directory in `UPLOAD_DIR` (#549); in `EXPORTS_DIR`, a `.build-*` staging directory left by earlier versions and the `.<stem>.tar.gz.partial`, `.<stem>.tar.gz.age.partial` (#27) and `.<stem>.tar.gz.age.key.partial` (#676) temporary files | delete it only when it is the kind its name promises (a real directory, a regular file); a link with such a name is kept and no link is followed; completed packages and look-alike names are kept; a removal that fails is logged, and a sweep that fails as a whole is logged and startup carries on |
| Interrupted bundled-model install (#945, #969) | a `sha256-<64 hex>.<8 characters>.partial` file at the top of the model store's `models/blobs/`, the name an install's temporary blob copy has, and a `<tag>.<8 characters>.partial` file at the top of a model's folder under `models/manifests/registry.ollama.ai/library/`, the name its temporary manifest copy has (#969), only when rag-docker runs that store's Ollama (not with an external Ollama, #673) and the store is mounted | delete it when it is a regular file (a link is kept, never followed); real blobs, Ollama's other files, look-alike names, anything in a sub-folder and the real manifests are kept; a missing folder is not created; one that can't be removed is logged and kept, a model folder that can't be read is logged and the other folders are still swept (#982), and a sweep that fails is logged and startup carries on; a model tag of the `<tag>.<8 characters>.partial` shape is refused, so rag-docker never installs a manifest this would remove (#982) |
| Interrupted ingest, retrieval or answer settings save (#488, #1106) | a `.<name>.json.<8 random>.tmp` file at the top of `UPLOAD_DIR/ingest_configs/`, `UPLOAD_DIR/retrieval_configs/` or `UPLOAD_DIR/answer_configs/`, the name a save's temporary file has | delete it (a link is removed, never followed); the saved settings, other names and anything in a sub-folder are kept; one that can't be removed is logged and kept, a missing folder is not created, and a folder's sweep that fails is logged and startup carries on |
| Job record left `queued` or `running` | its file under `UPLOAD_DIR/jobs/<kind>/` | mark it interrupted: export, import and tune `failed` with `INTERRUPTED`, ingest `partial` (a file was stored) or `failed`; keep the newest 200 records per kind, at startup and while the API runs (only finished records are removed, #309). A job record never authorizes or blocks any cleanup above |

Recovery ownership is atomic and flushed before the destructive step. Cleanup
intent is also durable, so a failure after backend deletion does not leave a
phantom recovery record. Import markers are bounded metadata; expected identities
and SHA-256 fingerprints live in a separate integrity-bound SQLite snapshot, and
startup comparisons stream through a temporary index with a 1 MiB cache. Corrupt,
legacy or oversized metadata is preserved without authorizing backend deletion. Original
source bytes and ingest/retrieval configs are copied under the recovery collection
name; evaluation JSON is copied to the operation's metadata snapshot directory
without overwriting live session identity. An imported recovery also retains its
manifest and collection config. The error detail includes `recovered_as` and
`sidecar_snapshots`, the snapshot directory relative to `UPLOAD_DIR`
(`collection_operations/<operation-id>`); the absolute path appears only in the
server log. A recovery record remains preserved even if its backend
collection is later missing, since its sidecars may still be useful.

Tuning writes `cutover_pending: true` on its recovery record, flushed, before it
deletes its target, and creates the new target with the schema description
`rag-tune:<operation-id>`, so startup compares only the instance that operation
created. A failure the tuning job handles after cutover that leaves the original
unverified marks the sessions `stale` and records `stale` at once, so only a hard
kill, a failed marking or a failed decision write leaves the check for startup; a
reindex whose original verifies intact marks nothing (#263).

The owner can export the named recovery collection, inspect its metadata snapshots,
and intentionally recover or discard it. Automatic startup cleanup never discards
recovery data. For an intentional full discard in the API container, load the
identified operation record and call `collection_recovery.discard(record,
weaviate_client.get_client())`; this removes that recorded collection, its copied
sidecars and ownership metadata. Do not discard a record until its data is no
longer needed. Import never modifies or deletes the original package in `./exports`.

---

## 7. Tuning After Import

### 7.1 Available operations

`POST /tune/rechunk`, `POST /tune/reembed`, `POST /tune/reindex` and `GET /tune/job/{job_id}` need
the AI Engineer role; `GET /tune/{collection}`, which the Transfer page reads, needs Developer (#25,
SPECIFICATIONS.md §3.1.8).

| Goal | Requires | Mechanism |
|---|---|---|
| Change mode / `top_k` / `alpha` | nothing | per-request on `POST /query`; persist via §3.2 |
| Change index type or distance metric | nothing | rebuild collection, re-insert the same vectors |
| Change chunk size / overlap / strategy | `with-sources` | re-ingest from `sources/` |
| Change embedding model | `with-sources` preferred | re-embed; dimensions may change, so the collection is rebuilt |
| Add documents | matching embedding model | normal ingest |

### 7.2 Re-embedding a `chunks-only` package

Permitted, with a stated limitation: vectors are regenerated from stored chunk
text, so **chunk boundaries cannot change**. The API MUST reject a request that
combines re-embedding with new chunking parameters on a `chunks-only` collection
rather than silently ignoring one of them.

### 7.3 Gold-standard invalidation

Any operation that changes chunk identity — re-chunking, or re-embedding that
rebuilds the collection — MUST mark every gold-standard session for that
collection `stale`, recording why and when. Sessions are not deleted and are not
remapped: a wrong remap corrupts an evaluation baseline silently, which is worse
than an honest stale flag. Invalidation MUST cover both supported first-character
collection aliases without changing stored session provenance.

For identity-changing rebuilds, persist the flag after preparation succeeds but before deleting the live collection. A failure after cutover begins also marks history stale, including a failed reindex whose original collection may be missing or partial. A successful identity-preserving reindex keeps its existing validity semantics. This request-time validity barrier is separate from session persistence concurrency and durable collection recovery.

Re-ingesting a file whose name already has chunks replaces them (#22), which also
changes chunk identity: ingest marks the collection's sessions `stale` once per job, before
storing the first replacing file's chunks, and that file fails if the marking can't be
saved (`SPECIFICATIONS.md` §3.1.3). Ingesting new names marks nothing.

Changing only the index type or distance metric does **not** change chunk
identity, and MUST NOT mark sessions stale.

A successfully verified index/distance change preserves exact UUIDs, properties
and vectors, and MUST NOT mark sessions stale. Single-process application writers
share the collection guard through snapshot, replacement and final verification;
external backend writers remain outside it and an observed change is refused.
A stored vectorizer mismatch with the complete recreation configuration is refused before
staging, including unknown module options and property name/type/vectorization flags.
Complete replace-import workers hold the same target guard through conflict check,
cutover and sidecar restoration; their staging ownership is persisted before creation.
Staging-creation failures immediately discard only positively owned scratch. Verified staging and pre-cutover sidecars must survive an uncertain
cutover under durable recovery ownership. A failed delete that leaves exact

**Sessions are cached in memory as well as on disk.** Anything that writes a
session file directly, without going through the gold-standard service, will be
silently undone: the cache still holds the previous version and the next
flagging pass writes it back over the file. Import hit exactly this — a restored
session reverted to the orphaned state of the collection it replaced. Every
writer MUST go through the service.

### 7.4 Failed rebuilds

Before deleting the original, tuning MUST verify the staged rebuild and durably
retain its source/config/evaluation sidecars. Final-create, batch and verification
failures MUST report the recovery collection and preserve it across restart,
including chunks-only data. Cleanup may delete scratch while the original remains
safe, or delete recovery only after final persisted-record verification succeeds
or when a step fails before the original is deleted. If marking gold-standard
sessions stale fails at that point, the job fails `TUNE_FAILED`, says so and that
the original collection is unchanged, and the retained copy is discarded. Tuning
durably records its cutover intent before deleting the original (§6.5.1). A
failure after cutover that leaves the original unverified marks the sessions
`stale` and records that decision, so a restart doesn't flag them again. If the
cutover record itself can't be written, the job fails `TUNE_FAILED`, says so and
that the original collection is unchanged, and the retained copy is discarded
(#263). A cancellation of the rebuild runs the same reporting and stale marking
as a failure, and the job reads `failed` (#870).

The recovery copy never reads through a link (#881). Link entries in the
copied sources folder stay links, which the copy refuses on read as the
original does, so an outside file's bytes never become retained data. A
retained-sources folder, ingest or retrieval config, or gold-standard session
that is itself a link, dangling or not, is refused before the original is
touched: the rebuild fails, the original is kept, and the error names the path
relative to its volume, for example `goldstandard_sessions/<file>.json` (#886).

Re-embedding from stored chunk text and re-indexing read the collection a page
at a time and never hold it in memory (#583). Re-embedding streams the stored
chunk text into staging. Re-indexing first records the original's UUIDs and
property and float32 vector fingerprints in a disk-backed snapshot (§6.5), then
copies records a page at a time, from the original to staging and, after
cutover, from staging to the new collection; every readback check, including
whether the original is intact after a failed cutover, compares against that
snapshot.

Re-chunking, and re-embedding with chunking parameters, read the retained
originals one file part at a time (#312): each part is parsed, chunked and
inserted into staging before the next is read, so neither holds the new chunks
of the whole collection. Every check that needs no parsing, a retained original
missing from disk included, runs before staging starts; a parse failure, or a
rebuild that produces no chunks, fails before the original is replaced.

### 7.5 Weaviate unreadable at a tune route

A tune route that can't read Weaviate answers HTTP 503 `SERVICE_UNAVAILABLE` as a JSON
error, with `detail` `{"collection": "<name>"}`; the cause is logged, not returned. Two checks
can fail this way:

- **The existence check** (#349): `POST /tune/rechunk`, `POST /tune/reembed`,
  `POST /tune/reindex` and `GET /tune/{collection}` read Weaviate to check that the
  collection exists. No job is created and nothing is registered.
- **The re-chunk coverage check** (#340): `POST /tune/rechunk` and `POST /tune/reembed`
  with chunking fields read the stored chunks to check that there is something to rebuild
  (§13 E17), and `GET /tune/{collection}`, for a collection with retained originals, reads them to
  decide whether to offer re-chunking. For a start, no job is created and its guards are released.

A re-embed without chunking fields and a re-index don't run the coverage check. Try again
when Weaviate is available.

---

## 8. Lifecycle Rules

1. Deleting a collection deletes its sources, its ingest, retrieval and answer configs,
   and leaves its gold-standard sessions orphaned per rule 4 below.
2. Exports in `./exports` are never deleted automatically.
3. Import never modifies the package file.
4. **Replaced collections:** when `on_conflict=replace` removes an existing
   collection, its gold-standard sessions are **retained and marked orphaned**,
   and the import result reports how many. Silent deletion destroys evaluation
   work; refusing the import would block a legitimate operation over data the
   user may not care about. Reporting lets them decide afterwards.

---

## 9. Generated `README.md`

Every package contains one, generated from the manifest so it cannot drift:

- what this package is, its collection name, chunk and document counts
- the fidelity and what that permits and forbids
- the filename convention, and that the manifest is authoritative
- exact import steps for this package
- how to run `retrieve.py`, or why it is absent
- the embedding-model requirement, stated as a prerequisite
- the encryption section (`partials/encryption.md`, #27, #676): a `.tar.gz.age`
  package opens with its own key file (the default) or its passphrase, through
  import or `age -d`; neither can be recovered, and the key file or passphrase
  travels and is stored apart from the package; a `.tar.gz` package is **not
  encrypted** and may contain sensitive documents; decrypted or imported contents
  are plaintext again
- a line on how this package opens (its key file and `age -d -i`, its passphrase,
  or not encrypted), the file as delivered, and for an encrypted package the `key`
  or `passphrase` in the import request

---

## 10. Help Page

A new route `/help/transfer`, available to AI Engineer and Developer roles.

It MUST cover: what a package contains and omits; the naming convention;
both fidelity levels and why older collections are `chunks-only`; the
embedding-model rule; the tuning table from §7.1; how to run `retrieve.py`; and
where packages live (`./exports`).

The page and the generated `README.md` MUST be produced from one shared source.
This project has already found five places where documentation and implementation
drifted apart, three of them affecting the running UI.

**How this is done.** The shared blocks live in `api/templates/partials/` —
`encryption.md`, `fidelity_table.md`, `embedding_rule.md`, `naming.md`,
`contents.md` and `retrieve_usage.md`. Both `package_readme.md.tmpl` and
`help_transfer.md.tmpl` pull them in with `@@INCLUDE:<name>@@`, and the API
renders the help page on request rather than the UI holding its own copy. Editing
a partial changes the in-app page and the next package's README together.

`retrieve_usage` appears in a package README only when that package ships
`retrieve.py`; the help page always carries it.

---

## 11. Error Codes

All use the existing envelope, `{"error": {"code", "message", "detail"}}`.

| Code | Meaning |
|---|---|
| `PACKAGE_UNREADABLE` | missing or not a readable archive, or a `.tar.gz.age` file that is not an age passphrase file |
| `DECRYPT_FAILED` | an encrypted package could not be decrypted: wrong key or passphrase, damaged or truncated data, or a work factor above 20; `error_detail.reason` is `key`, `passphrase`, `header`, `payload` or `work_factor`; nothing is touched (#27, #676) |
| `PACKAGE_TOO_MANY_MEMBERS` | the package holds more than `max_package_members` entries (100,000 by default), directories included, implied ones too; `detail` `{"limit": <cap>}`; nothing is imported (§6.2 check 1, #317) |
| `PACKAGE_TOO_LARGE` | the package's members add up to more than `max_package_expanded_bytes` (16 GiB by default); `detail` `{"limit": <cap>, "member": <name>}`; nothing is imported (§6.2 check 1, #317) |
| `PASSPHRASE_REQUIRED` | HTTP 400 from `POST /import`: a `.tar.gz.age` package without a passphrase; no job (#27) |
| `PASSPHRASE_NOT_EXPECTED` | HTTP 400 from `POST /import`: a passphrase for a package that is not encrypted; no job (#27) |
| `KEY_FILE_REQUIRED` | HTTP 400 from `POST /import`: a key package without `key`; no job (#676) |
| `KEY_FILE_INVALID` | HTTP 400 from `POST /import`: a `key` that isn't an age X25519 key file; no job (#676) |
| `KEY_FILE_NOT_EXPECTED` | HTTP 400 from `POST /import`: a `key` for a package that is not encrypted; no job (#676) |
| `ENCRYPTION_REQUIRED` | HTTP 400 from `POST /export`: `encryption: "none"` in LAN mode; no job (#676) |
| `PACKAGE_FORMAT_UNSUPPORTED` | the package has no `manifest.json`, its manifest isn't valid JSON, or its `package_format` isn't an integer or is newer than this instance (§6.2 check 2); or the manifest's collection name, in the form Weaviate stores it (§6.4), isn't a usable collection name (`[A-Za-z][A-Za-z0-9_]*`), `detail` `{"name": "<the manifest's name>"}` |
| `PACKAGE_CORRUPT` | digest mismatch, a manifest `files` key outside the package (check 3), invalid retained sources or a chunk naming a source the package lacks (check 3a), or invalid evaluation-session metadata (check 4a); names the file |
| `EMBEDDING_MISMATCH` | model or dimensions differ; names both |
| `EMBEDDING_MODEL_MISSING` | target lacks the embedding model and the package does not bundle it |
| `MODEL_INTEGRITY_FAILED` | the embedding model is installed but a file is missing or doesn't match its checksum; names the model |
| `COLLECTION_EXISTS` | collision with `on_conflict=abort`, or `on_conflict=rename` finding no free name up to `..._99` (§6.4) |
| `COLLECTION_NOT_FOUND` | export requested for a collection that does not exist |
| `SERVICE_UNAVAILABLE` | HTTP 503: Weaviate can't be read to check whether the collection exists, from `POST /export` (#366) and from `POST /tune/rechunk`, `/tune/reembed`, `/tune/reindex` and `GET /tune/{collection}` (#349); or can't be read for the re-chunk coverage check, from `POST /tune/rechunk`, `POST /tune/reembed` with chunking fields and `GET /tune/{collection}` (#340). No job is created, `detail` is `{"collection": "<name>"}` and the cause is logged, not returned (§7.5) |
| `SOURCES_REQUIRED` | tuning needs retained originals covering every stored source file unambiguously; missing or ambiguous coverage is refused before staging; a collection none of whose retained names has stored chunks is refused before any job is created (HTTP 409) (#328) |
| `EXPORT_IN_PROGRESS` | concurrent export of the same collection |
| `EXPORT_STARTING` | HTTP 409: a concurrent export of the same collection is still storing its first record after 30 s; no `job_id`; retry shortly (#338) |
| `IMPORT_IN_PROGRESS` | HTTP 409 from `POST /import` for a concurrent import of the same package file (compared by its name in `./exports`), and an import job's failure when another import into the same target collection is running, whatever either job's `on_conflict`, with `error_detail` `{"collection": "<target>"}` (#391) |
| `TUNE_IN_PROGRESS` | concurrent tuning of the same collection |
| `COLLECTION_DELETING` | HTTP 409 for a new export or tune, and an import job's failure: a delete of the collection is in progress (SPECIFICATIONS.md §3.1.2; #302) |
| `TUNE_FAILED` | an unexpected error during a rebuild; the message carries the cause |
| `SOURCE_INDEX_INVALID` | HTTP 409: the retained source index is invalid, including one that can't be read or isn't JSON (#52); repair it before source-dependent tuning. Answered by the tuning options, and by a re-chunk or a re-embed with chunking parameters before any job is created (#389). Reindex and re-embed from stored chunks remain available. |
| `IMPORT_FAILED` | an unexpected error during import; the message carries the cause |
| `INTERRUPTED` | the API restarted while the export, import or tune job was queued or running; start it again (#23) |

---

## 12. Packaging and Offline Implications

- `docker-compose.yml` gains the `rag_sources` volume and an `./exports` bind
  mount on the api service.
- `package.sh` and `package-offline.sh` MUST include `exports/` as an empty
  directory and MUST exclude its contents — the same trap already hit with
  `ingest-inbox/`, where excluding the contents also dropped the directory.
- The offline bundle does **not** carry `rag_sources` or `weaviate_data`: it
  ships the system, packages ship the content. That separation is the point.

---

## 13. Acceptance Criteria

| # | Criterion |
|---|---|
| E1 | Ingesting a document leaves its bytes in `rag_sources/<collection>/<sha256>` with an `index.json` entry |
| E2 | Ingesting the same file twice stores one copy and records both logical names |
| E3 | Deleting a collection removes its source directory entirely |
| E4 | `GET/POST /retrieval/config` round-trips; the UI no longer writes `rag_query_config` to `sessionStorage` |
| E5 | Export produces a file matching the §4.1 pattern in `./exports` |
| E6 | Manifest digests match every file listed |
| E7 | A collection with sources exports `fidelity: with-sources`; a pre-retention one exports `chunks-only` |
| E8 | `python retrieve.py "question"` returns an answer with no third-party packages installed. The verify check proves retrieval rather than generated text: it checks exit 0 and the citation count (suite 15) |
| E9 | `retrieve.py --top-k 10` overrides the baked default |
| E10 | `retrieve.py` exits 3 with one sentence when the stack is down |
| E11 | Import into a clean instance reproduces chunk count and answers equivalently |
| E12 | Import refuses `EMBEDDING_MISMATCH` when the target uses a different embedding model, naming both models and both dimension counts, and offers no re-embedding (#390) |
| E13 | A truncated package fails `PACKAGE_CORRUPT` naming the file |
| E14 | `on_conflict=abort` fails; `rename` imports under a new name; `replace` succeeds |
| E49 | One import runs per target collection, whatever either job's `on_conflict`: a second import into a target another import holds, under either first-character spelling, fails `IMPORT_IN_PROGRESS` with `error_detail` `{"collection": "<target>"}` before any bundled model is installed and before the deleting and existence checks, builds and registers nothing, and leaves the holder's claim and in-progress marker in place; a `rename` competes for its new name, not the original; the target is free again once its import ends, completed or failed (#391, #492); the package and the target are both free before the job's terminal status is written, and only after its cleanup (#1161), by `test_import_guard.py` |
| E15 | Failed new-target builds remove partial collections; failed destructive replacement retains and names verified recovery data and sidecars |
| E16 | Re-chunking, re-embedding that rebuilds the collection, and failed destructive cutover mark sessions under both supported first-character collection aliases `stale`; the reported count includes both spellings, and stored provenance is unchanged |
| E17 | Re-chunking a `chunks-only`, partially retained or ambiguously retained collection (a name retained under more than one digest, or a name with more than one chunk set) fails `SOURCES_REQUIRED` before staging; re-embed with new chunking parameters uses the same coverage guard. A second name for the same retained content is covered: re-chunking emits one chunk set per (digest, name) pair, under the full logical name (#22). Only pairs whose name has stored chunks are rebuilt: a name the index lists without stored chunks is skipped, and the index keeps it (#311). When no listed name has stored chunks there is nothing to rebuild: the tuning options don't offer re-chunking and say why, and the request is refused up front, HTTP 409 `SOURCES_REQUIRED`, with no job (#328); a Weaviate error during that check answers HTTP 503 `SERVICE_UNAVAILABLE`, with no job (#340); the coverage refusal's `error_detail.uncovered_source_files` names at most 10 files, the first in sorted order, and `uncovered_source_files_omitted` counts the rest (#208), by `test_reingest.py`'s `test_the_coverage_refusal_names_at_most_ten_files` and `test_the_coverage_refusal_cap_boundary`, and live by suite 05's `Mixedsources` check |
| E18 | `replace` reports the number of orphaned sessions |
| E19 | Package `README.md` states the collection name, fidelity and file name as delivered, and carries the encryption section (the "Encryption" heading, the `.tar.gz.age` form and that a `.tar.gz` package is not encrypted) (#27) |
| E20 | `docker compose up -d` still starts five services, with `./exports` mounted |
| E21 | Importing a `with-models` package into an instance lacking the embedding model installs it and it appears in `ollama list` |
| E22 | Importing a package without bundled models into such an instance fails `EMBEDDING_MODEL_MISSING` |
| E23 | A digest-valid package with malformed evaluation metadata fails `PACKAGE_CORRUPT` before model installation, collection mutation or sidecar restoration; existing review work remains unchanged |
| E24 | Export, edit original, rename-import twice: all three session identities retain independent review/export state and reported import provenance |
| E25 | With the embedding endpoint unavailable, reindex changes the physical index while preserving exact UUIDs/properties/vectors; completed jobs leave retained evaluation sessions unchanged; same-process ingestion is serialized, incompatible vectorizers are refused, and uncertain cutover retains durable recovery |
| E26 | Importing when the installed embedding model's files don't match their checksums fails `MODEL_INTEGRITY_FAILED`, leaves the model's files untouched and says to restore or re-pull it |
| E27 | With a namespaced answer LLM (`LLM_MODEL` with `ANSWER_LLM_MODEL` unset, `user/model`), an import of a package without bundled models succeeds and notes the model |
| E54 | A model tag shaped like an interrupted install's temporary copy (`<tag>.<8 characters>.partial`) is handled as a namespaced name: Ollama is still asked, with the same error codes and details. Every note and error says the tag has that shape and to use another tag, never that it is namespaced or to pull it (#992, #997): reported by Ollama; the embedding model absent; the optional answer LLM absent; the embedding model, and the optional answer LLM, when Ollama can't be reached, by `test_model_bundle.py`'s `test_temporary_copy_tag_*` tests |
| E28 | Digest-valid malformed retrieval settings are refused before live mutation in all conflict modes; valid historical settings round-trip, a legacy out-of-range integer `ef` imports as `null` with a note, and generated script defaults/metadata remain encoded typed literals. On export, a saved legacy out-of-range integer `ef` is written to the package as `null` with a warning and the saved settings are left alone; other invalid saved settings fail the export before any chunk is read, with an error naming the failing fields and the Retrieval page, and no package is published |
| E29 | An imported source index with a non-digest identity or linked/mismatched blob fails `PACKAGE_CORRUPT` before live mutation; export and re-chunking refuse unsafe retained-source paths; import and replace-mode recovery ignore unindexed source blobs; invalid-index tune options return `SOURCE_INDEX_INVALID`, and an invalid-index re-chunk or re-embed with chunking parameters is refused with HTTP 409 `SOURCE_INDEX_INVALID` before any job is created (#389), while record-only tuning still works; missing-blob exports pass import preflight, with `null` for the chunks of the missing blob; a chunk whose non-null `source_sha256` isn't in the package's source index fails `PACKAGE_CORRUPT` naming `chunks.jsonl`, before live mutation (#509); a chunk whose file name the index lists under more than one digest exports `null`, even when only one of those blobs is on disk, and so do its parts; a `chunks.jsonl` line that isn't valid JSON fails `PACKAGE_CORRUPT` naming its line; check 3a's refusal comes before check 4c's when both fail, and bad ingest settings are still refused when the chunks resolve (#520); a re-embed, re-chunk or re-index keeps link entries as links in its recovery copy and refuses a linked retained-sources folder, config or gold-standard session before cutover, naming its path (#881, #886) |
| E30 | Export refuses `EMBEDDING_MISMATCH` before streaming/bundling when the stored collection model is unknown, named-vector, or differs from the configured model; vectors are never relabeled from current environment settings |
| E31 | Export, import and tune job records survive an API restart: a completed export reads back unchanged, and an export interrupted by the restart answers `200` with `status: failed`, `error_code: INTERRUPTED` and its `chunks_written` kept; an import interrupted by the restart answers the same (#309); tune likewise, by `test_jobstore.py` |
| E32 | Re-ingesting a changed file replaces its chunks and its retained source: one digest names it and the replaced blob is gone; re-chunking afterwards brings back only the new version, under each of its names (#22) |
| E33 | An import whose manifest `files` map lists a key outside the package (an absolute key or a `..` key), with the outside file's real digest or a wrong one, fails `PACKAGE_CORRUPT` with `detail` `{"file": "manifest.json"}` and nothing else; the job reveals neither the outside path nor its digest, and no collection is created (#371) |
| E34 | A model is bundled whole or not at all: when any of its files can't be copied, none of its files stay in the package or its `files` map, it is left out of `bundled_models`, and a warning names it, while another model before or after it is still bundled whole; when every model fails, the package has no `models/` folder and `models_bundled` is false. A model named for both embedding and the LLM, compared by name and tag (`x` and `x:latest`), is copied once (#449, #494), by `test_retrieval_import.py` |
| E35 | Digest-valid malformed ingest settings (invalid JSON, a non-object, a wrong type or an invalid value) are refused `PACKAGE_CORRUPT`, naming `ingest_config.json`, before live mutation in all conflict modes, leaving the existing collection's settings unchanged; valid settings, including ones with missing or unknown fields, numeric strings and a `chunk_size`/`min_chunk_size` from before the chunk bounds, import and `GET /ingest/config/{collection}` returns them for the import target (#510), by `test_retrieval_import.py` |
| E52 | Saved ingest settings (#515): an export of a collection whose saved settings are invalid (JSON that isn't an object, a wrong type or an invalid value, as for E35) fails before the collection's configuration or any chunk is read, with an error naming the collection, the failing field and the Chunking Configuration page, publishes nothing and leaves the saved file unchanged; valid saved settings, including missing or unknown fields, numeric strings, a saved `is_default` and a `chunk_size`/`min_chunk_size` from before the chunk bounds, are packaged as validated and import check 4c accepts them unchanged; a saved file that isn't JSON is left out of the package. `GET /ingest/config/{collection}` answers the defaults with `is_default: true` and a logged warning for a saved file that isn't an object, has a wrong-typed field, a non-finite `similarity_threshold` or an `is_default` key, serves values of the right type as saved, and a valid save then replaces the file, by `test_retrieval_import.py` and `test_api_paths.py`, and through the export job on the stack by `ingest_settings_export.py` (#919) |
| E53 | External Ollama (#673): with `RAG_EXTERNAL_OLLAMA=true`, export with `include_models: true` answers `400 MODELS_NOT_EXPORTABLE` before the collection is looked up, and without models goes on as before; import's model check reads no model store (`installed_state`, `install_model`, `is_installed` and `export_model` are never called, and `store_available()` is false with a store mounted), reports a present embedding model and answer LLM as notes, refuses a missing embedding model `EMBEDDING_MODEL_MISSING` naming `ollama pull <name:tag>` on the Ollama host, bundled or not, notes a missing answer LLM, fails `IMPORT_FAILED` when Ollama can't be reached, and notes that a package's bundled models aren't installed, by `test_external_ollama.py` (`ImportTests`, `ExportTests`); live, suite 26 in a `stack.sh run --external-ollama` |
| E36 | An export holds its collection's writer guard for its whole run: a re-ingest that tries to commit mid-export waits, and the package holds the old chunks with the old source bytes, every non-null `source_sha256` naming a blob in it; gold-standard generation is refused `COLLECTION_BUSY` and guarded writers wait meanwhile; an export started while another writer holds the guard reads `queued`; the guard is released when the export completes, fails or is cancelled (#509); a cancelled export ends `failed` with an `error` saying so and `error_code` `null`, and the cancellation still propagates (#521); it frees its one-export slot and its delete registration, the registration ended before the status turns terminal, and an export whose task is cancelled before its worker starts ends `failed` the same way with its slot and registration freed (#529), as does one whose task fails with an error before its worker starts, its `error` giving that error's type and message (#926); an export blocks only its own collection, under either first-character spelling, a replace-import started during it waits for it before its conflict check, and queries run during it (#520), by `test_export_snapshot.py` and `test_jobstore.py` |
| E37 | An export with a `passphrase` writes `<stem>.tar.gz.age`, an age v1 scrypt file at work factor 18 whose decryption satisfies §4.1 to §4.5 and that the listing shows `encrypted: true` with null metadata; the export and import jobs report `encrypted` and hold no passphrase (#27), by `test_export_encryption.py` and suite 05 |
| E38 | Importing an encrypted package with a wrong passphrase fails `DECRYPT_FAILED` (`reason` `passphrase`), and a damaged or truncated file fails `DECRYPT_FAILED` or `PACKAGE_UNREADABLE` and a scrypt work factor above 20 (21, and decimals of thousands of digits, included) fails `DECRYPT_FAILED` before any key derivation, and one that is not a decimal without a sign or leading zero (`0x12`, `018`, `+18`, `0`) fails `PACKAGE_UNREADABLE` (#549); a file cut inside the payload nonce fails `DECRYPT_FAILED`, with no collection, marker, setting, session or package file changed and no work directory left; the right passphrase imports it with every chunk (#27), by `test_export_encryption.py` and suite 05 |
| E39 | `POST /import` refuses an encrypted package without a passphrase `400 PASSPHRASE_REQUIRED` and a passphrase for any other package `400 PASSPHRASE_NOT_EXPECTED`, before any job; `POST /export` refuses a passphrase outside 12 to 1024 characters, and both refuse one with no UTF-8 form (a lone surrogate), `422 INVALID_PARAMETER` without echoing it; one bad encrypted file never fails `GET /packages` (#27) |
| E40 | The age implementation passes every applicable C2SP CCTV age testkit vector, and its output decrypts with an independent decryption written from the age specification (#27), by `test_export_encryption.py` |
| E41 | A package of more than `max_package_members` entries, directories included, fails `PACKAGE_TOO_MANY_MEMBERS`, folders implied by member paths counting once each (a directory member's own folder as its entry, whether that entry comes before or after a file inside the folder, #599; a name with a `..` component or an absolute name is refused `PACKAGE_UNREADABLE` before its folders are counted), and one whose members add up to more than `max_package_expanded_bytes` fails `PACKAGE_TOO_LARGE`, each with its message and `detail`, for `.tar.gz` and `.tar.gz.age` packages alike; a package exactly at a cap imports; a member with a negative size is refused `PACKAGE_UNREADABLE` before its size is counted, and a sparse file (old GNU type `S`, PAX sparse 0.0, 0.1 or 1.0) is refused `PACKAGE_UNREADABLE`; a path needing more folders at once than extraction can make (`RecursionError`) is refused `PACKAGE_UNREADABLE`, with `reason` starting `RecursionError: `, not `IMPORT_FAILED`, through `open_package` and the job (#599); a `.tar.gz` refusal extracts nothing and reads no header after the refusing member, a `.tar.gz.age` refusal leaves at most the cap's bytes, and the job creates no collection and leaves no work directory (#317); a GNU long-name or PAX record over 65,536 bytes, one declaring 1 GiB in a small archive, and an old GNU or PAX 1.0 sparse map over that bound are refused `PACKAGE_UNREADABLE` unread, header records exactly at the bound open, header records over 2,048 bytes for each entry the member cap allows are refused `PACKAGE_UNREADABLE`, and so is a global PAX header, each with its message and `detail`, for both package kinds (#908), and so are member names over 1,024 bytes for each entry the member cap allows, read in full at that bound (#1050), by `test_package_limits.py` with caps of 1 MiB and 20 entries set through the environment; a member with a `..` component, a file or a directory, one that resolves inside the work directory but names a folder outside it included, and a member with an absolute name are refused `PACKAGE_UNREADABLE` naming the member, for both package kinds, with none of its folders made, and through the import job the #597 case leaves no folder in `upload_dir` (#597, #911), by `test_package_refusals.py` |
| E42 | A package's `manifest.json` records `answer_llm` and `build_llm` as `{"model": <name>}`, with `llm` the same as `answer_llm`, at `package_format` 1 (2 with one of the five properties in §4.4); with a build model that differs from the answer model, `include_models: true` bundles the embedding and answer models only (#671), by `test_retrieval_import.py` and `validate_package.py` on a real export |
| E43 | Import checks and installs only this instance's answer model: a build model that differs, absent or not, is neither checked, installed nor noted (#671), by `test_retrieval_import.py` |
| E44 | A default export is a key export (#676): `<stem>.tar.gz.age` with one `X25519` stanza and `<stem>.tar.gz.age.key` (0600, age's identity layout) beside it, a new key every time, no plaintext archive and nothing left by a failure; the package opens with the key file through import and an independent decryption, every vendored CCTV vector with an X25519 key behaves as its `expect:` says, `KEY_FILE_REQUIRED`, `KEY_FILE_INVALID`, `KEY_FILE_NOT_EXPECTED` and `ENCRYPTION_REQUIRED` refuse before any job, a wrong key fails `DECRYPT_FAILED` (`reason` `key`) touching nothing, and the key file is downloaded once and expired on its own, by `test_export_encryption.py`, `test_package_download.py`, `test_query_only.py` and suites 05, 18 and 24 |
| E45 | Two exports of one collection whose names would be the same (the same `<id8>` in the same second) get distinct names, the later one `-2`, then `-3` (§4.1, #860): both packages and both key files are kept, no export replaces a file in `./exports`, and a name taken after it was chosen fails the export and leaves that file, by `test_export_encryption.py` (`SameSecondNames`) and suite 05's same-second check |
| E46 | Retained-source index updates (#52): an index that can't be read (invalid JSON, invalid UTF-8, a read error) is refused like an invalid one and left unchanged; a store into it writes nothing; two stores into one collection from different threads both keep their entries; index saves use unique temporary files and a failed save keeps the previous index; `restore_package` publishes its index with an atomic replace; the #389 invalid-index tune checks include the unreadable forms, by `test_reingest.py`. Tuning options answer 409 `SOURCE_INDEX_INVALID`, export refuses, and an ingest completes and leaves the retained folder unchanged, for an index that isn't JSON, by `test_source_index_boundary.py`. Live, suite 02: two ingests of different files started together both keep their retained entries, and with the index replaced by text that isn't JSON, `GET /tune/{collection}` answers 409 `SOURCE_INDEX_INVALID` and an ingest completes leaving the index and the retained files unchanged |
| E47 | Retained-source releases and the startup sweep (#880, #882): a re-upload of a name with new content whose read for retention, blob write or final index save fails leaves the name released from its earlier version, listed by no digest; when even the release can't be saved, the failure is logged, saying a re-chunk could rebuild the earlier version, and the file still counts as ingested; the startup sweep removes only `*.<16 hex>.tmp` leftovers (the names `_temporary` makes) in collection folders, and a collection folder it can't list is logged and the sweep goes on to the others, by `test_reingest.py` and `test_startup_sweep.py` |
| E48 | Re-embedding from stored chunk text and reindexing read and copy the collection a page at a time; a reindex verifies every copy against a disk-backed fingerprint snapshot of the original, removed after the job (#583), by `reindex_cases.py`'s `test_reindex_copies_stream_without_holding_the_collection`, `test_reembed_reads_stored_chunks_lazily_on_every_pass` and `test_record_snapshot_is_removed_after_success_and_failure` |
| E50 | Two exports of the same chunks, read with their keys and their `properties` keys in different orders, write byte-identical `chunks.jsonl` files whose lines have sorted keys at every level, and get the same `<id8>` (§4.5, #863), by `test_export_encryption.py`'s `SortedChunkKeys` |
| E51 | Each bundled model has its own `models/<name>/<tag>/` folder, and a name with no tag is bundled and installed as `latest`: two tags of one name (an embedding model `foo:a` and an answer LLM `foo:b`) are both bundled and each installed as itself; a folder serves only the name and tag it holds, so an answer LLM `bar:y` gets the "absent, not bundled" note from a package that bundles `bar:x`, and an embedding model `foo:b` fails `EMBEDDING_MODEL_MISSING` from one that bundles only `foo:a`, with neither tag installed. A `models/<name>/` folder from before #487 holds the one tag of that name the package manifest names, a folder named without a tag included, and counts as not bundled when the manifest names two tags of it (#487), by `test_retrieval_import.py` (`ModelTagFolderTests`) |
| E55 | A collection's answer settings round-trip: an export holds `answer_config.json` only when some are saved, an import saves them for its target (the renamed one with `rename`) before the first chunk, and a package without them leaves the target with none; the completed job's `notes` say when the package brought some, without their text (#1158); settings the API wouldn't save are refused `PACKAGE_CORRUPT`, naming the file, before live mutation in all conflict modes, and saved ones that can't be used fail the export (#1106), by `test_answer_config.py` |
| E56 | Added dates (#1108): a package whose chunks have only an added date beside the eight properties is `package_format` 1, with the dates in `added_dates.json` and none in `chunks.jsonl`; an import puts them on the chunks, with and without sources, and a bad, oversized or unlisted file costs only the dates, by `test_citation_metadata.py` |

---

## 14. Deferred

Incremental export, signing, post-quantum (hybrid) recipients, corpus merging, cross-vector-store
migration, gold-standard remapping after re-chunk, and HTTP transport as an
alternative to the mounted directory.
