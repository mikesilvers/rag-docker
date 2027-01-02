# rag-docker features and limitations

A technical list of what rag-docker does in production, and what it doesn't. It is for engineers
and technical evaluators. For setup and day-to-day use, see [README.md](README.md).

- **Release described:** v1.4.0, released 2026-12-03 (tag `v1.4.0`, commit `db444b0`).
- **Checked against the code:** 2026-12-03. Every entry was read from the code at that tag, not
  from the other documents. Each one says where it lives: a file, an HTTP endpoint, a UI page or
  a setting, so you can check it yourself.
- **Endpoints** are given as the browser and scripts call them, through the proxy: `/api/...`.
  The proxy strips `/api` (`proxy/locations.conf`), so in the API's own code a route has no
  `/api` prefix (`api/routers/`). Who may call each route is in `api/auth/policy.py`.

## Component versions

| Component | Version | Where it is set |
|---|---|---|
| Vector store | Weaviate `1.40.2` (`semitechnologies/weaviate:1.40.2`) | `docker-compose.yml` |
| Model server | Ollama `0.3.14` (`ollama/ollama:0.3.14`) | `docker-compose.yml` |
| LLM (default) | `llama3.1:8b`, for both the build LLM and the answer LLM | `LLM_MODEL` in `docker-compose.yml`; fallback in `api/config.py` and `ollama/models.sh` |
| Build / answer LLM | empty by default, so both fall back to `LLM_MODEL` | `BUILD_LLM_MODEL`, `ANSWER_LLM_MODEL` in `docker-compose.yml` |
| Hosted answer model (opt-in, off by default) | `claude-opus-5-5` through the Anthropic API (`anthropic` `2.22.0`) | `ANTHROPIC_MODEL` with `docker-compose.anthropic.yml`; fallback in `api/config.py` |
| Embedding model | `nomic-embed-text` | `EMBED_MODEL` (api) and `TEXT2VEC_OLLAMA_MODEL` (weaviate) in `docker-compose.yml`; `ollama/models.sh` |
| In-process chunking model | `all-MiniLM-L6-v2` (semantic chunking only) | `api/services/chunker.py` |
| Proxy | nginx `1.29-alpine` | `docker-compose.yml` |
| API | Python `3.11-slim`, FastAPI, CPU-only PyTorch | `api/Dockerfile`, `api/requirements.txt` |
| UI | React 18, Vite, Tailwind, served from `node:26-alpine` | `ui/package.json`, `ui/Dockerfile` |
| Telemetry collector (optional) | OpenTelemetry Collector `0.166.0`, pinned by digest | `docker-compose.telemetry.yml` |
| Backup encryption image | `alpine:3.24.4` (pinned by digest) with `age` | `scripts/age/Dockerfile` |

## Deployment and install

- **Five-service Docker Compose stack:** `weaviate`, `ollama`, `api`, `ui`, `proxy` on one internal
  bridge network. Data lives in named volumes (`weaviate_data`, `ollama_models`, `ingest_uploads`,
  `rag_sources`, `rag_preparation`, `auth_data`) and the `./exports` bind mount.
  Where: `docker-compose.yml`.
- **Loopback-only by default:** only the proxy is published, on `127.0.0.1:8080`. Weaviate, Ollama,
  the API and the UI publish no host port. Where: `docker-compose.yml` (`ports`).
- **Start order by health:** the API waits for healthy Weaviate and Ollama; the UI waits for a
  healthy API. Ollama is healthy once every configured model is present (`ollama/models.sh present`).
  Where: `docker-compose.yml` (`depends_on`, `healthcheck`).
- **Model download on first start:** the Ollama entrypoint pulls each configured model with a
  2-hour timeout per attempt and up to 5 attempts, 15 s apart. Model names are checked against
  `[A-Za-z0-9._:/-]`. Where: `ollama/entrypoint.sh`, `ollama/models.sh`.
- **Source package:** `package.sh` zips the checked-out commit (`git archive`); the target machine
  then builds and downloads everything. Where: `package.sh`.
- **Offline bundle and install:** `package-offline.sh [--telemetry]` saves the stack's images, the
  backup image and the `ollama_models` volume into one tar, and refuses if a configured model is
  missing from the volume. `install-offline.sh [--telemetry] [--external-ollama]` loads the images,
  restores the model weights, starts the stack with `--no-build` and waits for it to be healthy.
  No network is needed on the target. Where: `package-offline.sh`, `install-offline.sh`.
- **LAN mode (share with an office over HTTPS):** an overlay publishes the proxy on
  `0.0.0.0:${RAG_LAN_PORT:-443}` with TLS 1.2/1.3 and HTTP/2, and sets Secure cookies. A one-shot
  `tls-init` step uses your own `proxy/certs/cert.pem` and `key.pem`, or creates a self-signed P-256
  certificate valid for 825 days. The proxy answers only the certificate's host names. The API
  refuses to start in LAN mode unless cookies are Secure and an enabled AI Engineer exists.
  Where: `docker-compose.lan.yml`, `proxy/nginx.lan.conf`, `api/tls_cert.py`, `api/lan_mode.py`.
- **Query-only mode:** an overlay sets `RAG_QUERY_ONLY=true`. The API refuses every route that
  creates or changes a collection or its data (`403 QUERY_ONLY`), and the UI hides those pages.
  Collections are loaded from export packages on the host with
  `docker compose exec api python -m loader PACKAGE [--on-conflict abort|rename|replace]`.
  Where: `docker-compose.query-only.yml`, `api/auth/policy.py` (`QUERY_ONLY_REFUSED`), `api/loader.py`.
- **External (native) Ollama:** an overlay replaces the Ollama container with an nginx relay to an
  Ollama running on the host (for example to use the Mac's GPU). The relay passes only
  `/api/(chat|embed|tags|version|ps)` and refuses everything else. `scripts/check-external-ollama.sh`
  checks the host listener and the server's version and models. Where:
  `docker-compose.external-ollama.yml`, `proxy/ollama-relay.conf.template`,
  `scripts/check-external-ollama.sh`, `api/ollama_check.py`.
- **Hosted Claude as the answer model:** an overlay makes a Claude model answer questions through the
  Anthropic API, with the key from a file. **Each question, the passages retrieved for it (with their
  source file names, in the engineer format), the collection's answer instructions and the names of the
  exact references shown leave the host.** The references' text is never sent. A collection's saved
  temperature isn't sent: Claude models refuse one. Embeddings, retrieval, preparation and gold standard
  pairs stay local. Not streamed, and Anthropic's Citations feature isn't used. It needs outbound HTTPS,
  so not on an air-gapped machine. Where: `docker-compose.anthropic.yml`,
  `api/services/anthropic_client.py`, `api/config.py`.
- **Anonymous questions to one collection:** an overlay sets `RAG_ANONYMOUS_QA=true`; an AI Engineer
  then opens one collection that every account may use (`PUT /anonymous-qa/settings`, with
  `confirm_public`), and `POST /anonymous-qa/query` answers it without an account, in the End User
  format with the collection's saved settings, sources only if the Engineer chose them. Limits per
  client address and per minute (in memory), per UTC day (on disk; required with hosted Claude) and on
  questions running at once, each `429` with `Retry-After`. Cross-site browser requests are refused;
  questions, answers and addresses aren't audited, logged or stored, and the proxy's access log is off
  for the route. Restricting or deleting the collection closes it. Office network only.
  Where: `docker-compose.anonymous-qa.yml`, `api/routers/anonymous_qa.py`, `api/services/anonymous_qa.py`,
  `proxy/locations.conf`.

## Architecture and components

- **Proxy:** nginx routes `/` to the UI and `/api/` to the API. Request bodies up to 512 MB, streamed
  unbuffered; read timeout 300 s, connect timeout 10 s; 1860 s for gold standard regeneration.
  Requests whose `Host` isn't `localhost` or `127.0.0.1` (or, in LAN mode, a certificate name) get
  `421`. Where: `proxy/nginx.conf`, `proxy/locations.conf`.
- **API:** one FastAPI app with 13 routers (health, auth, help, collections, ingest, prepare, query,
  goldstandard, metrics, retrieval config, transfer, tuning, audit). A route not listed in the
  access policy is refused for everyone. Where: `api/main.py`, `api/routers/`, `api/auth/policy.py`.
- **Background jobs:** ingest, export, import, tuning and preparation run as jobs with on-disk
  records (the newest 200 per kind are kept). A job still running when the API restarts is marked
  interrupted. Where: `api/services/jobstore.py`.
- **UI:** a React single-page app with 18 pages (Q&A, Import, Prepare, Chunking, Retrieval, Gold
  Standard, Transfer, Collections, Health, Users, Groups, Service keys, Audit, Account and the
  login, password, setup and help pages). Each role sees only its pages. Where: `ui/src/pages/`,
  `ui/src/router.tsx`.

## Ingest and chunking

- **Upload and ingest:** `POST /api/ingest/upload` (multipart) starts a job (`202`); progress and a
  time estimate from `GET /api/ingest/job/{job_id}`; the caller's jobs from `GET /api/ingest/jobs`.
  Where: `api/routers/ingest.py`, `api/services/ingest_pipeline.py`, `api/services/ingest_estimate.py`.
- **File types:** `.pdf`, `.docx`, `.txt`, `.md`, `.csv`, `.json`, `.jsonl`, `.srt`, `.vtt`, plus `.jsonl.gz`, and
  ZIP archives of these (a `.json.gz` only inside a ZIP). Other files are listed as skipped.
  Parsing uses Unstructured (`partition_pdf`, `partition_docx`, `partition_text`, `partition_md`,
  `partition_csv`); JSON, JSONL and subtitles use the project's own readers.
  Where: `api/services/ingest_pipeline.py` (`SUPPORTED_EXTENSIONS`), `api/services/subtitles.py`.
- **Web addresses and dates:** a `rag-metadata.json` uploaded with the documents gives them their
  public URL and date for citations. Ingest adds the date of each document's latest upload, which
  re-chunks, backups and packages keep. Where: `api/services/origins.py`.
- **Scanned PDFs:** an image-only PDF is read by OCR (Tesseract and Poppler are in the API image;
  `partition_pdf` runs with Unstructured's default strategy). Where: `api/Dockerfile`,
  `api/services/ingest_pipeline.py`; tested by `scripts/tests/test_scanned_pdf_ocr.py`.
- **ZIP limits:** all of an upload's ZIPs together expand to at most 2 GiB
  (`MAX_ZIP_EXPANDED_BYTES`), at most 5000 entries per ZIP (`MAX_ZIP_MEMBERS`), and an entry of
  1 MiB or more expands to at most 200 times its compressed size (`MAX_ZIP_MEMBER_RATIO`).
  Damaged, encrypted or non-Deflate ZIPs are refused. Where: `api/config.py`,
  `api/services/ingest_pipeline.py`.
- **JSON limits:** a `.json` file up to 30,000,000 bytes and 1,000,000 records; JSONL up to
  10,000,000 lines of up to 10,000,000 bytes each. Where: `api/services/ingest_pipeline.py`.
- **Large files become parts:** a file over the per-file limits is stored as `<name> (part N)`.
  Where: `api/services/splitter.py`, `api/services/parts.py`.
- **Retained originals:** each ingested file is kept per collection, content-addressed by SHA-256,
  so a collection can be re-chunked later; uploading the same name again replaces the earlier copy.
  Where: `api/services/sources.py`.
- **Five chunking strategies:** `fixed` (character splitter, no overlap), `overlap` (exact
  character windows, the default), `language` (recursive split on paragraphs, lines, sentences,
  words), `context_aware` (Unstructured elements merged up to `chunk_size`; tables kept as separate chunks) and `semantic`
  (sentence embeddings with `all-MiniLM-L6-v2`, a new chunk when similarity to the previous
  sentence drops below the threshold). Where: `api/services/chunker.py`, `api/models/schemas.py`.
- **Chunking limits, for every strategy:** `chunk_size` 50–6000 characters; every chunk at most
  6000 characters; at most 10,000 chunks and 10,000,000 characters of text per file; semantic
  chunks at least 50 characters and at most 100,000 sentences per file.
  Where: `api/services/chunker.py`, `api/models/schemas.py`.
- **Per-collection ingest settings:** `GET /api/ingest/config/{collection}`, `POST /api/ingest/config`
  (defaults: `overlap`, 1000, overlap 200, minimum chunk 100). Where: `api/routers/ingest.py`,
  `api/services/ingest_config.py`.
- **Writes to Weaviate:** fixed batches of 10 objects, one request at a time, resending objects that
  timed out while being embedded (up to 2 times). Where: `api/services/batch_write.py`.
- **Document preparation with the build LLM:** upload raw documents to `/api/prepare/...`, let the
  build LLM clean them in 3,000-character windows and add a title (at most 150 characters) and a
  summary (at most 80 words), review the raw and prepared text, then import the prepared parts
  into a collection. A cleaning that removes a line over 200 characters or more than 20% of a
  window is rejected. CSV, JSON and JSONL are prepared by code only. One preparation job runs at a
  time; the preparation area is capped at 20 GiB (`MAX_PREPARATION_BYTES`). Where:
  `api/routers/prepare.py`, `api/services/preparation.py`, `preparation_jobs.py`,
  `preparation_store.py`; UI Prepare page.

## Collections

- **Create, list, delete:** `GET /api/collections`, `POST /api/collections`,
  `DELETE /api/collections/{name}?confirm=true` (refused with `409 COLLECTION_BUSY` while a job runs
  on it). Where: `api/routers/collections.py`.
- **Index options:** `hnsw` (default) or `flat`; distance `cosine` (default), `dot` or `l2-squared`;
  HNSW `efConstruction` 64–512 (default 128), `maxConnections` 16–128 (default 64).
  Where: `api/models/schemas.py`, `api/services/weaviate_client.py`.
- **Vectorizer:** each collection uses Weaviate's `text2vec-ollama` module with `EMBED_MODEL`, and
  keyword (BM25) search on the `content` property. Where: `api/services/weaviate_client.py`.
- **Rebuilds in place:** re-chunk (`POST /api/tune/rechunk`), re-embed (`POST /api/tune/reembed`)
  and re-index (`POST /api/tune/reindex`, index type and distance) each build a staging collection
  and replace the live one only when that succeeds; a recovery copy survives a failure during the
  swap. Gold standard sessions of a rebuilt collection are marked `stale`, never deleted.
  Where: `api/routers/tuning.py`, `api/services/tuning.py`, `api/services/collection_recovery.py`.

## Retrieval and answering

- **Ask a question:** `POST /api/query` with `question`, `collection`, `retrieval_mode`
  (`hnsw`, `flat`, `hybrid` or `semantic`; default `hnsw`), `top_k` 1–50 (default 5), `alpha` 0–1
  (default 0.75, hybrid only), `include_citations` and `response_format` (`end_user` or
  `engineer`). Where: `api/routers/query.py`, `api/models/schemas.py`.
- **Pipeline:** the answer LLM first rewrites the question as a search query; retrieval uses the
  rewritten query (`hnsw` and `flat` run a vector search with an Ollama embedding, `hybrid` runs
  Weaviate's hybrid search, `semantic` runs `near_text`); the answer LLM then answers the original
  question from the numbered chunks only. The `engineer` format adds source file and chunk number
  to the context and asks for technical detail. Where: `api/services/rag_pipeline.py`.
- **Citations:** source file, chunk index, a score (higher is better in every mode) and the first
  200 characters of the chunk. When known, also the document's date (or else the date it was
  added), the PDF page or the subtitle times, and a link that opens there. Where: `api/services/rag_pipeline.py`,
  `api/services/weaviate_client.py`, `api/services/positions.py`, `api/services/origins.py`.
- **Saved retrieval settings per collection:** `GET /api/retrieval/config/{collection}`,
  `POST /api/retrieval/config`. Where: `api/routers/retrieval_config.py`,
  `api/services/retrieval_config.py`.
- **Saved answer settings per collection:** rules, scope, set replies, hand-off topics and a
  temperature for that collection's answers, added to the built-in prompt:
  `GET /api/answer/config/{collection}`, `POST /api/answer/config` (Developer and above; no page in
  the UI). Saved settings that can't be used refuse the question with `409 ANSWER_SETTINGS_INVALID`.
  A minimum retrieval score refuses, by code and with no answer call, a question whose best passage
  scores below it (#1111). Every answer call gets its passages between delimiters tagged for that
  question, with delimiter-shaped text in a document neutralized.
  Where: `api/routers/answer_config.py`, `api/services/answer_config.py`, `api/services/rag_pipeline.py`,
  `api/services/retrieval_gate.py`.
- **Exact references, opt-in:** a collection can name a reference source, a JSON file in
  `references/`. The text of a reference in a question ("Rivers 4:8", "Example Code § 12-301") is
  then put in front of the answer by code, word for word, with the source's name; an unknown or
  ambiguous one gets a "not found" reply and no model call. No text comes with rag-docker, and the
  operator is responsible for the right to show it. Where: `docker-compose.references.yml`,
  `api/services/reference_source.py`, `api/services/reference_lookup.py`, `api/services/rag_pipeline.py`.
- **Errors:** an Ollama or Weaviate failure during a query is `503 SERVICE_UNAVAILABLE` naming the
  service; the cause is logged, not sent. With hosted Claude, its other failures (rate limit, refused
  key, billing, unknown model, declined or cut-off answer) are `ANSWER_MODEL_ERROR` with a `reason`,
  and the local model never answers instead. Where: `api/routers/query.py`.

## Models

- **Two LLM roles:** the build LLM prepares documents and writes gold standard pairs; the answer
  LLM rewrites and answers questions. Each falls back to `LLM_MODEL`, then `llama3.1:8b`.
  Where: `api/config.py`, `api/services/ollama_client.py`.
- **Ollama request settings:** `OLLAMA_NUM_CTX` (default 2048, sent with chat requests only),
  `OLLAMA_KEEP_ALIVE` (default `5m`) and `OLLAMA_THINK` (default empty, which sends nothing;
  `true` or `false` is sent as `think` with chat requests only, #1214). Timeouts: chat 300 s,
  embedding 60 s.
  Where: `docker-compose.yml`, `api/config.py`, `api/services/ollama_client.py`.
- **Model check at start:** the API logs each missing model and never pulls one; `GET /api/health`
  answers `503` while a model is missing. Where: `api/services/ollama_startup.py`, `api/routers/health.py`.
- **Models in export packages:** a package can carry the embedding and answer models, copied
  by manifest, so an offline instance can load them (not with external Ollama).
  Where: `api/services/model_bundle.py`, `api/services/packager.py`.

## Users, roles and collection access

- **Three roles:** End User (Q&A), Developer (adds ingest, preparation, chunking and retrieval
  settings, gold standard, export and import, health details) and AI Engineer (adds collection
  deletion, collection access, rebuilds, latency metrics, users, groups, service keys, the audit
  log and the API docs). Where: `api/auth/policy.py`.
- **Accounts:** created by an AI Engineer (`/api/auth/users`) or the CLI
  (`docker compose exec api python -m auth bootstrap|create-user|reset-password|set-role|disable|enable|reset-mfa|list`).
  The first AI Engineer is created with `bootstrap`; until then every non-public route answers
  `503 SETUP_REQUIRED`. Generated passwords must be changed at first login. The last enabled AI
  Engineer can't be disabled or demoted. Where: `api/auth/__main__.py`, `api/routers/auth.py`,
  `api/auth/store.py`.
- **Passwords:** scrypt (N=2^15, r=8, p=1, 16-byte salt); 12–256 characters, not the username.
  Usernames are 3–32 characters of `[a-z0-9._-]`. Where: `api/auth/passwords.py`.
- **Sessions:** cookie `rag_session` (HttpOnly, SameSite=Strict; Secure when
  `AUTH_COOKIE_SECURE=true`), a 256-bit token stored only as its SHA-256; ends after 12 hours idle or
  7 days, whichever is first. A password change ends the user's other sessions. Stored in SQLite
  (`auth.db` in the `auth_data` volume). Where: `api/auth/store.py`, `api/routers/auth.py`.
- **Login throttling:** 5 failed logins for a username from one address within 15 minutes lock that
  pair for 15 minutes (`429 LOGIN_THROTTLED`); nginx also limits login requests to 10 a minute per
  address, burst 5 (`429 LOGIN_RATE_LIMITED`). Where: `api/auth/store.py`, `proxy/nginx.conf`,
  `proxy/locations.conf`.
- **Two-step verification (TOTP):** per-user enrolment on the Account page (RFC 6238, SHA-1,
  6 digits, 30 s step, one step of clock drift either side, no code accepted twice), 10 single-use
  recovery codes, an AI Engineer reset (`/api/auth/users/{username}/reset-mfa`) and an optional
  policy that requires it for everyone (`POST /api/auth/mfa/policy`). TOTP secrets are encrypted
  at rest (below). Where: `api/auth/mfa.py`, `api/auth/store.py`, `api/routers/auth.py`.
- **Service principals and API keys:** for scripts, an AI Engineer creates a service principal with
  a role and issues keys (`rag_<id>_<secret>`, 256-bit, stored as SHA-256), valid 1–365 days
  (default 90), revocable, sent as `Authorization: Bearer`. A key can't use account, key, group,
  two-step, collection-access or audit routes. Where: `api/auth/keys.py`, `api/auth/store.py`,
  `api/auth/policy.py` (`HUMAN_ONLY`).
- **Collection access:** each collection is open (every user) or restricted to named users, service
  principals and groups; AI Engineers reach every collection. A new collection starts restricted to
  its creator. Access is set with `GET`/`PUT /api/collections/{name}/access`. A collection the caller
  may not use answers `404`, as if it didn't exist, and the refusal is audited.
  Where: `api/auth/access.py`, `api/auth/store.py`, `api/routers/collections.py`.
- **Groups:** `/api/auth/groups` (create, rename, set members, delete); deleting a group removes its
  grants and never opens a collection. Where: `api/routers/auth.py`, `api/auth/store.py`.

## Audit and logging

- **Audit log:** an append-only JSON Lines file (`audit.jsonl` under `/app/uploads/audit` in the
  `ingest_uploads` volume) recording who did what, to which collection, with what result, for every
  audited route, plus operator commands and system start. Failed logins are grouped into
  60-second windows. Question text is recorded only when `AUDIT_LOG_QUESTIONS=true`; answers never.
  Where: `api/services/audit.py`, `api/config.py`.
- **Rotation:** by size only, `AUDIT_LOG_MAX_BYTES` (default 10 MiB) and `AUDIT_LOG_KEEP` (default
  10 files). Where: `api/services/audit.py`, `api/config.py`.
- **Reading it:** `GET /api/audit` (paged, filters by time, actor, action, collection and result) and
  `GET /api/audit.csv` (CSV with formula cells escaped), AI Engineers in a browser session only;
  the Audit page. Where: `api/routers/audit.py`, `ui/src/pages/AuditPage.tsx`.
- **Guardrail events (#1115):** each answer-guardrail pass or block in a UTC day file
  (`guardrail-YYYY-MM-DD.jsonl`), the question PII-scrubbed (email, phone, address, ID numbers) and
  cut to 2,000 characters; anonymous questions keep no actor, address or question. Kept
  `GUARDRAIL_LOG_RETENTION_DAYS` (default 30); `GET /api/audit/guardrail-blocks` counts blocks per
  day and gate for AI Engineers' browser sessions. Where: `api/services/audit.py`,
  `api/services/pii_patterns.py`, `api/routers/audit.py`.

## Encryption

- **Export packages:** encrypted with age by default, to a new key (a `.key` file beside the
  package, mode 0600) or with a passphrase (12–1024 characters, scrypt work factor 18). LAN mode
  refuses an unencrypted export (`400 ENCRYPTION_REQUIRED`). Where: `api/services/age_stream.py`,
  `api/services/packager.py`, `api/routers/transfer.py`.
- **Backups:** each volume archive is encrypted with age to its own new X25519 key pair; nothing
  unencrypted is written. Where: `scripts/backup.sh`, `scripts/backup-common.sh`.
- **TOTP secrets:** sealed with AES-256-GCM under a key in `AUTH_DIR/mfa.key` (mode 0600), with the
  user id as associated data. Where: `api/auth/mfa.py`.
- **In transit:** HTTPS only in LAN mode (TLS 1.2/1.3). Where: `proxy/nginx.lan.conf`.

## Backup and restore

- **Encrypted volume backup:** `scripts/backup.sh [--prefix <name>] [--dir <folder>] [--yes]
  [--restart]` stops the stack's containers (never removes them) and writes
  `<volume>-<timestamp>.tgz.age` plus its `.key` for `weaviate_data`, `ingest_uploads`,
  `rag_sources`, `rag_preparation`, `auth_data` and `lan_certs`; each archive is decrypted and
  listed once to check it. `ollama_models` isn't backed up. Without `--prefix`, the project is the
  one Docker Compose names in the checkout. `--restart` starts the stopped services again
  afterwards; without it, the script prints the command to start the stack with the files it was
  started with. Where: `scripts/backup.sh`, `scripts/backup-common.sh`.
- **Restore:** `scripts/restore.sh [--prefix <name>] [--yes] <archive> <key> ...` checks every
  archive with its key before stopping anything, extracts each into the volume and swaps it in. It
  finds the project and prints the start command as the backup does. Where: `scripts/restore.sh`.

## Export and import

- **Export a collection:** `POST /api/export` starts a job that writes
  `ragpkg-<name>-<time>-<id>.tar.gz[.age]` to `./exports`: chunks with their vectors, the collection
  and its settings, gold standard sessions, retained sources when present, a manifest, a README,
  optionally the models, and a `retrieve.py` client script (standard library only) when retrieval
  settings are saved. Where: `api/routers/transfer.py`, `api/services/exporter.py`,
  `api/services/packager.py`, `api/templates/`.
- **Import a package:** `POST /api/import` names a package already in `./exports`; on a name clash it
  aborts, renames or replaces (a replace builds into a temporary collection first). Chunks keep
  their ids and vectors: nothing is re-embedded, and a package from another embedding model or
  vector width is refused (`EMBEDDING_MISMATCH`). Where: `api/services/importer.py`.
- **Packages:** `GET /api/packages` lists them; `GET /api/packages/{filename}` downloads one, and a
  complete download deletes a package this instance exported. A package this instance exported is deleted
  `EXPORT_RETENTION_HOURS` (default 24, 1–720) after its export finished; a package copied into
  `./exports` to be imported is never deleted. An import accepts at most 16 GiB expanded and 100,000
  archive entries. Where: `api/routers/transfer.py`, `api/services/package_retention.py`,
  `api/config.py`.
- **Help:** `GET /api/help/transfer` and the Transfer help page. Where: `api/routers/help.py`.

## Gold standard and evaluation

- **Generate Q/A pairs:** `POST /api/goldstandard/generate` samples 1–100 chunks (default 20) by a
  deterministic SHA-256 ranking (repeatable with a `seed`) and has the build LLM write a question,
  answer and ground truth for each (3 attempts per pair). Where: `api/routers/goldstandard.py`,
  `api/services/goldstandard.py`, `api/services/chunk_sampling.py`.
- **Review:** approve, edit, reject or regenerate each pair (`PATCH /api/goldstandard/session/{id}/pair/{pair_id}`,
  `POST /api/goldstandard/regenerate`); sessions are kept and listed per user.
- **Export for evaluation:** `POST /api/goldstandard/save` writes a RAGAS-style JSON array
  (`question`, `answer`, `contexts`, `ground_truth`) of the approved and edited pairs; a session
  made stale by a rebuild needs `allow_historical`. Where: `api/services/goldstandard.py`.

## Observability

- **Health:** `GET /api/health` (no login; `200` or `503`) and `GET /api/health/details` (Developer
  and up) with Weaviate, Ollama, the models and Docker's memory against `RECOMMENDED_MEMORY_GB`
  (default 12, advisory). Where: `api/routers/health.py`, `api/services/system_info.py`; Health page
  (AI Engineers).
- **Latency metrics:** `GET /api/metrics/latency` (AI Engineers) gives p50, p95, p99, mean and count
  of retrieval and LLM time, from the last 500 queries kept on disk. Where: `api/routers/metrics.py`,
  `api/services/metrics.py`.
- **OpenTelemetry (off by default):** traces, metrics and correlated logs over OTLP/HTTP, set with
  `RAG_OTEL_*` (endpoint, headers file, CA file, sampling, batching). Metric names and attribute
  values are a fixed set. An optional collector runs with `--profile telemetry`; as shipped it
  prints to its debug log only. Where: `api/services/telemetry.py`, `docker-compose.telemetry.yml`,
  `telemetry/collector.yaml`.

## Verification and testing

- **Verify suites:** `scripts/verify/stack.sh run` builds a disposable `rag-verify` project on port
  8081 (it refuses the live stack) and runs 27 suite scripts covering infrastructure, ingest, query,
  gold standard, transfer, UI (browser), settings, auth, LAN mode, audit, offline models,
  preparation, query-only mode, a Weaviate upgrade and external Ollama. Modes: `--lan`,
  `--query-only`, `--telemetry`, `--external-ollama`. Where: `scripts/verify/`.
- **Unit and integration tests:** 96 `test_*.py` files (plus one shell test) in `scripts/tests/`,
  run by the suites on the host or in the API image without network. Where: `scripts/tests/`,
  `scripts/verify/README.md`.
- **CI:** every pull request to `develop` or `main`, and every push to `develop`, runs the suites
  with `RAG_SKIP_SLOW=1` (no LLM checks), and a second job runs the external-Ollama suite against
  a native Ollama.
  Where: `.github/workflows/verify.yml`.

## Security controls

- **Every route needs a role**, except `GET /api/health`, `GET /api/auth/status` and the two login
  steps (`POST /api/auth/login`, then `POST /api/auth/login/mfa` for the two-step verification
  code); an unlisted route is refused. Where: `api/auth/policy.py`, `api/auth/middleware.py`.
- **Cross-site requests:** a cookie-authenticated `POST`, `PUT`, `PATCH` or `DELETE`, or a package
  download, must come from the same origin (`403 CROSS_ORIGIN_REFUSED`). No CORS is enabled.
  Where: `api/auth/middleware.py`.
- **Host check (DNS rebinding):** see the proxy entry above. Where: `proxy/nginx.conf`, `proxy/nginx.lan.conf`.
- **Errors:** one envelope, `{"error": {code, message, detail}}`; validation errors don't echo input,
  and an internal error's cause is logged, not sent. Where: `api/utils.py`, `api/main.py`.
- **Login timing:** an unknown username is checked against a dummy hash, so response time doesn't
  show which accounts exist. Where: `api/auth/passwords.py`, `api/routers/auth.py`.
- **Containers for backups** run with `--network none`. Where: `scripts/backup-common.sh`.

## Limitations

### Platforms and hardware

- **Documented for Docker Desktop on macOS (Apple Silicon).** CI runs the verify suites on x86-64
  Linux, but Windows, Intel Macs and x86 Linux aren't supported deployment targets yet
  ([#37](https://github.com/mikesilvers/rag-docker/issues/37)).
  The offline bundle holds the images of the machine that built it; nothing checks that the target
  has the same CPU architecture.
- **Docker Engine 28.0.0 or newer** is assumed for the loopback port binding; only the verify suite
  checks the version, the installers don't (`scripts/verify/01_infrastructure.sh`).
- **Memory:** about 12 GB for Docker is recommended (`RECOMMENDED_MEMORY_GB`); below it the LLM is
  evicted and queries time out. The check is advisory only.
- **CPU inference by default:** the contained Ollama has no GPU; the API's PyTorch is CPU-only. A GPU
  is reachable only through external (native) Ollama.
- **Ollama is pinned at 0.3.14** ([#33](https://github.com/mikesilvers/rag-docker/issues/33)).

### Documents

- **File types:** only PDF, DOCX, TXT, Markdown, CSV, JSON and JSONL (and ZIPs of them). No `.doc`,
  `.pptx`, `.xlsx`, `.html`, `.rtf` or image files.
- **OCR has no settings:** scanned PDFs go through Unstructured's default strategy, with no choice
  of strategy or OCR language and no warning when a PDF yields little text
  ([#35](https://github.com/mikesilvers/rag-docker/issues/35)).
- **No per-document listing or deletion** in a collection: a document is replaced by uploading the
  same name again, or removed by rebuilding the collection
  ([#41](https://github.com/mikesilvers/rag-docker/issues/41)).
- **No watched-folder ingest:** documents arrive only by upload or preparation import.

### Retrieval and answers

- **Every question costs two LLM calls** (rewrite, then answer), and hybrid mode searches with the
  rewritten query, so exact terms the rewrite drops are lost
  ([#32](https://github.com/mikesilvers/rag-docker/issues/32)).
- **No reranker** ([#31](https://github.com/mikesilvers/rag-docker/issues/31)), **no keyword-only
  mode**, and **no metadata filters** on queries.
- **No streamed answers:** the answer arrives whole, after up to 300 s
  ([#34](https://github.com/mikesilvers/rag-docker/issues/34)).
- **No follow-up questions:** each question is answered alone, with no conversation history
  ([#36](https://github.com/mikesilvers/rag-docker/issues/36)).
- **`flat` mode is not an exact search on an HNSW collection:** it runs the same vector search as
  `hnsw` (`api/services/rag_pipeline.py`); the index type is chosen when the collection is created.
- **The saved `ef` setting isn't used by queries** (`api/services/rag_pipeline.py` takes no `ef`).
- **No built-in retrieval scoring:** gold standard exports RAGAS input, but nothing computes hit
  rate, MRR or answer scores ([#30](https://github.com/mikesilvers/rag-docker/issues/30)).

### Authentication and access

- **No single sign-on:** no OIDC, SAML or LDAP; accounts are local to the instance.
- **No self-service password reset** and no email; an AI Engineer or the CLI resets passwords.
  Accounts and service principals can be disabled but not deleted.
- **Two-step verification is TOTP only** (no WebAuthn or hardware keys); service keys have no
  second factor.
- **Access is per collection, all or nothing:** a grant has no read-only or write-only form; what a
  granted user can do is set by their role. AI Engineers can't be restricted. Service keys have no
  scopes beyond their principal's role and grants.
- **Job status by id isn't owner-checked:** the job lists are filtered by owner, but a lookup by job
  id isn't (`api/services/job_lists.py`). Collection access is still checked for ingest, export and
  import jobs: a job on a collection the caller may not use answers as a missing one (`404`).
- **Login throttling is per address:** behind Docker Desktop's port forwarding every client may
  appear as one address, so they share the nginx limit and the throttle (`proxy/nginx.conf`).

### Security hardening

- **Plain HTTP by default** on loopback; HTTPS only in LAN mode. No HSTS in LAN mode, on purpose
  (`proxy/nginx.lan.conf`).
- **No security headers** (CSP, X-Frame-Options, nosniff, Referrer-Policy) are set, and the
  default proxy shows its nginx version.
- **Weaviate allows anonymous access** inside the Docker network (it publishes no port).
- **Data at rest isn't encrypted** apart from TOTP secrets, export packages and backups: vectors,
  chunks, retained sources and the audit log are plain files in Docker volumes. `mfa.key` sits in
  the same volume as `auth.db`.
- **The audit log has no tamper evidence** (no hash chain or signature) and no time-based
  retention; it lives in a volume the API writes to.

### Scale and operations

- **Single machine:** one Weaviate node, one SQLite account store, one API process; no clustering or
  high availability.
- **Ingest is CPU-bound:** objects are embedded 10 at a time, one request at a time.
- **Size limits:** 512 MB per request, the ZIP, JSON and chunk limits above, 16 GiB per import.
  No limit on total collection size is enforced.
- **One preparation job at a time**, and one export per collection at a time.
- **Backups:** the stack is left stopped after a backup and must be started by hand; there is no
  scheduling or retention of old backups; a restore needs room for a volume's old and new contents
  at once.

### Off or parked

- **MCP server: parked.** The source is in `mcp/`, but no compose file runs it and the offline bundle
  leaves it out. Its client sends no credentials, so it would not work against the current API,
  which requires them ([#39](https://github.com/mikesilvers/rag-docker/issues/39)).
- **OpenTelemetry is off by default**, and the shipped collector only logs what it receives.
- **CI doesn't run the LLM checks** (`RAG_SKIP_SLOW=1`, `.github/workflows/verify.yml`), and the
  telemetry suite runs only with `RAG_VERIFY_TELEMETRY=1` (`scripts/verify/27_telemetry.sh`).
