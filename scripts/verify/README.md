# Verification suite

Integration tests that run the acceptance criteria in `SPECIFICATIONS.md` §10
and `RAG_EXPORT_SPECIFICATIONS.md` §13 against a running stack: the disposable
verify project, never the live stack (#152).

```bash
bash scripts/verify/stack.sh run                    # everything, ~20 min plus start-up
RAG_SKIP_SLOW=1 bash scripts/verify/stack.sh run    # skip LLM work, ~8 min, start-up included
bash scripts/verify/stack.sh run 02 04              # only the named suites
bash scripts/verify/stack.sh run --lan              # LAN mode, TLS on loopback only (#26)
bash scripts/verify/stack.sh run --query-only       # query-only mode on a second instance (#670)
bash scripts/verify/stack.sh run --external-ollama  # a native Ollama on this host (#673)
bash scripts/verify/stack.sh run --external-ollama all  # every suite in external-Ollama mode (#954)
RAG_VERIFY_OLLAMA_PORT=11435 bash scripts/verify/stack.sh run --external-ollama all  # a native Ollama on another port
```

Exits non-zero if any check fails.

## Stack-free pre-push gate (#506)

Before pushing, run the repository-wide settings and embedded-copy checks without
starting the live or verify stack:

~~~bash
bash scripts/verify/prepush.sh
~~~

The script hashes the effective api/ Docker build context after applying
`api/.dockerignore`, along with the Dockerfile and ignore rules that control the
image. Changes to excluded caches such as `__pycache__/` do not rebuild the image.
It uses the digest to name and label its own `rag-prepush-api` image, rebuilding
when an included input changes and reusing the image only when its label matches
the checkout. Old content-addressed images are left in place. List them with
`docker image ls --filter=reference='rag-prepush-api:*'`; remove a particular
stale tag with `docker image rm rag-prepush-api:old-digest`, substituting its
exact tag from the listing. The repository-wide settings test runs in that image with
--network none, the checkout mounted read-only at /repo, and
RAG_TEST_API_DIR=/repo/api. The runner treats skipped tests and empty test
discovery as failures. It then discovers and runs every
test_*_implementation.py file on the host, so newly added embedded-copy checks
are included automatically. Every check reports PASS or FAIL, and any failure
makes the command exit non-zero.

The gate uses only its content-addressed image and short-lived --rm container;
it makes no Compose calls and does not create, start, stop or remove any other
container, network or volume. A warm image avoids rebuilding the API dependency
layers. A cold build may take longer. This gate complements the full stack-based
verification suite above; it does not replace it.

Before the suites, when a selected suite calls the LLM and `RAG_SKIP_SLOW` isn't 1, `all.sh`
asks the answer LLM one question with a known answer (`llm_sanity.py`) and stops with restart
advice if the Ollama runner is degraded (#119). The run ends with a summary: the total time, then
one line per suite with that suite's own time (#1087), for example:

```
  Summary  (63m12s)
  ok    01_infrastructure  (2m31s)
  ok    02_ingest  (16m40s)
  FAIL  03_query  (4m05s)
```

## Test accounts (#25)

Every API route but `/health` and the login needs a session, so the suites log in.
`require_stack` (in `lib.sh`) runs `auth_setup.py ensure`, which makes sure the verify project
has one account per role, `vfy-engineer`, `vfy-developer` and `vfy-end-user`, whose passwords it
knows:

- On a project that isn't set up yet it runs `python -m auth bootstrap vfy-engineer` in the api
  container; a missing account is created with `create-user`, and one whose stored password no
  longer works (a new verify project, say) gets `reset-password`. Each generated password is
  replaced at first login with a fresh random one, as the API requires.
- The operator command runs only when the target is the verify project as `stack.sh` sets it up
  (`COMPOSE_PROJECT_NAME=rag-verify` and the overlay in `COMPOSE_FILE`, the same condition as
  removing its volumes). Anywhere else a password that doesn't work is a failure, never a reset.
- The passwords live only in `$RAG_AUTH_DIR/credentials` (default
  `${TMPDIR:-/tmp}/rag-verify-auth-<uid>`): mode 0600, in a folder of mode 0700 that is the user's
  own (a symlink, a file or someone else's folder there is refused), outside the checkout. They
  are never printed, put on a command line or in the environment, or written to the `export`
  lines `stack.sh up` prints (which CI copies into its job environment). They reach the API only
  in request bodies, and the browser checks on standard input.

nginx allows 10 logins a minute per client address with a burst of 5 (#577), and every harness
request comes from one address, so the harness waits for a slot instead of failing: a login nginx
refuses with `429 LOGIN_RATE_LIMITED` is sent again every 6.5 s for up to 5 minutes, by
`auth_setup.request` and `paced` (used by `auth_stack.py`'s `code`, `audit_stack.py` and
`lan_stack.py`) and by `browser/lib.js`'s `login`; `browser/ui_criteria.js`'s §10.4 login through
the login form is submitted once more after 6.5 s when the page shows nginx's refusal, printing a
line when it retries. That check answers the form's first login itself with nginx's refusal, so the
retry runs in every run (#598). The API's own `429 LOGIN_THROTTLED` and every other answer reach
the check at once. Suites that log in often take longer for it.

`require_stack` then logs `vfy-engineer` in, into the curl cookie jar
`$RAG_AUTH_DIR/engineer.jar` (0600), exported as `RAG_AUTH_JAR`. `lib.sh` defines `curl` as a
function that adds that jar and an `Origin` matching `RAG_API` (the API refuses a
cookie-authenticated change without one), so every curl in a suite, and the `api_*` helpers,
send the session. A check that needs no session, another role or another origin calls `command
curl`. `auth_jar <role>` logs another role in. The host-side Python helpers that call the API
read the jar through `auth_headers.py`; in-process checks in the API image use
`auth.testing.headers()`, a real account and session in a temporary store, never a bypass.

`17_auth.sh` checks authentication itself: the endpoint/role matrix for no session and each
role (written out in `auth_stack.py`, not read from the API), login, logout, cookies, origin
rules, throttling, nginx's login rate limit (logins sent without waiting until one is refused
`429 LOGIN_RATE_LIMITED` in the error envelope, and no audit record for the refused ones), nginx's
16k login body limit (a larger login body is refused `413` before the API; one at the field limits
reaches it, #663), the
operator command's effect on existing sessions (on throwaway `vfy-t-*`
accounts), an Engineer's account administration through the API (on a throwaway account; the
generated passwords must not reach the API log), service API keys (throwaway `vfy-s-*`
principals created through the API by the harness Engineer: the matrix with a key of each role
and no `Origin`, rotation, revocation, expiry, a disabled principal, invalid keys; the keys stay in
memory, are never printed and must not reach the API log), idle expiry, and that the API log holds
no harness secret.

`19_audit.sh` checks the audit log (#29), reading it through `GET /audit` as the harness
Engineer: who may read it (End User, Developer and an engineer-role key refused), the records of
the API's start, a login, a failed login and a logout, a query (without its question text), a
collection created, ingested into, exported with a passphrase and deleted (a throwaway
`VfyAudit*` collection; the ingest and export each recorded as accepted and ended with the same
job id; the package is removed afterwards), a Developer's refused delete, an Engineer's principal
and key administration (a throwaway `vfy-s-*` principal), filters, paging and the CSV, and that no
harness password, session token, key, typed password or passphrase reaches the audit files, which
it reads in the api container, that parallel failed logins (5, nginx's login burst) appended alongside the operator
command are each recorded once on whole lines, and that three failed logins for one username are one record at once
and, when the 60-second window closes, one record with `details.count` and `last_attempt` (#577).
`../tests/test_audit.py` covers the rest in the API image, among it the counting of repeated failed logins, ids
that stay in order across processes and a clock that steps back, the telemetry route list and the Audit page's
action list (#577).

`20_offline_model.sh` checks that the api runs without the internet (#618, #695). In the
running api container, `HF_HUB_OFFLINE` and `TRANSFORMERS_OFFLINE` must be `1` and the Hugging
Face library must report offline mode, and the pre-cached sentence-transformers model
`all-MiniLM-L6-v2` must load in under 60 seconds with `HF_ENDPOINT` pointed at an unroutable
address (#618); `DO_NOT_TRACK` must be `1` (#695). It then runs `../tests/test_offline_ingest.py`
in a fresh container from the api image with no network: real ingest jobs of every supported
type, and a preparation of a `.txt` and a `.md` with a stub LLM, must succeed while every name
lookup and non-Unix connect is refused (#695, #640).

`21_prepare.sh` checks document preparation (#638, SPECIFICATIONS.md §3.1.11 and §10.8). It runs
`../tests/test_prepare.py` in the API image with no network and a stub LLM (windows and the fidelity check,
the LLM's limits, titles and summaries, the labels of CSV and JSON parts, normalisation, parts and names, JSON to JSON Lines, the storage limit,
jobs, cancel and restart, busy documents, import, downloads, routes), then checks the verify project through
`prepare_stack.py` as the harness Developer: the role matrix of every `/prepare` route, an upload with a ZIP,
ZIP refusals with ingest's codes, the raw download and the space used, deletes, import refusals, an unknown
job's cancel and the audit records. In a full run (not `RAG_SKIP_SLOW=1`) it prepares three small files with
the local LLM, one job at a time, checks that the cleaned text holds only source lines in order, that every
cleaning window without a fallback lost at most 20 % of its characters (#640), and that the
CSV and JSON Lines come back unchanged, labelled from their data, imports them into a throwaway `VfyPrepare*` collection and downloads a
prepared part. Its `vfy-prepare-*` documents and its collections are removed at the end.

`22_ui_ingest.sh` ingests through the web UI end to end (#641, SPECIFICATIONS.md §10.9), as a user does:
`browser/ui_ingest.js` drives the real Import and Prepare pages in the browser image, logged in as the
harness Engineer, with no request stubbed or intercepted, each case into a new collection made with the
page's "+ New". The cases, files and known phrases are the fixtures' `ui_ingest/manifest.json`
(`fixtures.py`): a clean `.pdf`, `.docx`, `.txt`, `.md`, `.csv`, `.json` and `.jsonl`, one collection
each; a ZIP of mixed types with a `.json.gz` member and a `.jsonl.gz` beside it in one upload (a `.json.gz`
is ingested only from a ZIP); a `.txt` of over 10,000 pieces at the `fixed` strategy's chunk size 50,
split into parts (#621), whose minimum chunk size of 6,000 merges the pieces so only about a hundred
chunks are embedded; and, in a full run only, a `.txt` and a `.csv` prepared on the Prepare page with the local LLM and
imported with Import selected (#638). For each, `ui_ingest_check.py` checks that the page followed the job
to `completed` with no error shown and the API's job record has no file error, that the Collections page
shows at least the expected chunks, and, from the verify project's Weaviate (`ui_ingest_weaviate.py`, run
in the api container), that the collection holds exactly the expected documents and a known phrase of each
in one of its chunks; the split file's parts are numbered 1 to N with the first and last phrases in the
first and last parts. Three bad files fail cleanly: a broken PDF (its job `failed`, an error line naming it),
an unsupported type (`No supported files`) and an over-limit ZIP (`expands to more than`) each show a red
message naming the file, and leave their collection empty and no job running, the two refused uploads no
job at all. Its `VfyUiIngest*` collections and `vfy-ui-*` prepared documents are removed at the start and the
end. Cost, measured 2026-11-11 on a Mac with 12 GB for Docker: about 3 min 40 s in a `RAG_SKIP_SLOW=1` run
and 4 min 10 s in a full run (the Prepare case about 25 s), most of it the large file's embedding (about
2.5 min). Splitting it through `overlap` at chunk size 50 instead embedded about 11,200 chunks and took
26.5 min, which is why it uses `fixed` with the merge.

`23_llm_split.sh` checks that each task uses its own LLM (#671): preparation and gold standard
generation the build model, query the answer model. Its host test runs in every run but an
external-Ollama one (below), and its model checks only in a full run (`RAG_SKIP_SLOW` unset or
`0`); every other check stays on one model. In a full run it ingests the fixtures' `policies.txt` into
`VfyLlmSplit`, then runs `llm_split.py` in the api container with `BUILD_LLM_MODEL=qwen2.5:0.5b`
set for that process only, the answer model left as compose sets it, so neither the API nor the
compose settings change. `llm_split.py` pulls `qwen2.5:0.5b` into the verify project's Ollama, then
prepares a short text (`preparation.prepare_document`, with the chat and model list
`preparation_jobs` uses), generates one gold standard pair (`goldstandard._generate_pair`) and runs
one query (`rag_pipeline.run_query`) on the collection, recording the model Ollama reports in each
chat reply. The checks: preparation and gold standard were answered only by `qwen2.5:0.5b`, query
only by the answer model. Preparation writes to a temporary folder and the pair isn't stored; the
small model is deleted from Ollama and the collection dropped at the end. The pull is tried again
when Ollama answers with a 5xx, up to 3 attempts with waits of 5 s and 10 s; a pull that still
fails, or fails another way, is one failed check, "the build model is pulled into the verify
project's Ollama", with the model checks skipped, rather than a failure of each (#922).
`../tests/test_llm_split.py` checks both on the host, in every run but an external-Ollama one.
In external-Ollama mode (`RAG_VERIFY_EXTERNAL_OLLAMA=1`, #673) the suite skips before it touches
the stack: that Ollama is the host's own, shared with other apps, and rag-docker never pulls or
deletes a model in it. `llm_split.py` refuses there too (exit 2, before any request), in case it
is run by hand. `test_verify_stack.py`'s `ExternalOllamaNoModelWritesTests` fails any suite that
pulls, deletes, creates, copies or pushes a model, itself or through a helper, without that check.

`24_query_only.sh` checks query-only mode (#670, SPECIFICATIONS.md §2.6 and §10.11). In every run:
`query_only_config.py` resolves `docker-compose.yml` with and without `docker-compose.query-only.yml` through
`docker compose config` (nothing started) and checks that only the api's `RAG_QUERY_ONLY` changes, from `"false"` to
`"true"`; `../tests/test_query_only.py` runs in the API image with no network (the setting, the classification of
every state-changing route, the `403 QUERY_ONLY` refusals and their order, the user answers' `query_only`, the
loader and the access of a collection it creates); a one-off api container refuses `RAG_QUERY_ONLY=yes` with one
line; and on the default instance `python -m loader` refuses with `NOT_QUERY_ONLY` (exit 1, an `operator.load`
record) and a path is a usage error (exit 2). The rest needs `stack.sh run --query-only`, which runs this suite
alone: it ingests the fixtures' `policies.txt` into `VfyQueryOnly` and exports it, then `stack.sh query-only-mode`
starts the project again in query-only mode with empty volumes and only that package in its exports folder (the
second machine). There, after the test accounts are made again, it checks `GET /auth/me`'s `query_only`, a load
with `EMBED_MODEL` set to another model for that process (refused `EMBEDDING_MISMATCH`, no collection), the load
(exit 0, the exported chunk count, an `operator.load` record), a second load (`COLLECTION_EXISTS`), that the End
User doesn't see the loaded collection until the Engineer opens it (`PUT .../access`, kept), each of the 20 refused
routes (`403 QUERY_ONLY`), a Developer's delete (`FORBIDDEN`) and no session (`401`), outside `RAG_SKIP_SLOW=1` an
End User's question with an answer and citations, and an export and the package list. The project is removed when
the run ends. Two stacks never run at once, so Docker's memory holds one answer model.

`25_weaviate_upgrade.sh` checks the Weaviate upgrade path (#805): data written by the previous Weaviate opens on
the checkout's, and a restart after a Raft snapshot works on the upgraded data. Weaviate is bumped by hand, so a
bump's full run includes it. It runs in full runs only (maintainer decision, 2026-11-26): a `RAG_SKIP_SLOW=1` run,
CI's among them, skips it. It upgrades from `RAG_WEAVIATE_FROM` (a plain `X.Y.Z` tag) or, when that is unset, from
the tag in `origin/main`'s `docker-compose.yml`, the last release, read with `git show` and never fetched; it
upgrades to the tag of the checkout's resolved configuration. A tag that isn't `X.Y.Z`, an unreadable `origin/main`
with no `RAG_WEAVIATE_FROM`, or a previous tag newer than the checkout's is one failed check and nothing is started.
When both tags are the same, as while `main` and `develop` pin one version, every step still runs on that version.
It runs only on the verify project as `stack.sh` sets it up (the condition of removing its volumes, #465); anywhere
else it fails with the reason and creates nothing. `weaviate_upgrade.py` then, on the host, creates a throwaway
container, volume and `--internal` network named `rag-verify-wvup-<hex>` and labelled
`com.docker.compose.project=rag-verify` and `rag-verify.check=weaviate-upgrade`, publishes nothing, and runs the
previous tag (pulled if missing) on the fresh volume with the `weaviate` service's environment from the resolved
configuration, except `RAFT_SNAPSHOT_THRESHOLD=8` and `RAFT_SNAPSHOT_INTERVAL=2`. From one-off containers of the
verify project's api image on that network, with the API's own `weaviate-client`, it creates `VfyUpgrade` as the
API creates a collection (its properties, `text2vec-ollama`, HNSW with cosine distance) and writes 12 objects with
explicit vectors, so no model is called. It reads back the schema (class, properties, vectorizer, index type and
distance), the count, every object with its vector, and a nearVector query's ids, order and distances; stops the
container (60 s grace); starts the checkout's tag on the same volume; checks `/v1/meta`'s version and the same
read-back; creates and deletes 12 throwaway collections and waits up to 180 s for a new Raft snapshot (a
`meta.json` under `snapshots` in the volume); restarts and checks the read-back again and that the throwaway
collections are gone. Each start must be ready within 300 s. The first failure ends the steps, with the container's
state and last log lines, or the volume's `raft` listing; the container, volume and network are removed at the end
in every case, and `stack.sh down` removes anything a killed run leaves. It removes no image: the previous tag may
be the one the live stack runs.

## Entry point and verify project

`stack.sh` runs everything on compose project `rag-verify`, a disposable copy of
the stack built from a checkout. `stack.sh` never builds, starts or stops the
live `rag-docker` stack, and only reads its model volume, to copy the models.
That guards against accidents, not hostile code (see "What it doesn't protect
against" below).

| Command | What it does |
|---|---|
| `stack.sh run [--checkout DIR] [--telemetry [--telemetry-pin FILE] \| --lan \| --query-only \| --external-ollama] [suite ...]` | `up`, then that checkout's `all.sh` (only the named suites, if given; `RAG_SKIP_SLOW` and `RAG_ALLOW_RESTART` pass through), then `down`, always, even on failure or Ctrl-C. With `--external-ollama`, no suite names runs `26_external_ollama` only and the one name `all` runs every suite (#954); `all` is refused anywhere else. Exits with `all.sh`'s status, or 2 if the project didn't come up. |
| `stack.sh up [--checkout DIR] [--telemetry [--telemetry-pin FILE] \| --lan \| --query-only \| --external-ollama]` | Brings the project up and leaves it running, then prints the `export` lines that point `docker compose` and the suites at it. `--telemetry` brings it up in the same telemetry configuration as `run --telemetry` (see "Optional Collector acceptance") and also prints `COMPOSE_PROFILES`, `RAG_VERIFY_HARNESS`, `RAG_VERIFY_CHECKOUT`, `RAG_VERIFY_OTEL_ENABLED` and `RAG_VERIFY_TELEMETRY_PIN`. `--telemetry-pin FILE` supplies a reviewed collector pin (see "Evaluating a collector pin change"). `--external-ollama` also prints `RAG_VERIFY_OLLAMA_PORT`, the native Ollama's port (#954). |
| `stack.sh down` | Removes the project: its containers, network, volumes, images and exports folder. |
| `stack.sh query-only-mode --package NAME [--checkout DIR]` | Only for `24_query_only.sh`, under the inherited lock of a `run --query-only` (#670): keeps package NAME aside, removes the project's containers, network and volumes (not its images or the model copy), puts the package back alone in an empty exports folder, and starts the project again from the checkout's `docker-compose.query-only.yml`, after the configuration check and without a build, as a second instance on another machine would be. |

`--checkout` is the checkout to build and test; the default is the one holding
`stack.sh`. The overlay `docker-compose.verify.yml` and `stack.sh` itself always
come from the checkout holding `stack.sh`, so a reviewer can run a trusted copy
against someone else's checkout.

What makes it separate from the live stack:

- **Its own project and port.** Compose project `rag-verify`, publishing only
  the proxy, on `127.0.0.1:8081` (`RAG_VERIFY_PORT`; 8080 is refused). Its
  network, containers and volumes (`rag-verify_weaviate_data`, ...) are its
  own, and empty at every `up`.
- **Its own images.** `rag-verify-api:latest` and `rag-verify-ui:latest`, and
  `rag-verify-<service>:latest` for any other service that builds. The
  configuration check refuses a build that would write any other tag, so the
  build doesn't move the base file's `rag-docker-api` and `rag-docker-ui`
  tags, or a third-party tag the live stack runs. `down` removes every image
  the project built.
- **Its own exports folder.** `${TMPDIR:-/tmp}/rag-verify-<uid>/exports`,
  inside a folder of the user's own with mode 700 (a symlink there, or a
  folder owned by someone else, is refused). It is passed to the suites as
  `RAG_EXPORTS_DIR`, in place of the checkout's `./exports`.
- **A copy of the models.** The Ollama models are copied once from the live
  `rag-docker_ollama_models` into the volume `rag-verify-ollama-models` (about
  2.5 GB). Every `up` checks the copy against the live store by sha256 and
  repairs any difference. Symlinks in the copy are deleted first, never
  followed (#156). The live volume is mounted read-only, in a throwaway
  container with no network, and only for that copy. The copy is kept by
  `down`, so later runs don't copy again. With no live model volume, the copy
  is skipped and the verify project's Ollama pulls the models into it, which
  needs the internet.
- **A configuration check.** Before anything is built, `up` reads the resolved
  configuration (`docker compose config`) and checks it against an allow-list
  of what the base file and the overlay need (#154). It refuses any other
  top-level or service key (for example `volumes_from`, `network_mode`,
  `privileged`, `cap_add`, `devices`, `pid`, `secrets`, `configs`); a build
  with options other than a context and Dockerfile inside the checkout, or
  whose image isn't `rag-verify-<service>`; a `rag-docker-*` image, under any
  registry name; a network other than the project's own bridge network, or
  joined with options; a volume that isn't the project's own or the model
  copy; anything but the proxy published, on loopback at the verify port; a
  mount other than a volume or a read-only bind from inside the checkout
  (never its `exports` folder), apart from the api's own exports folder; and
  the Docker socket. `env_file`, which compose merges into the environment,
  is read from `docker compose config --no-env-resolution` and refused; a
  Compose that can't run that fails the check (#156). Two more ways to load a
  host file don't show there, so they are checked on disk (#1144). A top-level
  `include` in a compose file `stack.sh` loads is refused, and so is a
  top-level line there that isn't a plainly written key (a merge key, an
  escaped name, flow style), which could hide one. A `.env` in the checkout
  that resolves outside it is refused. What the caller sets is not checked:
  shell variables, `COMPOSE_ENV_FILES`, and a `.env` in the folder `stack.sh`
  runs from when that isn't the checkout.
- **Start-up.** `up` tears down anything left from an earlier run first, then
  builds, then starts with `up --wait` (15 minutes), and tries once more if that
  fails (Weaviate can be slow to report healthy, #130). If it still fails, it
  prints the last log lines of each service that isn't up. `up` then leaves
  the project running for inspection (`down` removes it); `run` removes it.
- **No suite outlives its run (#184).** `run` starts `all.sh` in a process
  group of its own. Whenever `run` ends, whether normally, on a failing suite,
  or on INT or TERM (which now act at once), it first stops that whole group
  (TERM, then KILL after 5 seconds), so nothing the suites started is left
  running, and only then tears the project down and releases the lock. A
  `stack.sh` killed outright (SIGKILL) can't do that. Then the verify lock
  stops the orphaned suite instead: `lock.sh` trusts an inherited
  `RAG_VERIFY_LOCK_HELD` only while the lock's pid is that shell or one of its
  ancestors, and `lib.sh`'s API helpers (`api_get`, `api_post`, `api_code`,
  `api_post_code`, `api_request`, `drop_collection`, `make_collection` and every
  `wait_for_job` poll) repeat that check before each request and end the
  suite, exit 3, when it fails. Not re-checked: direct `curl` and
  `docker compose exec` calls in the suites, and the Python helpers, which
  end on their own timeouts (up to 900 s).

### LAN mode (#26)

`stack.sh run --lan` (and `up --lan`) runs the verify project in LAN mode
without exposing the host:

1. It comes up in its default configuration, checked by the guard as usual.
2. It creates the first Engineer, `vfy-engineer`, with the operator command,
   as the README tells users to before switching (the project is always new
   here). The generated password is discarded unseen; `auth_setup.py` resets
   it later like any password it doesn't know.
3. It switches `COMPOSE_FILE` to the base file, the checkout's
   `docker-compose.lan.yml`, this checkout's `docker-compose.verify.yml` and
   `docker-compose.lan.verify.yml`. That harness-only overlay replaces the
   override's `0.0.0.0:443` with `127.0.0.1:<verify port>:443`, gives `tls-init`
   the verify image and sets `RAG_LAN_HOSTNAMES` to reserved test names
   (`vfy-lan.invalid`, `192.0.2.10`).
4. The guard checks that configuration, with rule (c) wanting exactly
   `proxy:127.0.0.1:<verify port>->443/tcp`; every other rule is unchanged, for
   `tls-init` too. Then `up --no-build --wait` recreates what changed.
5. It copies the certificate `tls-init` generated from the proxy to
   `${TMPDIR:-/tmp}/rag-verify-<uid>/lan-cert.pem` (0600) and exports
   `RAG_API=https://localhost:<port>/api`, and that file as `CURL_CA_BUNDLE`,
   `SSL_CERT_FILE` and `RAG_VERIFY_LAN_CERT`, so curl and Python trust it, and
   only it, with the name `localhost`. `RAG_VERIFY_LAN=1` tells the suites.

Without suite names a `--lan` run runs `18_lan` only: the other suites expect
the default configuration (suite 01's binding and service-inventory checks
would fail by design). `--lan` can't be combined with `--telemetry`.

`18_lan.sh` runs in every run. It always checks the real override with
`lan_config.py` (`docker compose config` of the base file plus
`docker-compose.lan.yml`, under the project name `rag-lan-config`, with no
`.env`; nothing is created) and runs `../tests/test_lan_mode.py` in the API
image. It also checks, in one-off api containers of the running verify project
(default or LAN configuration; `docker compose run --rm --no-deps`), that the API refuses with one line and
no traceback for a non-Secure cookie in LAN mode, an empty account store in LAN
mode and a non-boolean `RAG_LAN_MODE`. Only in a `--lan` run does it check the running LAN project through
`lan_stack.py`: HTTPS with the generated certificate, the hosts nginx answers
for (localhost, 127.0.0.1 and the test names; another `Host` gets 421, #664),
TLS versions and HTTP/2, the single loopback binding, the `Secure` cookie, the origin rule over HTTPS,
a `Server` header with no nginx version (`server_tokens off`),
`lan_mode` in the user answer and an unencrypted export refused `400 ENCRYPTION_REQUIRED` (#676),
a default export completing as a key export whose key file and encrypted package download over HTTPS (#676),
the API's refusal in one-off containers (`docker compose run --rm
--no-deps`, no ports) and nginx's login rate limit (logins sent without
waiting until one is refused `429 LOGIN_RATE_LIMITED`, #577); it also prints
the client address nginx recorded.

**Memory.** The verify project runs next to the live stack on the same Docker
VM. With 12 GB allocated, both fit while one LLM is loaded; when both stacks
answer LLM questions at once, each loads its own model (about 3 GB), so
expect slower answers or a reload rather than a failure.

**Other rag-docker projects (#608).** `stack.sh run` checks once, after the
verify lock and before anything is built, for other Compose projects of
rag-docker that are running: a running container counts when its
`com.docker.compose.project.config_files` label lists a `docker-compose.yml`
whose folder holds `scripts/verify/stack.sh` (a checkout or an offline
package). The verify project `rag-verify` never counts. They share Docker's
memory with the verify project, so an LLM check can fail or time out for that
reason. By default `run` names them in a warning, with the command to stop one
(`docker compose -p <name> stop`), and goes on: on the maintainer's Mac the
live `rag-docker` stack runs beside the verify project. With
`RAG_VERIFY_REFUSE_OTHER_PROJECTS=1` it refuses instead, exit 2, before
anything is built or removed; with any value other than unset, empty, `0` or
`1`, `run` exits 2 like a bad argument. A project whose checkout has moved or
can't be read, or a failed `docker ps`, means nothing is seen. `up` doesn't
check.

**What it doesn't protect against.** The suites, and anything else a checkout
runs on the host, have full access to Docker. The verify project keeps
verification away from the live stack by accident, not from hostile code:
reviewing what a branch runs is the security review's job. The verify
containers can also reach the host's ports through `host.docker.internal`,
the live stack's 8080 included. That is an accepted residual risk (#156):
the suites already have full access to Docker, and external-Ollama mode
needs that path to reach the host's Ollama.

### The live stack is refused

`all.sh` and every suite (`NN_*.sh`) refuse to run, exit 2, before any request
or Docker command, when their target is the live stack: when the compose
project they would act on is `rag-docker` (from `COMPOSE_PROJECT_NAME`, or
the folder name when it's unset), or when `RAG_API` uses port 8080, which is
also its default. `stack.sh` sets both for the verify project.

`RAG_VERIFY_LIVE=1` overrides the refusal with a warning, for someone verifying
their own deployment on purpose. The documented commands and the PR review
never use it. Restarts never reach the live project, even with it: with
`RAG_ALLOW_RESTART=1`, the restart checks in `01_infrastructure.sh`,
`02_ingest.sh`, `03_query.sh`, `04_goldstandard.sh`, `05_transfer.sh` and `16_api_paths.sh` run only when `COMPOSE_PROJECT_NAME`
is set and isn't `rag-docker`; otherwise they fail with the reason and restart
nothing. The first-start check in `16_api_paths.sh` removes the project's
volumes (`down -v`), so it asks more (#465, `volume_removal_refusal_reason` in
`lib.sh`): `COMPOSE_PROJECT_NAME` must be `rag-verify` and `COMPOSE_FILE` must
include `docker-compose.verify.yml`, whose model volume is external and kept, as
`stack.sh` sets them. Otherwise that check fails with the reason and removes
nothing.

`python3 scripts/tests/test_verify_stack.py` checks `stack.sh`, the
configuration check and both refusals, with Docker replaced by a stub, so it
needs no stack. Two of its tests read `docker-compose.yml` with PyYAML, so they
need PyYAML on the host; without it they are skipped.

`26_external_ollama.sh` checks external-Ollama mode (#673, SPECIFICATIONS.md §2.7 and §10.12). In every run
`../tests/test_external_ollama.py` runs in the API image with no network (the settings, the request bodies in both
modes and the embedding endpoint (`/api/embed` only, #936), the tag-exact check, `/health/details`, the start-up lines, import and export,
`python -m ollama_check`, the overlay and `install-offline.sh --external-ollama`). The rest needs
`stack.sh run --external-ollama`, which runs this suite alone, on a host whose native Ollama is set up as the main
README's "External Ollama (native)" says, with its models already pulled: `stack.sh` first runs
`scripts/check-external-ollama.sh --host-only --port <port>` from the harness (Ollama listening only on loopback, or on
Linux the `docker0` address; a warning fails the run) and asks the host's Ollama for `/api/version`, before any Docker
command;
it never installs Ollama or pulls a model, and the model copy isn't used. The guard then allows `extra_hosts` and a
network alias only on the `ollama-relay` (#966), exactly as the overlay sets them (`nginx:1.29-alpine`,
`host.docker.internal` at `host-gateway`, the alias `ollama` on `rag-internal`), none on api and weaviate, and refuses
a configuration that still has an ollama service. The relay is the name `ollama` inside the project: Ollama on
loopback refuses `Host: ollama`, so it forwards rag-docker's calls (`/api/chat`, `/api/embed`, `/api/tags`,
`/api/version`, `/api/ps`) to the host as `host.docker.internal` and refuses any other path, model management
included, with 403 (#972). The suite
checks that no ollama service runs and the relay does, that api and weaviate resolve `ollama` to the relay alone
(a contained `ollama` container left running would answer to it too, #966), that the relay passes `/api/version`,
`/api/tags` and `/api/ps` and answers other paths (`/`, `/api/embeddings`, `/api/show`, model management) with its
own 403 (#972), `python -m ollama_check` in the api
container, `/health/details` (the version, memory `external`, `ollama_loaded`), an ingest (Weaviate embeds through the host's Ollama), the refused export with
models and an export without them imported back, a reindex, and outside `RAG_SKIP_SLOW=1` `hnsw` and `semantic`
questions with citations. Its first real run is the tests reviewer's: the fix agent ran only host tests.

The native Ollama's port is `RAG_VERIFY_OLLAMA_PORT` (#954), default 11434, read only with `--external-ollama`: a port
number from 1 to 65535, other than 8080 and the verify project's own `RAG_VERIFY_PORT`, or the run stops before any
Docker command. `stack.sh run --external-ollama all` needs it set, to a port other than 11434, the shared native
Ollama that verify runs must not use (#959); `up` and a run with no or named suites keep the default. It reaches the
listener check (`--port`), the `/api/version` probe and, through the harness overlay
`docker-compose.external-ollama.verify.yml` loaded last, the api's `OLLAMA_PORT`, weaviate's
`TEXT2VEC_OLLAMA_APIENDPOINT` and the relay's `OLLAMA_RELAY_PORT` (it listens on and forwards to that port): without
the overlay the containers would reach port 11434 whatever the setting. That lets a test-only native Ollama on its own port serve
verify runs while the shared one on 11434 is left alone. `up --external-ollama` prints the setting with its other
`export` lines; the overlay refuses to resolve without it. `stack.sh run --external-ollama all` runs every suite in
external-Ollama mode. The checks that need the ollama container skip there, each with an "external-Ollama mode:"
reason, and the before-release container run covers them: `01_infrastructure`'s exact service inventory (and its
repeats after the opt-in restarts; suite 26 checks that no ollama service runs), `05_transfer`'s E30 mismatch exports
(they ask for models, which external mode refuses first), its #452 install-then-report check (no ollama container
mounts the model copy), its `model_integrity.py` check and its E26/E27 models-on-import block (the api mounts no model
store), and all of `23_llm_split`. `01_infrastructure`'s two checks of the default-mode memory report (the 12.0 GB
recommended minimum, and the status against the allocation) skip there too, since `/health/details` reports memory
`external` with no allocation or recommendation (#673): the suite checks that external report in their place, and its
override checks still run, with the allocation taken from the API container's own report (#981). The rest of each
suite runs.

How the project's evaluations use it (#954, CLAUDE.md "Verification"): the rag-pr-review tests reviewer's per-PR
full run is `RAG_VERIFY_OLLAMA_PORT=11500 stack.sh run --external-ollama all`, against a test-only native Ollama on
127.0.0.1:11500 with its own model folder, never the shared one on 11434. A PR that changes anything under `ollama/`,
a `docker-compose*.yml` file, `install-offline.sh`, `package-offline.sh`, `api/services/model_bundle.py`,
`api/services/ollama_startup.py`, `proxy/ollama-relay.conf.template` (the relay's config, the only thing that keeps an
external-Ollama run on the test-only Ollama, #972) or a check that skips in external-Ollama mode (above) gets a
container-mode full run instead, and so does every cross-repository PR, whatever it changes (#1001), and any PR in
doubt. One full container-mode `stack.sh run` on the `develop` → `main` release PR's head before each release, again
if that head moves, covers the skipped checks and the LLM checks CI skips. The trial on macOS (develop bc29b49) took
65m49s in external-Ollama mode with every suite passing, against 73m11s for #949's container-mode run.

## Continuous integration

`.github/workflows/verify.yml` runs the suite on GitHub Actions for every pull
request to `develop` or `main` (#24) and every push to `develop` (#1036), on
`ubuntu-latest`, with `RAG_SKIP_SLOW=1`.
It uses the same verify project as a local run and never sets
`RAG_VERIFY_LIVE`; nothing in it changes the refusals above. The badge at the
top of the main `README.md` shows its result on `develop`. A second job,
`external-ollama` (#673), installs the pinned native Ollama (v0.40.18) from its
release's install script, checked by sha256, binds it to the `docker0` address,
pulls the models (cached by release and names) and runs
`stack.sh up --external-ollama` and suite 26 with `RAG_SKIP_SLOW=1`.

- **Up, suites, logs, down.** `stack.sh run` removes the project before its
  logs could be saved, so the workflow takes the `up` route: `stack.sh up`
  (which waits for every service and for `/api/health`), `all.sh` with the
  environment `up` prints, then the logs, then `stack.sh down`. The logs and
  `down` steps run whether the earlier steps passed or not.
- **The `compose-logs` artifact.** Every run uploads `docker compose logs` of
  every service, with timestamps, and `docker compose ps -a`, also when `up`
  failed.
- **The model cache.** Even with `RAG_SKIP_SLOW=1`, ingest needs the embedding
  model, so Ollama starts with both models (about 5.2 GB). The cache key is
  built from the models `ollama/entrypoint.sh` pulls, the names
  `ollama/compose-models.sh` resolves from the LLM settings compose gives the
  ollama service (#671) (`ollama-models-llama3.1:8b-nomic-embed-text` by default). On a hit, the cached models are
  copied into `rag-verify-ollama-models` before `up`, and Ollama pulls
  nothing. On a miss, Ollama pulls them; after `down`, the workflow copies the
  volume's `models/` folder out, only once every model's manifest is there,
  and saves it under that key. Ollama's key pair, kept beside `models/`, is
  never cached. Both copies run in the ollama image `docker-compose.yml` pins,
  with no network. GitHub scopes a cache saved by a pull request run to that
  pull request, so a pull request reuses it on later pushes and re-runs; the
  next pull request pulls the models once again.
- **Permissions.** The workflow can only read the repository
  (`contents: read`), uses no secrets, and leaves no token in the checkout.
  Its actions are GitHub's own, each pinned to a full commit SHA. Pull
  requests from outside contributors run only after the maintainer approves
  them.

`python3 scripts/tests/test_ci_workflow.py`, run by `01_infrastructure.sh`,
checks these rules on the workflow file. The workflow's own run on the pull
request is its real test.

A second workflow, `.github/workflows/security-scan.yml` (#1230), runs the
free security scans (Semgrep, OSV-Scanner, gitleaks, Trivy) on the same pull
requests to `develop` and pushes to `develop`; it doesn't touch the verify
project. See "Security scans" in the main `README.md`.
`python3 scripts/tests/test_security_scan_workflow.py`, run by
`01_infrastructure.sh`, checks its rules, its gate,
`scripts/security_gate.py`, and the gate's baseline,
`.github/security-baseline.json`.

## Settings publication regressions

With API dependencies installed, run
`python3 scripts/tests/test_settings_persistence.py` for deterministic ingest and
retrieval save contention, unique temporary paths, first-save directory races,
failed serialization/create/write/close/replace preservation, and the folder
fsync after the replacement, including import publication and a failed folder
fsync (#445). It also checks (#488) that the temporary file is fsynced before the
replacement and that a failed fsync of it keeps the old value; that the startup
sweep removes only the `.<name>.json.<8 random>.tmp` files of interrupted saves (a
link without following it), keeps the saved settings, look-alike names and
sub-folders, logs and keeps one it can't remove and doesn't create a missing
folder; and that a real lifespan run (in a child process, backend sweeps mocked)
removes them in `ingest_configs/`, `retrieval_configs/` and `answer_configs/`. The test also
checks affected embedded sources against `IMPLEMENTATION.md`. It uses disposable
directories and does not connect to Weaviate or Ollama.

`07_settings.sh` runs the controlled persistence cases inside the disposable
verify-project API container, then runs its HTTP validation and round-trip checks. This coverage complements the required full
verification run; it does not establish full-stack acceptance by itself.

Suite 04 also registers `test_chunk_sampling.py` through `09_sampling.sh`, including guard release before model generation and after sampling/publication failures.

Suite 07 also runs `scripts/tests/test_settings_implementation.py` on the host
(no API dependencies), and 15 rounds of 12 concurrent live saves per ingest and
retrieval route. The persistence cases cover failed import-config publication.

## Focused import validation regressions

Run `python3 scripts/tests/test_session_implementation.py` from the repository root to check that the embedded session/import/package service examples retain the current validated implementation.

Suite 05 also runs `scripts/tests/test_batch_implementation.py` on the host (Python and bash).

`05_transfer.sh` registers the ten controlled regressions (`test_session_import.py`, `test_source_index_boundary.py`, `test_export_snapshot.py`, `test_retrieval_import.py`, `test_import_embedding.py`, `test_import_guard.py`, `test_batch_recovery.py`, `test_package_listing.py`, `test_export_encryption.py` and `test_package_download.py`) and the source-contract check, so `all.sh` runs them. Its E23 live checks use digest-valid synthetic packages to verify malformed metadata is refused before replacement and valid metadata is restored on rename. The retained-source boundary group checks import refusal before backend/model work, valid digest identity, and export refusal of unsafe paths and links. It also checks (#509) that export writes a `null` `source_sha256` for a chunk whose retained blob is missing on disk, and that import check 3a refuses a chunk whose non-null `source_sha256` isn't a digest of the package's source index (with or without `sources/`) as `PACKAGE_CORRUPT`, `detail` `{"file": "chunks.jsonl", "line": n}`, before the embedding check and any backend work. Since #520 it checks that a name the index lists under two digests, one of them missing on disk, exports `null` for its chunks and its parts while a unique name still links; that check 3a refuses a `chunks.jsonl` line that isn't valid JSON, naming its line, and leaves blank lines and non-object records to the insert-time checks; and that bad ingest settings (check 4c) are still refused when the chunks resolve, while a package failing both names `chunks.jsonl`, before models or any backend call.

`scripts/tests/test_export_snapshot.py` (#509, API container) drives `exporter._run` with the real `packager.build` and retained-source store and a mocked Weaviate backend whose iterator reads the stored chunks one at a time. A re-ingest that tries to commit new chunks and a new `doc.txt` source after the first chunk is streamed waits for the export: the package holds the old chunk text and the old source bytes and index, every chunk's `source_sha256` names a blob in `sources/`, and the re-ingest lands after the build. During an export, gold-standard generation preparation answers `COLLECTION_BUSY` (409) and a guarded chunk insert waits; an export started while another writer holds the guard reads `queued` until it is released; and the guard is free again after an export that succeeds, is refused (`PackageError`), fails or is cancelled. An export whose build is cancelled, or ended by another non-`Exception`, reads `failed` with an `error` naming the exception and saying it was cancelled, and the exception still propagates (#521). Such an export also frees its one-export slot and its delete registration, and the registration has ended when the status turns terminal (#529). Orderings use events and the guard's waiter count. On the code before #509 the re-ingest, generation, insert, queued and guard-held checks fail; on the code before #521 the cancelled-status checks fail. Since #520 it also checks that an export blocks only its own collection, so its first-character alias is refused busy and another collection's writer goes ahead; that a replace-import started mid-export waits on the guard and reaches its conflict (existence) check only after the build; and that a query (`rag_pipeline.run_query`, Ollama mocked) completes during the export.

`scripts/tests/test_session_import.py` exercises the real package reader and
evaluation persistence with disposable fixtures. Model and database mutation
seams are mocked; this complements the live transfer suite and does not prove
Weaviate/Ollama acceptance. Run it using the API image's pinned dependencies, on
the verify project: `bash scripts/verify/stack.sh up`, paste the `export` lines
it prints, then

```bash
docker compose run --rm --no-deps \
  -v "$PWD/scripts/tests:/tests:ro" -e RAG_TEST_API_DIR=/app \
  api python /tests/test_session_import.py
```

and `bash scripts/verify/stack.sh down` when done. Without those exports,
`docker compose run` from the main checkout starts a container in the live
`rag-docker` project, with the live volumes mounted.

Alternatively, with `uv` on the host:

```bash
uv run --no-project --python 3.11 \
  --with pydantic-settings==2.15.0 --with pydantic==2.13.5 \
  --with httpx==0.28.1 --with weaviate-client==4.23.1 \
  python scripts/tests/test_session_import.py
```

`scripts/tests/test_retrieval_import.py` adds controlled digest-valid malformed
retrieval package rejection before model, backend, recovery, or sidecar mutation;
historical defaults/coercion and `ef` round trips; and generated Python literal
regressions. Its `IngestImportTests` do the same for `ingest_config.json`
(E35, #510): malformed ingest settings are refused `PACKAGE_CORRUPT` in every
conflict mode before any live change, and valid ones, including chunk sizes from
before the #53 bounds, are restored from the checked snapshot and read back
through `GET /ingest/config`. They also check (#518) that `chunk_size` 1 and
`min_chunk_size` 0 are accepted, that a symlinked `ingest_config.json` is refused,
and that the retrieval-settings check runs before the ingest-settings one; and
(E52, #515) that an export refuses invalid saved ingest settings before any chunk
is read, naming the failing field and the Chunking Configuration page, packages
valid ones as validated, pre-#53 sizes unchanged, and leaves out a file that isn't
JSON. Run it with the same API dependencies as the session import test.
`05_transfer.sh` registers it and `retrieval_settings.py` (E28), which submits
15 malformed settings imports across abort/rename/replace and verifies live
collection counts and saved settings are unchanged. A request the API refuses
prints its method, path, status and response body, and fails the check without
being sent again (#1161, tested by `test_verify_stack.py`). The normal rename import
also checks all saved retrieval fields round-trip. `legacy_retrieval.py` (E28,
#184) writes a legacy `ef` and other invalid saved settings into the API
container, then checks through the real API that a legacy `ef` exports and
imports as `null` with a warning or note, and that other invalid saved settings
fail the export early with an actionable error and publish nothing.
`ingest_settings_export.py` (E52, #919) does the same for saved ingest settings: it
writes a saved file that isn't a JSON object, one with a wrong-typed `chunk_size` and
one with an invalid `chunk_size` into the API container, and checks through the real
export job that each export fails with an error naming the collection, the field and
the Chunking Configuration page, publishes nothing and leaves the saved file as it
was written (#932); it restores the saved file afterwards. Crafted
packages are written under a `.part` name and renamed into place, because on
Docker Desktop the API can read a freshly written bind-mounted file as empty. Controlled tests complement,
and do not replace, this live acceptance.

`15_transfer_paths.sh` (#387), run by `05_transfer.sh`, covers transfer and tuning paths that
had no check. It runs five controlled tests, then live checks on a collection of its own.
`scripts/tests/test_package_refusals.py` (API container) checks that `open_package` refuses a
missing file, a file that isn't gzip and a truncated archive (`PACKAGE_UNREADABLE`), a symlink,
a hardlink and a `../` member, naming the member and extracting nothing, an archive with two
top-level directories, and a package with no manifest, a manifest that isn't JSON or a newer
`package_format` (`PACKAGE_FORMAT_UNSUPPORTED`). It also checks that a member with a `..`
component that resolves inside the package, whether or not it names a folder outside the work
directory, is refused `PACKAGE_UNREADABLE` for a `.tar.gz` and a `.tar.gz.age` package without
any of its folders being made, and that dots within a component are allowed (#597). A
directory member with a `..` component (`TOP/d1/../d2`, `TOP/d1/..`) is refused the same way,
and a member with an absolute name that leads into the work directory is refused
`PACKAGE_UNREADABLE` and not written, while one outside it keeps the outside-path message
(#911). Through `importer._run`, with Weaviate and the model checks mocked, the #597 case
fails `PACKAGE_UNREADABLE` for both package kinds and leaves no `evil` folder in the upload
directory and no work directory; a digest-valid package naming a collection Weaviate can't use
is `PACKAGE_FORMAT_UNSUPPORTED` before any lookup, and one with a `chunks.jsonl` line that isn't
JSON, a bad UUID, properties that aren't an object, a missing or short vector, or a chunk count
above or below the manifest's is `PACKAGE_CORRUPT` before any collection is created, with
`abort` and `rename`. `scripts/tests/test_package_limits.py` (API container, with caps of
1 MiB and 20 entries set through `MAX_PACKAGE_EXPANDED_BYTES` and `MAX_PACKAGE_MEMBERS`, #317)
checks that a `.tar.gz` and a `.tar.gz.age` package exactly at each cap open, and that one entry
or one byte over is refused `PACKAGE_TOO_MANY_MEMBERS` or `PACKAGE_TOO_LARGE` with the exact
message and `detail`; a negative-size entry before an over-cap file is refused
`PACKAGE_UNREADABLE`; a sparse file in each of the four formats (old GNU `S`, PAX 0.0, 0.1,
1.0) is refused `PACKAGE_UNREADABLE`, and so is a negative size from a PAX `size` record on a
directory (on a regular file the file after it is never extracted); folders implied by a file's
or a directory's path count as entries (at the cap it opens, one folder over is refused
`PACKAGE_TOO_MANY_MEMBERS`), `.` and empty path parts aren't folders, while a name with a `..`
component, `../<work dir>/…` included, or an absolute name that leads into the work directory
(#911), is refused `PACKAGE_UNREADABLE` before its folders are counted; a folder counts once, whether its own entry comes before or after a file inside it and
for a name like `d/.`, while a repeated directory entry counts each time (#599); the checks run
in §6.2's order (count, check, folders, size); a path needing more folders at once than the
recursion limit allows is refused `PACKAGE_UNREADABLE`, not `IMPORT_FAILED` (#599); a `.tar.gz`
refusal extracts nothing and reads no header past the refusing entry, a `.tar.gz.age` refusal
leaves at most the cap's bytes, and through `importer._run` each refusal, for both package kinds,
fails the job with no collection created and no work directory left, a `.tar.gz.age` refused
after members were extracted included. It also checks (#908) that a GNU long-name or PAX
record over 65,536 bytes, one declaring 1 GiB in a small archive, and an old GNU `S` or PAX 1.0
sparse map over that bound are refused `PACKAGE_UNREADABLE` before they are read, with nothing
extracted from a `.tar.gz`; that header records exactly at the bound, for a member and for the
package, open, and that a package the writer writes at the member cap opens; that header records
over 2,048 bytes for each entry the member cap allows (40,960 with 20 entries), and a global PAX
header, are refused `PACKAGE_UNREADABLE`; and that a read with no size is refused and members
keep their names but not their parsed PAX records. It also checks (#1050) that member names over
1,024 bytes for each entry the member cap allows (20,480 with 20 entries) are refused
`PACKAGE_UNREADABLE`, and that names exactly at that bound are read in full. It also checks the code defaults (16 GiB,
100,000) and that a cap below 1 stops the settings (#599). The suite then
checks that `docker-compose.yml`'s values (16 GiB, 100,000) reach the API.
`scripts/tests/test_transfer_paths.py` (API container, through the app)
checks that a missing, `null` or unknown `on_conflict` is 422 `INVALID_PARAMETER`, a second
import of a running file 409 `IMPORT_IN_PROGRESS`, unknown export, import and tune job ids 404
`JOB_NOT_FOUND`, that a query is answered while an export build is held in its worker thread,
`GET /packages` with a readable and an unreadable package, the help page's "its own number of"
fallback when the embedding probe fails and `HELP_RENDER_FAILED` for a missing partial or an
unsubstituted placeholder, 409 `TUNE_IN_PROGRESS` for a second tune start under either
spelling, and a re-chunk that produces no chunks failing `SOURCES_REQUIRED` before any rebuild.
`scripts/tests/test_retrieve_script.py` (API container) renders `retrieve.py` with the exporter
and runs it with `python -I -S` against a stub API: standard-library imports only, the baked
defaults sent, every flag overriding its default, and the exit codes of
`RAG_EXPORT_SPECIFICATIONS.md` section 5.1 (2 bad usage; 3 refused connection, 502/503/504 and
timeout; 4 enveloped `COLLECTION_NOT_FOUND`; 5 bare 404, other errors and non-JSON), each
failure one `error:` sentence and a hint. `scripts/tests/test_distribution.py` (host, standard
library) builds `package.sh`'s zip and `package-offline.sh`'s bundle from a copy of the tracked
tree with excluded files planted and reads them back, runs `package-offline.sh` and
`install-offline.sh` with `docker` and `sleep` replaced by logging stubs (nothing is saved,
loaded or started), and checks the bundled image list against
`docker compose config --images`. The copy is a real git repository with the tracked files
committed (git ignoring the user's and the system's configuration), because both scripts
archive `HEAD` with `git archive` (#384). The commit runs with git's automatic maintenance
off, and the test checks, from git's trace, that it started no `git maintenance` or `git gc`:
a detached repack still writing into `.git` while the temporary directory was removed failed
the cleanup with `Directory not empty` (#696). The excluded files are planted untracked, as
in a real checkout, so the tests show `git archive` leaves them out, a top-level
`.env.<suffix>` such as `.env.local` included (SPECIFICATIONS.md section 11.2 excludes
`.env*`). Its
`install-offline.sh` wait test checks that the wait counts running services (compose has
already waited for the healthchecked ones) and that the script fails, naming how many are
running, when one is still missing after 60 polls (#490). It also runs
`transfer_packages.py` on small packages of its own: an absolute name, a `..`, a symbolic or a
hard link is refused with nothing written, on every Python, and a safe package is damaged
(#490).

The live checks: unknown job ids, `on_conflict` 422s, `GET /packages` with a junk
`ragpkg-*.tar.gz`, seventeen crafted copies of the suite's package written by
`transfer_packages.py` (one per refusal above) and a missing file, each refused with its code
and no collection created, a malformed copy refused by `replace` with the collection intact,
the package's bytes, size and mtime unchanged by a `rename` import, the same chunks and scores
from the original and the import for vector, hybrid and near-text retrieval (E11; `/query`
rewrites the question with the LLM first, so answers are not compared), an export with models
requested and the model store setting pointed at a missing folder (warning,
`models_bundled: false`, no `models/`), the packaged `retrieve.py` exiting 3 against a closed
port (E10) and, unless `RAG_SKIP_SLOW=1`, answering with the baked top-k and with `--top-k 2`
(E8, E9) and from the import, and a re-chunk after the retained original is replaced with blank
text failing `SOURCES_REQUIRED`. `sweep_stale_workdirs` (TR:C30) is covered by
`test_startup_sweep.py`.

`scripts/tests/test_import_embedding.py` (#390) runs import check 4 for real (E12):
an import job of a digest-valid package embedded with another model is refused
`EMBEDDING_MISMATCH` before any model, backend or sidecar step, naming both models
and both dimension counts (or saying this instance's count couldn't be read), with
no promise of re-embedding; a same-name package of another width is refused too.
It also checks that a model installed from a package is confirmed through Ollama's
model list: reported, not reported, and Ollama unreachable. Only Ollama is
replaced. `05_transfer.sh` runs it in the verify project's API container.

`scripts/tests/test_import_guard.py` (#391) runs concurrent import jobs with
Weaviate mocked: two spellings of one package file (`./x.tar.gz`, `a/../x.tar.gz`)
answer 409 `IMPORT_IN_PROGRESS`; a second import into a target another import is
building fails `IMPORT_IN_PROGRESS` naming the collection, whatever either job's
`on_conflict`, never builds, and leaves the first job's in-progress marker in place;
imports into different targets run side by side; a `rename` claims its new name and
frees the original. With the target created at the start of the build, as Weaviate
does, a second `abort`, `rename` or `replace` import is still refused
`IMPORT_IN_PROGRESS`, so the claim is checked to come before the existence check; a
refused job's `POST /import` answers 202 and registers nothing against the
collection; a target is free again after its import fails; a refused import leaves
the claim with its holder, so a third import of the target is refused too; the claim
comes before the `COLLECTION_DELETING` check; a refused import never reaches model
installation, the target stays claimed while its holder installs models, and a
target is free again after a failed model installation (#492); a start whose
first job record can't be stored releases the package name; and an import whose task
is cancelled before its worker runs frees the package name, then reads `failed`
`IMPORT_FAILED` with the cancelled message and logs a warning, a worker that starts late
runs nothing, and one that started is left to settle its own job (#871); one whose task
fails before its worker runs frees the package name, then reads `failed` `IMPORT_FAILED`
with the error's own type and message, logged with its traceback (#932). With an import's
cleanup held open, a completed, refused, failed or cancelled job still reads `running` and
its package and target stay claimed; when its terminal status is written, they and its
registration are free, also when a cleanup step raises (#1161). `05_transfer.sh` runs it
in the verify project's API container.

`scripts/tests/test_ingest_errors.py` (#290) checks that damaged or unreadable ZIPs are
refused as a whole with readable 400s naming their unreadable members (truncated archive,
wrong member offsets, bad CRC, also in a member that would be skipped, unsupported
compression, encrypted member, filesystem error), unexpected errors with a JSON 500 and a
logged traceback, which inputs are queued (JSON Lines direct and as members, #291; a direct
`.json.gz` and other gzip types skipped), and that gzipped JSON members are decompressed
within their limit with clear per-file errors. Since #298 it also checks a ZIP with damaged and
unsupported members together (`ARCHIVE_UNREADABLE`, generic remedy), `UPLOAD_WRITE_FAILED` when
saving the upload itself fails, names with a newline logged escaped in every ingest log line that
carries one, the retained `media_type` of gzipped files (`application/gzip`), and rechunk of a
retained `.json.gz`. Weaviate and source retention are mocked. `02_ingest.sh` runs it
in the verify project's API container, then checks a truncated ZIP and a ZIP of
`.json`, `.json.gz` and `.jsonl.gz` members through the proxy. `browser/ui_criteria.js`
(suite 06) checks that the Import page shows the API's message for a truncated ZIP and a
failing status poll, and that a new ingest and the next successful poll clear that error.
Since #394 it also checks, with the list, upload and polls stubbed, that the job ID and a
queued panel show as soon as an upload is accepted, before the first poll, and stay through a
failed poll; that the first answered poll replaces the panel while the job ID stays; and that
"Start Ingest" with no collection selected says so and sends nothing. Since #458 it also checks
that the job ID stays shown after the job ends, is left as it was by an upload the API refuses,
and is replaced by a later accepted upload.

`scripts/tests/test_zip_expansion.py` (#298) checks the total expanded-size cap on an
upload's ZIPs with a 1 MiB cap set through `MAX_ZIP_EXPANDED_BYTES` (`02_ingest.sh` passes it
to the container; the test sets it when absent): declared sizes over the cap refused before
any member is read, a total at the cap accepted and one byte over refused, one total for every
ZIP in the upload, counting when declared sizes understate, `.json.gz` and `.jsonl.gz` output
counted (concatenated streams and zero padding too), a corrupt gzip accepted and a truncated
one counted, a direct `.jsonl.gz` not counted, the cap passed after an unreadable member, no
member read and gzip counting stopped within one block once the cap is passed, gzip headers
that zlib refuses but the job reads (FHCRC with a bogus CRC, a reserved flag bit) still
counted, the count equal to what the job's gzip reader produces, zero padding and a long gzip
file name read in blocks, bytes read ahead past a stream's end counted once, the cap still
stopping a read through that buffer, ZIP damage found during the gzip count refused as
`ARCHIVE_UNREADABLE`, the exact message and `detail`, the 2 GiB default, and that ZIP work runs
in a worker thread while the event loop serves other work. `02_ingest.sh` runs it in the API
container, checks that the API takes the 2 GiB cap from `docker-compose.yml`'s
`MAX_ZIP_EXPANDED_BYTES`, then, at the default cap, sends `zip_over_declared.zip` (declares
2,049 MiB) and `zip_over_gzip.zip` (a gzip member expanding to 2,112 MiB) through the proxy,
checks each is refused with `ARCHIVE_TOO_LARGE` and the exact message, and that job polls sent
while the second is counted are answered within a second (a smoke check; the controlled test is
the one that tells off-loop from on-loop work). Cases there that use a large member of one
repeated byte only to reach the total store it uncompressed, so the ratio cap (#28) doesn't
refuse it first.

`scripts/tests/test_zip_limits.py` (#28) checks the member-count and compression-ratio caps with
a member cap of 20 set through `MAX_ZIP_MEMBERS` (`02_ingest.sh` passes it to the container; the
test sets it when absent): the settings and their 5,000 and 200 defaults, 20 entries accepted
and 21 refused before any member is read, folders, unsupported files, macOS metadata and members
leaving the archive all counted, the count per ZIP and winning over damage, 5,001 entries
refused at the default; the count the ZIP declares in its end-of-central-directory record (after
an archive comment, or in the ZIP64 record) refused before zipfile opens it, and winning over a
damaged central directory, a missing record still `ARCHIVE_UNREADABLE`, and the record reader's
results, zipfile's own ZIP64 output and `stage_uploads` included (#928); the central directory's
own headers counted where zipfile reads them (after an archive comment, in the ZIP64 layout,
with data prepended, folders, extra fields and member comments) and only until they pass the
cap, so a record that understates the count is refused before zipfile opens it, 2,000 entries
declaring one stopping at the 21st header and 20 declaring one accepted, a directory starting
before the file and a broken ZIP64 record refused `ARCHIVE_UNREADABLE` before zipfile opens it,
and a damaged header within the cap left to zipfile (#947); the ratio rule (under 1 MiB exempt,
exactly the ratio accepted), a declared ratio refused before anything is read, a stored member
and gzip output not counted toward the ratio, a member refused while read within a block of
passing the ratio, the expansion cap winning over the ratio and the ratio over an earlier
unreadable member; the count winning over the declared total, and the total over the ratio while
a member is read (#534); members whose path leaves the archive validated (a corrupt one refuses
the ZIP, an encrypted one makes it `ARCHIVE_UNSUPPORTED`), counted, never staged and listed in
`skipped`; and `detail.members` bounded to the ten members the message names, with
`members_omitted` (0 at exactly ten). `02_ingest.sh` runs it in the API container, checks that
the API takes `MAX_ZIP_MEMBERS` 5,000 and `MAX_ZIP_MEMBER_RATIO` 200 from `docker-compose.yml`,
then sends `zip_many_members.zip` (5,001 entries) and `zip_high_ratio.zip` (2 MiB of zeros,
Deflate) through the proxy and checks each is refused with `ARCHIVE_TOO_MANY_MEMBERS` or
`ARCHIVE_RATIO_TOO_HIGH` and the exact message and `detail`.

`scripts/tests/test_json_ingest.py` (#295) checks that ordinary JSON becomes readable
`key: value` text: dotted and indexed paths, scalar arrays on one line, file key order,
non-ASCII text and numbers as written, one element per top-level record, empty values and
files giving no chunks, element-schema files still rehydrated, a byte-order mark accepted,
converted text bounded by the chunker's per-file limit (a long key over many values fails
fast with bounded memory), and readable errors for invalid JSON in `.json` files and
`.json.gz` members. For #300 it also checks the bounds on what one JSON file may cost: the
blank lines between records charged to the text limit (exactly at the limit, and one dropped
record refunded), the 1,000,000-record cap (records with no text not counted; a file of
1,000,001 tiny records fails fast with a bounded peak and builds no elements; an
element-schema file's items counted too, items with no text included, before `partition_json`
runs, and the cap applied at and one past the edge when a retained element file is rechunked,
#321), the 30,000,000-byte input limit at and one past the edge (element-schema files and a
byte-order mark included), a `.json.gz` member that stops decompressing at that limit, the
exact messages, a job where over-limit files fail alone, the traced peak of deep long keys and
of an over-long scalar array, and that an element-schema file's first parse is freed before
`partition_json` runs. `02_ingest.sh` runs it in the API container, then ingests a nested
`plain.json` through the proxy and reads its stored chunks back to confirm they hold that text.
It then uploads `json_over_size.json` (30,000,001 bytes), `json_many_records.json` (1,000,001
records), `json_over_size_gz.zip` (a `.json.gz` member one byte over the limit when
decompressed), `json_over_size_member.zip` (a `.json` member one byte over the limit) and
`plain.json` together, and checks that the job is `partial`, each over-limit file fails with
its exact message, and `plain.json` is stored.

`scripts/tests/test_jsonl_ingest.py` (#291) checks that JSON Lines (`.jsonl`, `.jsonl.gz`)
becomes one `key: value` record per line, separated by blank lines, with one element per
record: object, array and scalar lines, lines with no text dropped, CRLF, a byte-order mark,
no final newline, trailing blank lines accepted and U+2028 kept inside its line. Every line
error names its line and only the first is reported (blank, invalid JSON, `NaN`, deep nesting,
non-UTF-8 with its byte offset); the 10,000,000-byte line limit and the 10,000,000-character
text limit are checked at and one past their edges, and a file far over the limit stops
being read at the line that passes it, with a small traced peak. The line limit counts neither
the line ending nor line 1's byte-order mark (#314): it is checked at and one past its edge
with `\n` and `\r\n` endings, with and without the mark, and a CRLF file gives the same
errors as an LF one. Lines 1 to 5 bytes over the limit, at the edge of the read window, fail
on their own line with `\n`, `\r\n` or no ending, with and without the mark. The
10,000,000-line cap (#314, #312) is checked at and one past its edge, with
blank lines and lines with no text counting, and reading stops at the line past it; a
`.json` file still keeps at most 1,000,000 records. Gzip: the
same text as plain, the `was decompressed, but` prefix (line, line-limit, text-limit and cap
errors), corrupt, truncated and over-size data. It also checks `source_type` `jsonl`, a job
that stores nothing for a bad file beside a good one, job-level outcomes (#314: empty files
complete with 0 chunks under every strategy, a file over the 10,000-chunk limit or the cap
fails and stores nothing, `context_aware` keeps one chunk per record), and rechunk of a
retained `.jsonl.gz`. `02_ingest.sh` runs it in the API container, then ingests a direct
`records.jsonl` and `records.jsonl.gz` through the proxy and reads their records back, checks
that `bad.jsonl` (malformed line 2) fails naming the line and stores nothing, and that
`jsonl_many_records.jsonl.gz` (10,000,001 `{}` lines, about 30 KB gzipped) fails with the
line-cap message and stores nothing.

`scripts/tests/test_large_corpus.py` (#312) checks, with Weaviate mocked, that retention
hashes and copies a file passed by path in blocks (its digest, size and bytes, a traced peak
that doesn't grow with the file, replace, a file that changes while it is copied
publishing nothing, and a `str` refused with `TypeError`, writing nothing (#893)), that a
48 MiB retained original goes through export and the import's source restore byte for byte
in bounded memory, that the re-chunk reader gives the chunks a
re-chunk gave, reads a later file only when its part is asked for, keeps a flat traced peak
over 10 and 40 files, refuses a missing blob before reading anything and keeps its messages,
and that `chunks_total` follows staging. `02_ingest.sh` runs it in the API image; in full runs
it then ingests a `.jsonl.gz` of 9,000,005 lines (576 MB decompressed, about 1.7 MB gzipped)
through the proxy, checks its retained original byte for byte in the API container,
re-chunks it (`chunks_total` = `chunks_written` = the collection's count) and replaces it with
a smaller file (`chunks_replaced` is the re-chunk's count; the index lists only the new
original, the large blob removed). That is #690's acceptance (a re-chunk of a collection larger
than the API container's memory budget completes) shown by proxy, not a memory-limit test: the
bound comes from the traced-memory tests above (the re-chunk reader's traced peak doesn't grow
with the number of files), while the full-run corpus is 576 MB decompressed but almost all `{}`
padding, so its re-chunk holds little text, and the API container has no memory limit in
`docker-compose.yml`.

`scripts/tests/test_ingest_estimate.py` (#614) checks, with Weaviate mocked and the rate file
in a temporary upload folder, the ingest time estimate: the rate (characters over seconds of
the last 20 stored parts, weighted by size) saved and read back after a restart, a malformed
file read as no rate and replaced, ignored and unsaved measurements, the file named outside
the startup sweep's prefixes with the older `ingest-rate.json` read until it exists, and a
failed save logged once (#896); the time left a job status computes (none before a measurement,
a countdown inside the part being stored never below 0, a failed file's 0, the "at least" flag
for files not reached, a file still being parsed (#896) and split files with more parts,
nothing for a job that isn't running, old records); and the per-file progress the job loop
records for a whole file, a split file (chunked only after its last part, one measurement a
part), a failed store (not a measurement), a file failing before any chunks (also as the last
file), a one-file job read before its first part (#896), and the cap on entries. `02_ingest.sh`
runs it in the API image with no network. On the stack, `02_ingest.sh` then checks that the
six-type job's finished status lists each file's chunk and character counts, all stored, with
no rate or time left, and that the real store left valid measurements in the API's
`UPLOAD_DIR/embedding-rate.json`.
`browser/ui_criteria.js` (suite 06) stubs job responses to check the Import page's progress
panel: "No estimate yet" before a measurement, the rate and "About ... left" ("Under a minute
left" without "about", #896), "At least ... left" for files not chunked yet and for a split
file with more parts, and a finished job's per-file counts (failed, done, earlier files not
shown) with no estimate.
`browser/ui_criteria.js` (suite 06) checks that the Import page's file picker accepts
`.jsonl` and `.jsonl.gz` and that its hint names JSONL.

`scripts/tests/test_delete_busy.py` (#40) checks that `DELETE /collections/{name}` answers
`409 COLLECTION_BUSY`, naming the job, while an ingest, export, import, tune or gold-standard
generation job is active, and that each kind's registration ends before its status turns
terminal. The request orderings are arranged with events: a job registered before the
delete, one registered while the delete waits for the writer guard (refused within a
second, not after the job), one registered once it holds the guard, and a job admitted
after a completed delete, which fails with "collection '<name>' was deleted while this job
was running" at its first store. Weaviate is mocked. `02_ingest.sh` runs it in the API
container, then deletes a collection while a real ingest is still embedding (`409`, data
in place), again after the job completes (`200`, still gone 10 s later), and checks that an
insert into a deleted collection fails without recreating it (auto-schema is off).

`test_delete_busy.py` also covers #302. A `DELETE` without `?confirm=true` (case-insensitive)
answers `400 CONFIRMATION_REQUIRED` before the collection is looked up. A `DELETE` held inside
its backend delete refuses new jobs: the ingest, export, tune and generate routes answer
`409 COLLECTION_DELETING` and leave nothing behind, generation without its one-second guard
wait, and an import of the collection ends `failed` with that code, with `abort` even before the
backend collection is gone, and at registration when the delete starts after its first check,
while a `rename` import of a collection still present completes under its new name; a delete
still waiting for another writer is not in progress, and one that waits behind a writer with no
job deletes once it lets go. A gold-standard start cancelled mid-preparation ends its
registration and leaves its session `cancelled`, and one whose preparation fails settles
nothing. Import-replace's own delete runs through `importer._run`.
`scripts/tests/test_write_counts.py` (#302, API container) checks `chunks_submitted` and
`chunks_accepted`: the writer's counts on each kind of failure, a retried file counted once, job
totals, a clean job's counts equal after each file's insert, and `null` on an older record.
`scripts/tests/test_mcp_delete.py` runs on the host with the MCP SDK stubbed and checks
`rag_delete_collection` sends `confirm=true` with `name` still its only input, and that
`rag_ingest_status` passes the write counts through unchanged. `02_ingest.sh` runs all three,
then checks on the live verify stack the `400` cases, a `confirm=TRUE` delete, and that a clean
job's three counts agree.
`browser/ui_criteria.js` (suite 06) stubs job responses to check the Import page's
"Submitted N · accepted N · stored N" line appears only when the counts differ, and an upload
answered `409 COLLECTION_DELETING` to check its message is shown.

`scripts/tests/test_job_lists.py` (#617, API image, no network) checks the running and recent job
lists: new records get `created_at`, `finished_at` on their first terminal status or when marked
interrupted, and ingest records `collection`, `files` and `owner`; who sees which job (a Developer
its own, a key its principal's, an Engineer everyone's including owner-less records); running jobs
always listed, finished ones from the last 24 hours, the newest 20; a pre-#617 record's last-saved
time standing in for `finished_at`; the order; sessions (generating, finished, without
`finished_at`, imported); the routes, their role, a malformed record left out, the lookups by ID
unchanged, the owner each start route hands its service; and no session `owner` or times in a
package or after an import. `02_ingest.sh` runs it, then `job_lists.py --operator` on the verify
project: the harness Developer and a throwaway `vfy-s-*` Developer-role key each ingest a file into
a throwaway `VfyJobs*` collection and see only their own job, with owner, collection, files and
times; the Engineer sees both; the Developer's export and import are listed for it and the
Engineer, not the key. `browser/ui_criteria.js` (suite 06) checks the pages' Running and recent
jobs lists: a real ingest found again after leaving the Import page, then stubbed lists for a
running ingest, generation and export that open by themselves, survive leaving the page and show
their result, row switching, one job per Transfer panel, the Import page's late poll answers
(#316: two answers in reverse order, a stale failure after success, a change of job and leaving
the page, each with a lookup held in flight), and the Engineer's owner column.

`scripts/tests/test_jobstore.py` (#23) checks the job store that keeps ingest, export, import
and tune job records across an API restart: an unbound store (no lifespan) is a plain dict
that writes nothing; status changes and terminal records are written at once, owner-only;
10,000 progress updates cause a handful of writes and the last one still reaches the disk; a
failed write raises nothing and keeps the previous file; ids can't name another path; startup
marks `queued`/`running` records interrupted (ingest `partial` or `failed`, the others
`failed` with `INTERRUPTED`), keeps unreadable files and logs them, and keeps the newest 200;
a real lifespan run marks a stored running export. While the API runs (#309), storing a
record past the limit removes the finished records saved longest ago, from memory and disk,
never a `queued` or `running` one, in the order of each record's own last write; and each of
the four job starts writes its first record from a worker thread, and when cancelled during
that write releases its guards and leaves no record (or, for ingest, upload folder), also when
that abandoned write fails (logged). A second export of a collection started during the
first one's write waits for it, then answers with the first job's id, which can be read, or,
if the first start was cancelled or its write failed, starts its own (#326); it answers at
once when the record is already stored, holds nothing if cancelled while it waits, and
exports of other collections never wait. The wait is bounded (#338): past it, the second
start gives up holding nothing and the route answers `409 EXPORT_STARTING` with no job id.
The bound counts once, from the second start's first wait: when the first start's write fails
and another start takes the slot, waiting again on that one doesn't restart it (#347).
An export task cancelled before its worker starts frees the collection's export slot and its
delete registration, then reads `failed` with the cancelled message and `error_code` `null`;
cancelled before its first step, it keeps no bookkeeping, and one cancelled once its worker
waits in the executor keeps an `_abandoned` entry, so a worker that starts late does nothing
(#926). One whose task fails before its worker starts is settled the same way, with the error's
own type and message, logged with its traceback (#926); one whose worker has started is left
to the worker, and one that ends normally leaves no bookkeeping behind (#529). Two rare cases
still leave an `_abandoned` entry that no worker comes to clear (documented, not fixed, #926): a task that
had run its first step whose queued executor item is cancelled before a thread takes it, and
one whose `to_thread` call itself raises (as at executor shutdown). An error that escapes the ingest worker is saved with the `failed` status, and a
cancellation that escapes it is named in `errors` and reads `partial` when files completed,
otherwise `failed` (#529).
`02_ingest.sh` runs it in the API container. With
`RAG_ALLOW_RESTART=1`, `02_ingest.sh` also restarts the API
(`docker compose restart --timeout 0 api`) while two uploads are part-way and checks that a
completed job reads back unchanged, the one that stored a file reads `partial` and the one
that stored none reads `failed`, both with the interruption message, and that each of those two has
one `interrupted` audit record with its job id (#577); `05_transfer.sh` does the
same for a completed export, an export interrupted part-way through a synthetic 30,000-chunk
collection (`failed`, `INTERRUPTED`, `chunks_written` kept) and an import of that collection
interrupted part-way (`failed`, `INTERRUPTED`). Tune has no live restart check: no tune
operation runs reliably long enough to interrupt, so `test_jobstore.py` covers it.

`scripts/tests/test_startup_sweep.py` (#377) checks the startup sweeps of what a killed job
leaves behind, in disposable folders. In `UPLOAD_DIR`, ingest staging is created as
`ingest-*` and export staging as `export-*` (#549), and both are removed with the `import-*`,
`rechunk-*`, `batch-verify-*` and `prepare-*` work directories, and document preparation's
`prepare-*.zip` and `prepare-*.json` temporary files (#640); in `EXPORTS_DIR`, `.build-*`
directories (export staging from earlier versions) and `.*.tar.gz.partial` and
`.*.tar.gz.age.partial` files are removed. Only those
names, and only a real directory or regular file as the name says: completed packages,
`ingest_configs/`, look-alike names, a file where a directory is expected and the reverse, and
anything in a sub-folder are kept. A symlink is never followed, at the top or inside a
removed directory, and sizes don't count what links point at. A failed removal is logged and
not reported as removed, and a missing exports folder is not created. A real lifespan run in a
child process removes both kinds and logs them by name and size. A second one, whose export
sweep fails, logs the error and still starts, with the ingest staging removed (#423). The
first run also removes a source-index save a crash interrupted
(`SOURCES_DIR/<collection>/index.json.<16 hex>.tmp`) and keeps the index beside it (#882).
`02_ingest.sh` runs it in the API container. With `RAG_ALLOW_RESTART=1`, `02_ingest.sh` checks
that its two killed ingests' `ingest-*` staging existed before its restart and is gone after it
(#423), and `05_transfer.sh` checks after its export restart that the interrupted export's staging
directory and temporary archive are gone, without removing anything itself, and that the
completed package from the top of the suite is still there.

`scripts/tests/test_reingest.py` (#22) checks that re-ingesting a name replaces it and that
same-named inputs don't collide. Admission: a name twice in one request keeps the last bytes,
repeated ZIP entries, the same path in two ZIPs and a direct upload against a top-level member
keep the last and list each earlier one in `skipped`; members in different folders stay
separate, `a/../b.txt` and `./c.txt` are queued with their real bytes under their normalised
names, paths leaving the archive are dropped, and labels keep the archive's own spelling.
macOS metadata in a ZIP (#378): a Finder-style ZIP queues its file and lists the
`__MACOSX/` AppleDouble member in `skipped`, a `._*` file beside its file and any other
`__MACOSX/` member are skipped the same way, names that only look like them are queued, and a
ZIP of nothing else is refused with `NO_SUPPORTED_FILES`. These members are still validated
(#455): a damaged `__MACOSX/` member refuses the ZIP with `ARCHIVE_UNREADABLE` and their bytes
count toward the expansion cap; `./__MACOSX/._r.txt`, `x/../__MACOSX/notes.txt` and
`d/./._e.txt` are matched by their normalised names and listed under the archive's spelling;
and a direct upload named `._notes.txt` is still queued. The
job: new names mark nothing; a replacement marks gold-standard sessions stale once, naming
the replaced files, before any insert, and deletes earlier chunks only after the insert; a
marking failure fails only that file and changes nothing; a failed lookup of the later files
is reported as the lookup, not the marking, and also changes nothing (#311); a failed insert keeps the earlier
version; a removal failure keeps the new chunks and reports `partial`; a deleted collection is
reported at the first lookup (#40). Also exact-name selection (#622): only the name's own
chunks are deleted or counted among word matches such as `a/report.pdf`, `Report.PDF` and
`report.pdf (part 1)`, over 10,000 word matches the collection is walked instead of queried,
a name has chunks only when stored exactly, and a non-default rule selects what it accepts;
the deletion by ID in batches of at most 10,000, never empty, and its bound, refused before
deleting; the precondition and final count,
retention releasing the name (also when the blob write fails, keeping shared digests), the
release saved before the new blob and entry (#880: a failed final save leaves the name
released, a failed release save keeps the index and logs that a re-chunk could rebuild the
earlier version, nothing to release still saves once; `sources.release` drops the name and an
orphan, keeps a shared digest, writes nothing for an unlisted name and refuses an unreadable
index; an ingest whose re-upload can't be read for retention still counts the file and leaves
the name listed by no digest, and when even that release can't be saved it is logged and the
file still counts), the
retained index's updates (#52: an unreadable index, invalid JSON, invalid UTF-8 or a read
error, is refused and left unchanged, and a store into it writes nothing; two threads storing
into one collection both keep their entries; index saves use unique temporary files and a
failed save keeps the previous index; an imported index is published with an atomic replace),
the #882 follow-ups (a new blob is published and fsynced, an existing one isn't rewritten;
`delete` drops the collection's lock and a later store makes a new one; the startup sweep
removes only `*.<16 hex>.tmp` leftovers in collection folders, skips a linked folder, logs and
keeps one it can't remove, logs a collection folder it can't list and sweeps the others (#892),
and needs no sources folder), and
rechunk coverage and per-(digest, name) rebuilds, rebuilding only names with stored chunks
while a missing blob is still refused (#311), also for one blob under 50 names with one
stored and a digest with none (only the stored name is parsed). A collection whose retained
names have no stored chunks is refused as having nothing to rebuild, before staging and, for
a rechunk or a re-embed with chunking parameters, before any job is created, with the route
answering 409 (#328). That check runs only for those two, after the `TUNE_IN_PROGRESS` and
`COLLECTION_DELETING` guards; a re-index and a collection with a stored listed name still
start a job. An invalid retained source index (a non-digest key, a non-object document, a
linked index, or one that isn't JSON or valid UTF-8, #52) refuses those two before any job is created, with 409 `SOURCE_INDEX_INVALID`,
the guards released and Weaviate never read, while a re-index and a re-embed without chunking
parameters still start; the guards answer first, leaving the other tune's guard held. These
are checked over HTTP through the app (#389). A Weaviate error during the check answers 503
`SERVICE_UNAVAILABLE` with no job, the guards released and the cause logged, not sent (#340),
also when the connection itself fails and for a re-embed with chunking parameters through its
route, while a re-embed without them still starts. A Weaviate error checking that the
collection exists answers 503 from each tune start, with no job, and `GET /tune/{collection}`
answers 503 when either that check or its re-chunk check can't read Weaviate (#349).
The same existence check in `POST /query`, `POST /goldstandard/generate`, `POST /collections`,
`DELETE /collections/{name}`, `POST /ingest/upload` and `POST /export` answers 503
`SERVICE_UNAVAILABLE` when Weaviate fails, naming the collection, with the cause logged, not
sent, and nothing run, created or saved; a collection Weaviate reports missing is still 404
`COLLECTION_NOT_FOUND` there, and one it reports present is still 409 `COLLECTION_EXISTS` at
create (#366).
Each of those 503s, the tune ones included, is also checked over HTTP through the app, so
the JSON 503 reaches the client (#369), and so does the 503 from the tune starts' re-chunk coverage check (#409).
Weaviate and sessions are mocked.
`02_ingest.sh` runs it in the API container, then, through the proxy, ingests a file twice
(one chunk set, `chunks_replaced`), a changed version (only its text remains, one digest
names it, the old blob is gone), a ZIP with `a/report.txt` and `b/report.txt`, a Finder-style
ZIP (it completes with no errors, stores only its file and lists the AppleDouble member in
`skipped`, #378), and two parts with one filename. With a real gold-standard session planted for the collection, it checks
that ingesting a new name leaves the session current and a replacing re-ingest marks it
stale, naming the file. Two concurrent uploads of one name must leave exactly one job's
version, whole: its chunk set, its digest, and `chunks_replaced` equal to the other job's
chunks. Two uploads of different files started together into one collection must both keep
their retained entries, and with the retained index replaced by text that isn't JSON,
`GET /tune/{collection}` answers 409 `SOURCE_INDEX_INVALID` and an ingest completes leaving
the index and the retained files unchanged; the index is then restored (#52). Replacing a name touches only that name (#622): with `a/report.pdf` (in a ZIP) and
`Report.PDF` stored, uploading `report.pdf` replaces nothing and uploading it again replaces
only its first set, and the other two keep exactly their chunks; the first upload leaves a
planted gold-standard session current. `exact_source.py` then checks the same selection in
real Weaviate on a scratch collection without a vectorizer, on both paths: a few word matches
read in one query, and over 10,000 walked; and over 10,000 earlier chunks of the name are
all deleted, in batches.
`browser/ui_criteria.js` (suite 06) stubs the job response and checks that the Import
page shows "Replaced N chunk(s) from a previous version" only when `chunks_replaced` is above
0, and the plain "N file(s) skipped:" heading with each entry's own reason.

`scripts/tests/test_citation_metadata.py` (#1108) checks a citation's date, page, time and link
with Weaviate replaced by fakes: `rag-metadata.json` loose, in a ZIP, nested, wrong, conflicting
and naming files that aren't there; `.srt` and `.vtt` parsing and its errors; the page or time of
each passage under every strategy; links for pages, YouTube and media files, and unsafe URLs
refused; a response without the new fields unchanged; a re-chunk keeping the URL and date; the
date a document was added, through uploads, failed uploads, re-chunks, re-embeds and packages; the
package format; and adding the properties to a collection that lacks them. `citation_fields.py`
then uses the real Weaviate, on a scratch collection made without the six properties: the three
queries answer before and after the upgrade, the upgrade adds exactly six properties and changes
no record or vector, an insert with them reads back, and a reindex completes. It also prints,
without judging it, what Weaviate answers when an insert or a query names a property the
collection lacks.

`scripts/tests/test_split_parts.py` (#621) checks that a file over the per-file limits is
stored as parts `<name> (part N)` instead of failing, with Weaviate replaced by an in-memory
collection that keeps the replacement helpers' contract (`accept` included): 13,000 JSON Lines
records of 600 characters under `context_aware`, and a `.jsonl`, a `.txt` and a `.json` over
10,000,000 characters (each failing on the code before #621); a file within the limits stored
as before; replacement of a name's whole family (a smaller, an unsplit and a newly split
re-upload) with neighbours such as `a/data.jsonl` and `Data.jsonl` untouched; a bad line, a
failed insert and a failed removal after part 1 (nothing stored, the earlier version whole);
a record over the chunk cap; the cuts, CSV headers, Markdown fences, a streamed Latin-1 file
and one no encoding reads, `overlap` sizing, the halving re-split and the `semantic` sentence
limit; re-chunk coverage and rebuild, export links, and `ChunkLimitError`. `split_parts.py` then
runs the same in the real ingest worker and Weaviate, on a scratch collection without a
vectorizer (embedding 13,000 chunks through Ollama takes this project about an hour): the
13,000-record file (`context_aware`) and a 10,519,499-character `.txt` (`fixed` 6,000) are
stored as numbered parts with the job's `split` entry, re-uploading the `.txt` within the
limits replaces every part and leaves the `.jsonl`'s parts untouched, and a bad line after
part 1 fails the file and stores nothing. `overlap_chunks.py` (suite 08) stores a
20,000-character file at 1,000/999 as two parts, each inside both window limits, that restore
it exactly, and `browser/ui_criteria.js` checks the progress panel's "1 file split into
parts:" list.
`05_transfer.sh` (E32) replaces a file, adds a second name for the new content, re-chunks,
and checks that only the new text comes back, under both names. It also adds a name with no
stored chunks to the retained index first, and checks that the rechunk doesn't rebuild it and
the index still lists it (E17, #311). It then ingests a whitespace-only file, which is retained with no
chunks, and checks that `GET /tune` doesn't offer re-chunking and gives the nothing-to-rebuild
note, and that `POST /tune/rechunk` and `/tune/reembed` with chunking fields answer 409
`SOURCES_REQUIRED` with no job (#328).

`scripts/tests/test_settings_validation.py` checks that invalid settings are
refused before backend, model or staging work, with every backend mocked.
`07_settings.sh` runs it in the API image with the repository mounted read-only
and no network (#386). Its embedded-source check reads `IMPLEMENTATION.md`, so
to run it by hand mount the whole repository (on the verify project, with the
exports from `stack.sh up`, as above):

```bash
docker compose run --rm --no-deps -v "$PWD:/repo:ro" -w /repo \
  api python scripts/tests/test_settings_validation.py
```

With only `scripts/tests` mounted (as for `test_session_import.py` above) the
other tests still run and the embedded-source check is skipped.

## Why integration tests

Every defect this project has actually produced was invisible to a unit test of
the same code:

- `.md` files could never be ingested — the `markdown` package was missing from
  the image, so `unstructured.partition.md` failed at import time. The function
  was correct.
- `PATCH /goldstandard/.../pair/...` returned 200 and silently rewrote approved
  content. The handler did exactly what it was written to do.
- Explicit vectors survive Weaviate's vectorizer — the entire import design
  rests on that, and only the database can confirm it.
- A recreated collection inherited a deleted one's chunking settings, because
  deletion removed two of the three things it should have.

These tests talk to the running API, the real Weaviate and the real model, and
drive the UI in a real browser.

## Batch faults and recovery across restart

Run the controlled regressions with the API dependencies installed:

```bash
python -m unittest discover -s scripts/tests -p 'test_batch*.py'
```

`05_transfer.sh` runs `test_batch_recovery.py` in the API container, `test_batch_recovery_fixture.py` in a new container from the API image, and `test_batch_implementation.py` on the host, so `all.sh` covers all three. The fixture test runs with `docker run --rm --network none` on the API image, with the repository mounted read-only, rather than `docker compose exec`, because it loads `scripts/verify/batch_recovery.py`, which it finds from its own `__file__`: the API container has no `scripts/` tree, and a script piped to `python -` has `<stdin>` as its `__file__`, not a path.

`batch_recovery.py` is the fault acceptance. It uses real Weaviate, synthetic
collections and the real embedding model. It injects final-create failures into
the test process, retains import/tuning recovery, restarts the API, then verifies
exact UUIDs, properties, vectors and sources. It also checks real completed-batch
rejection/partial acceptance, ingestion UUID rollback after a post-write read fault,
resumption of metadata cleanup after backend deletion, owned scratch cleanup and
retention of an unowned marker-like collection. It must not run against a
user's data stack: run it on the verify project.

`05_transfer.sh` runs it when `RAG_ALLOW_RESTART=1`: prepare, `docker compose
restart api`, check, then cleanup. It creates and deletes only the
`${RAG_TEST_PREFIX}BatchRecovery*` collections, archive and package folder it
records in its state file. The restart ends any job in progress on the stack.
Cleanup always runs, even after a failed check; the phase logs stay in
`/tmp/vfy_recovery_prepare.log`, `/tmp/vfy_recovery_check.log` and
`/tmp/vfy_recovery_cleanup.log`. The script accepts only a prefix starting with
`Vfy` (a guard on its destructive phases), so with any other `RAG_TEST_PREFIX`
the suite skips these checks and says why.

To run the phases by hand on a disposable stack:

```bash
bash scripts/verify/stack.sh up      # then paste the export lines it prints
docker compose exec -T api python - prepare < scripts/verify/batch_recovery.py
docker compose restart api
# Wait for /api/health to report healthy before the next phase.
docker compose exec -T api python - check < scripts/verify/batch_recovery.py
docker compose exec -T api python - cleanup < scripts/verify/batch_recovery.py
bash scripts/verify/stack.sh down
```

In a manual run, if interrupted, keep the recorded fixtures and run `check` after
restarting; run `cleanup` only after inspecting the result. Recovery journal and sidecar snapshots
live under `UPLOAD_DIR/collection_operations`, outside extraction workspaces.

## Layout

| File | Covers |
|---|---|
| `all.sh` | entry point; runs the suites and aggregates |
| `llm_sanity.py` | the LLM pre-check (#119): `all.sh` pipes it into the api container before the suites when a selected suite is in its `LLM_SUITES` (the suites that make real model calls; `27_telemetry` only with `RAG_VERIFY_TELEMETRY=1`) and `RAG_SKIP_SLOW` isn't 1. It asks one question with a known answer and calls the reply degraded when it is empty, over 600 characters, mostly non-ASCII, holds prompt-template fragments (a `#` heading named Instruction, Solution, Response or Input, a `<\|...\|>` token), runs over 3 lines or lacks the word "manager"; a degraded reply stops the run with the restart advice. Tested by `../tests/test_llm_sanity.py` |
| `lib.sh` | shared helpers: checks, job polling, cleanup |
| `07_settings.sh` | registered live settings validation suite; invokes the standalone helper |
| `settings_validation.py` | standalone, on the verify project after `stack.sh up`: `RAG_API=http://localhost:8081/api python3 scripts/verify/settings_validation.py`; invalid settings, valid defaults and saved round trips on a unique disposable collection; no LLM work |
| `lock.sh` | one verify run at a time: a second `all.sh` or suite exits 3 while another is running, because runs share collection names, scratch files and fixtures. An inherited lock is trusted only while its holder is an ancestor, so a suite orphaned by a dead run exits 3 instead of acting on a later run's project (#184). Tested by `scripts/tests/test_verify_lock.sh` |
| `fixtures.py` | the test corpus — six file types plus edge cases, stdlib only; `ui_ingest/` holds the files and `manifest.json` of suite 22 (#641) |
| `01_infrastructure.sh` | §10.5 — ports, health, config lifecycle, startup sweeps; the proxy answers `Host` localhost and 127.0.0.1 and refuses another with 421 (#664); six `POST`s, each sent once after about 5 s idle, never get a 502, and the running API keeps an idle connection open for more than 8 s (#1143, about 40 s); registers the pre-push helper regressions and embedded-copy synchronization check (#506) |
| `prepush.sh` | stack-free pre-push settings validation in a content-addressed API image plus automatic discovery of every embedded-copy check; no Compose or volume operations (#506) |
| `prepush_cache.py` / `prepush_runner.py` | API context digest and fail-closed unittest execution helpers for the pre-push gate (#506) |
| `../tests/test_error_envelope.py` | controlled JSON error envelope and dependency-failure 503 regressions through the app (#373), registered by suite 01 |
| `../tests/test_package_archives.py` | host-side: `package.sh` and `package-offline.sh` in a scratch git repository with `docker` stubbed hold exactly the tracked files of `HEAD`, and refuse outside a git top level (#384), run in a checkout reached through a symlink, and ignore the user's system and global git config (#447); embedded copies; registered by suite 01 |
| `../tests/test_offline_package_and_llm_sanity.py` | host-side: every embedded copy of `package-offline.sh` and `llm_sanity.py` in `IMPLEMENTATION.md` matches the file (#270); registered by suite 01 |
| `../tests/test_llm_sanity.py` | `llm_sanity.py`'s judgement and exit codes with `httpx` mocked (#119), in a container from the API image with the repository mounted read-only and no network; registered by suite 01 |
| `../tests/test_verify_all.py` | host-side, `docker` and `curl` stubbed: `all.sh` runs the LLM pre-check only when a selected suite calls the LLM and `RAG_SKIP_SLOW` isn't 1, stops before the fixtures when it fails (#119), and gives each suite's time in the summary (#1087); registered by suite 01 |
| `../tests/test_health.py` | controlled `/health/details` 503 body for a missing model and an unreachable Ollama or Weaviate, alone or together (#375, #415), and advisory memory (#415); the public `/health`'s status-only body and who may read the details (#750), registered by suite 01 |
| `../tests/test_installed_authlib.py` | the Authlib installed in the built API image is the version `api/requirements.txt` pins (#565), run in the image with no network; registered by suite 01 |
| `../tests/test_retrieval_import.py` (Transfer page check) | the Transfer page's `replace` option names the recovery collection (#385), in a container from the API image with the repository mounted read-only and no network, with `RAG_TEST_REQUIRE_UI=1` so a missing page fails; registered by suite 01 (#463), since suite 05 runs the file in the api container, which has no `ui/` tree |
| `../tests/test_collection_registry.py` | controlled collection-registry regressions (#388, #445): atomic save, a failed save keeps the old file, an unreadable registry is kept and logged, the folder is fsynced after the replace, startup removes interrupted saves' temporary files, and a failed startup sweep is logged and startup carries on (#488); registered by suite 01 |
| `memory_override.py` | helper for suite 01, on the host: the in-process `RECOMMENDED_MEMORY_GB` its memory checks raise past the allocation, derived from the `allocated_gb` `/health/details` reports (in external-Ollama mode, which reports none, from the API container's own `system_info.memory_info()` report, #981), so the status flips to `below_recommended` on any host (#536) |
| `../tests/test_memory_override.py` | host-side, standard library: the derived override makes `system_info.memory_info` report `below_recommended` with a note for allocations below and above the 12.35 GB a fixed 13 GB could flip, and no override without a usable allocation (#536); embedded copies; registered by suite 01 |
| `17_auth.sh` | §10.6 — authentication (#25): the endpoint/role matrix, sessions, origin rules, throttling, the operator command, account administration, service API keys, two-step verification (#607), per-collection access (#606), anonymous questions to one collection (#1109); registers `../tests/test_auth.py`, `../tests/test_collection_access.py`, `../tests/test_anonymous_qa.py`, `../tests/test_auth_enforcement.py` and `../tests/test_verify_auth.py`; opt-in restart check |
| `auth_setup.py` | the test accounts and their credentials file, and a role's login into a cookie jar; run by `lib.sh` (#25) |
| `auth_stack.py` | the stack checks of `17_auth.sh`, one per subcommand (#25) |
| `auth_headers.py` | the suite's session as `Cookie` and `Origin` headers, for the host-side Python helpers (#25) |
| `19_audit.sh` | §10.7 — the audit log (#29): who may read it, the records of logins, queries, collections, jobs, refusals and administration, filters, paging and the CSV, no secrets in the files, concurrent writers; registers `../tests/test_audit.py`, `../tests/test_pii_patterns.py`, `../tests/test_input_filter.py` (the input filter and limits, #1110), `../tests/test_retrieval_gate.py` (the retrieval gate, #1111) and `../tests/test_question_gate.py` (the question gate, #1113); opt-in restart check |
| `audit_stack.py` | the stack checks of `19_audit.sh`, one per subcommand (#29) |
| `../tests/test_audit.py` | API image, no network: record shape, rotation and retention, concurrent writers (threads and a second process), the three settings, write failures, job records, the middleware's rules, `GET /audit` and the CSV, the operator command's records, embedded copies (#29) |
| `18_lan.sh` | §2.5 and §10.5 — LAN mode (#26): the real override resolved without starting it; registers `../tests/test_lan_mode.py`; with `stack.sh run --lan`, the running LAN project on loopback |
| `lan_config.py` | host-side, standard library: `docker-compose.lan.yml` as `docker compose config` resolves it, at the default port and `RAG_LAN_PORT=8443` (#26) |
| `lan_stack.py` | the stack checks of `18_lan.sh` in a `--lan` run, one per subcommand (#26) |
| `../tests/test_lan_mode.py` | API image, no network: `RAG_LAN_MODE` parsing, the startup refusal (also through `import main`), `.env` keys starting `COMPOSE_` left to Compose while any other unknown key is refused (#1203), the certificate step, both nginx configurations, `lan_stack.py`'s rate-limit check against faked answers (#598), embedded copies (#26) |
| `docker-compose.lan.verify.yml` | the harness overlay of a `--lan` run: TLS on loopback at the verify port, the verify image for `tls-init`, reserved test names (#26) |
| `docker-compose.external-ollama.verify.yml` | the harness overlay of an `--external-ollama` run, loaded last: the api's `OLLAMA_PORT`, weaviate's `TEXT2VEC_OLLAMA_APIENDPOINT` and the ollama-relay's `OLLAMA_RELAY_PORT` at `RAG_VERIFY_OLLAMA_PORT`, the native Ollama's port (#954, #966) |
| `16_api_paths.sh` | ingest, query, metrics and health API paths (#399), run last by suite 01: `NO_SUPPORTED_FILES`, `JOB_NOT_FOUND`, schema rules, the proxy's `/api/` timeouts, `/metrics/latency`, a default query and its metric (LLM); opt-in restart and first-start checks |
| `../tests/test_api_paths.py` | controlled ingest error, `/query` default, §6 prompt, query metric, retrieval-config file, ingest-config file (#515), `/metrics/latency` and `/health` probe regressions (#399), registered by `16_api_paths.sh` |
| `../tests/test_ollama_entrypoint.py` | `ollama/entrypoint.sh` with stub commands, on the host: skip present models, timed pull, retries (#399), registered by `16_api_paths.sh` |
| `02_ingest.sh` | §10.1 — six types, ZIP, unreadable archives and `.json.gz` members, the ZIP expansion cap, ordinary JSON text and its input, record and text limits, JSON Lines, five strategies, merge rule, partial failure; in full runs, a large JSON Lines corpus ingested, retained, re-chunked and replaced (#312) |
| `03_query.sh` | §10.2 — four retrieval modes, citations, latencies, answer style |
| `../tests/test_metrics.py` | controlled metrics-file regressions (#374): a failed write keeps the answer, the bound, crash-safe compaction, reload after a restart; registered by suite 03 |
| `../tests/test_citation_score.py` | controlled citation-score regressions (#376): each metric's distance-to-score conversion, best first, missing values and unknown metrics as `null`, a failed metric read as the 503, the metric read on every query; registered by suite 03 |
| `citation_score.py` | helper for suite 03 (#376), run in the API container: citation scores of known vectors on a real Weaviate for each distance metric, and after a collection is recreated with another metric |
| `query_embedding.py` | helper for suite 03 (#936), run in the API container: Ollama's two embedding endpoints compared for one text, the API's query vector against Weaviate's stored one, and `dot` and `l2-squared` collections citing their own fixture with the `semantic` mode's scores |
| `08_overlap.sh` | called by suite02 (and thus all.sh); runs `test_overlap_chunks.py` in the API image with the repository mounted read-only and no network; real parser/ingest/Weaviate text-storage check on an owned fixture with vectorization disabled; optional `RAG_OVERLAP_REAL_EMBEDDING=1` model acceptance |
| `overlap_chunks.py` | helper for suite08; asserts nonempty text/windows, exact coverage/overlap, tail bounds, and a file over the output limits stored as parts inside them (#621) |
| `../tests/test_overlap_chunks.py` | controlled overlap-window, per-file limit, ingest-worker and tuning-budget (parts, #621) regressions and the `IMPLEMENTATION.md` mirror check, registered by suite08 (#340) |
| `04_goldstandard.sh` | §10.3 — generation, the 409 and 422 guards, review 404 codes and empty-edit refusal (#381), export schema, export name refusals (#370) |
| `../tests/test_session_persistence.py` | host-side: the `IMPLEMENTATION.md` copies of the files it names (the session-persistence sources, `04_goldstandard.sh`, `12_persistence.sh`, this README and others) match them, registered by `12_persistence.sh` (#267) |
| `../tests/test_goldstandard_review.py` | controlled PATCH/regenerate 404 codes for unknown sessions and pairs, and the empty-edit refusal (#381), registered by `04_goldstandard.sh` outside the slow gate |
| `../tests/test_goldstandard_exports.py` | controlled gold-standard export folder, name rule, overwrite and refusal regressions (#370), exports-folder refusal and replace-not-follow write (#402), registered by `10_validity.sh` |
| `../tests/test_session_validity.py` | controlled retained-session validity, historical export guard, durable pre-replacement stale markers, their rollback on abort and the real tuning abort branch (#93, #275), registered by `10_validity.sh` |
| `05_transfer.sh` | export/import/tuning — E5–E20, E23 and E26–E40, encrypted packages (#27); destructive replace fidelity, live metadata and model checks, controlled regressions and source drift; a lowercase-first collection name end to end (#372); downloading a package and expiry (#677) |
| `../tests/test_ingest_errors.py` | controlled upload-unpacking error and `.json.gz` member regressions, registered by ingest |
| `../tests/test_zip_expansion.py` | controlled ZIP expansion-cap (1 MiB cap from env) and off-event-loop regressions, registered by ingest |
| `../tests/test_zip_limits.py` | controlled ZIP member-count (cap of 20 from env), ratio, escaping-member and `detail` bound regressions (#28), registered by ingest |
| `../tests/test_json_ingest.py` | controlled ordinary-JSON conversion regressions, registered by ingest |
| `../tests/test_jsonl_ingest.py` | controlled JSON Lines reading, conversion, limit and gzip regressions, registered by ingest |
| `../tests/test_delete_busy.py` | controlled delete-while-busy registry, request-ordering and job-report regressions, registered by ingest |
| `../tests/test_jobstore.py` | controlled job-record persistence, throttling, startup marking and retention regressions, and cancelled export and ingest jobs (#529), registered by ingest |
| `../tests/test_reingest.py` | controlled re-ingest replacement, exact-name selection (#622), same-name upload, macOS ZIP metadata, retention and rechunk-coverage regressions, registered by ingest |
| `../tests/test_split_parts.py` | controlled regressions for files over the per-file limits stored as parts (#621): the reviewer's 13,000 records, files over 10,000,000 characters, family replacement, all or nothing, cuts, CSV, Markdown, encoding, `overlap` sizing, re-chunk and export links, registered by ingest |
| `../tests/test_large_corpus.py` | controlled large-corpus regressions (#312): retention by path in blocks, a large retained original through export and import, the re-chunk reader staging one part at a time and its refusals, `chunks_total` following staging; registered by ingest in the API image with the repository mounted |
| `../tests/test_ingest_estimate.py` | controlled ingest time-estimate regressions (#614): the measured rate saved across restarts, the time left per file and job, per-file progress from the job loop; registered by ingest in the API image with no network |
| `split_parts.py` | helper for ingest (#621), run in the API container: on a scratch collection without a vectorizer in the real Weaviate, files over the per-file limits are stored as parts, a smaller re-upload replaces every part, and a bad line after part 1 stores nothing; the collection is removed afterwards |
| `exact_source.py` | helper for ingest (#622), run in the API container: on a scratch collection without a vectorizer in the real Weaviate, replacing `report.pdf` deletes only its earlier chunks and `_source_has_chunks_sync` answers by exact name, with a few word matches (`page`), over 10,000 (`walk`), and over 10,000 earlier chunks of the name itself, deleted in batches of 10,000 (`bulk`); the collection is removed afterwards |
| `../tests/test_collection_spelling.py` | controlled regressions for per-collection state keyed by the stored collection name (#372), registered by ingest |
| `../tests/test_session_import.py` | controlled import/persistence/generation regressions, registered by transfer |
| `../tests/test_source_index_boundary.py` | controlled source-index identity, early import refusal, unresolvable chunk-source refusal and export read-boundary regressions, and an index that isn't JSON answering `SOURCE_INDEX_INVALID` at the tuning options, refusing export and left unchanged by an ingest (#52), registered by transfer |
| `../tests/test_export_snapshot.py` | controlled export writer-guard regressions: a mid-export re-ingest can't change the package, busy and waiting writers, guard release (#509), a cancelled export's status (#521) and its slot and registration (#529), only its own collection blocked, a waiting replace-import and a query during an export (#520), registered by transfer |
| `../tests/test_batch_recovery.py` | controlled writer, import and tuning recovery regressions, registered by transfer |
| `../tests/test_batch_recovery_fixture.py` | controlled check that the import package `batch_recovery.py`'s `write_import_package` writes passes the importer's real digest and source checks; run in the API image with no network and the repository mounted read-only, registered by transfer |
| `../tests/test_package_listing.py` | controlled package-listing regressions (#383): the listing reads each archive only up to its manifest, new archives put the manifest first, an oversized manifest and other unreadable files are listed `readable: false`, and so is a manifest with a wrongly typed listed value (#451); headers are read with import's bounds, so a 200 MiB long-name record is refused unread and it, an oversized PAX record and a global PAX header are listed `readable: false`, while a writer package lists, and member names over 1,024 bytes for each entry the member cap allows are listed `readable: false` (#1050); a package with more entries than the member cap, implied folders counted, is listed `readable: false` and one at the cap lists (#1053), and members read past are not kept (#1062); run in the API image with no network, registered by transfer |
| `../tests/test_package_download.py` | controlled package download and expiry regressions (#677): the record of exported packages, `expires_at`, `GET /packages/{filename}` (deletion after a complete download only, HEAD, names, roles, access, busy), an interrupted download, the sweep and the audit records; registered by suite 05 |
| `../tests/test_session_implementation.py` | exact embedded source checks, registered by transfer |
| `../tests/test_batch_implementation.py` | host-side: exact embedded source checks for `api/main.py`, the Weaviate client, the batch-write, recovery, import and tuning services and their verify scripts, and the restart-recovery block of `05_transfer.sh` with stubbed commands (refused-prefix skip, `RAG_ALLOW_RESTART`, the #152 refusal), registered by transfer |
| `../tests/test_citation_metadata.py` | controlled regressions for a citation's date, page, time and link (#1108): the metadata file, subtitles, positions, links, response shape, re-chunk, the added date, package format and the schema upgrade, registered by ingest in the API image with the repository mounted |
| `citation_fields.py` | helper for ingest (#1108), run in the API container: on a scratch collection made without the six citation properties in the real Weaviate, the queries before and after the upgrade, records and vectors unchanged by it, an insert with the properties, and a reindex; the collection is removed afterwards |
| `../tests/test_chunk_limits.py` / `../tests/test_insert_chunks.py` | controlled chunker per-file limits, chunk ceiling and semantic floor (#111) / insert batching and the "index not ready" retry, registered by ingest in the API image with the repository mounted (#386) |
| `../tests/test_embed_batching.py` | controlled embedding writes (#613): a write that leaves vectors to Weaviate's `text2vec-ollama` uses `fixed_size(10, 1)` batches and one with every vector `dynamic()`; only objects whose embed request timed out in Weaviate are sent again, at most twice, with the write counts and rollback unchanged, and no other failure is retried. Registered by ingest in the API image with the repository mounted, after which ingest writes 45 vectorless chunks to a scratch `<prefix>EmbedBatch` collection on the real Weaviate and Ollama and checks they are all stored, through `fixed_size(10, 1)` and never `dynamic()`; the collection is removed afterwards |
| `../tests/test_corpus_rules.py` | controlled: the corpus preparation rules the Import page offers (`ui/public/corpus-preparation-rules.md`) state every ingest limit as the chunker, the ingest pipeline, the settings defaults, the chunk-setting bounds, `docker-compose.yml` and the proxy define it, and no other number (#615), registered by ingest in the API image with the repository mounted |
| `../tests/test_corpus_rules_estimates.py` | controlled: the chunk counts the corpus preparation rules give hold for the real chunker for every strategy, on files built at the rules' targets, which are never refused for the text or chunk limits (#615), registered by ingest in the API image with the repository mounted |
| `../tests/test_scanned_pdf_ocr.py` | an image-only (scanned) PDF is read by OCR through the ingest pipeline's own parser, and the installed Pillow is the version `api/requirements.txt` pins (#522, #524); run in the built API image with no network, registered by suite 02 |
| `../tests/test_model_bundle.py` | controlled bundled-model install safety, E21 and E22 with a temporary store, registered by transfer in the API image with the repository mounted (#386) |
| `../tests/test_settings_validation.py` | controlled settings refusals before work, registered by settings in the API image with the repository mounted (#386) |
| `../tests/test_anthropic_answer.py` | controlled: the optional hosted answer model (#1105): its settings and refusals, the exact request, each failure, the key and question kept out of logs, a collection's answer settings (#1106) giving both providers the same prompt, the health and model checks, and the overlay; the Anthropic API mocked at the HTTP transport; registered by settings in the API image with the repository mounted |
| `anthropic_config.py` | host-side, standard library, run by suite 07: `docker-compose.yml`, alone and with each other mode file, with and without `docker-compose.anthropic.yml` as `docker compose config` resolves them; only the api's three settings and the key file's secret may differ, and Compose refuses the overlay without `ANTHROPIC_API_KEY_FILE` (#1105) |
| `../tests/test_answer_config.py` | controlled: a collection's answer settings (#1106): validation, the exact request sent to Ollama with and without them, isolation between collections, roles and access, damaged files and failed lookups (#1158), and delete, create, export, import and rebuild; Weaviate and Ollama faked; registered by settings in the API image with the repository mounted |
| `../tests/test_reference_lookup.py` | controlled: exact text for references in a question (#1107): the source file's rules, what is and isn't recognized, exact insertion, not-found replies with no model call, a hosted answer model (#1105) that never gets the text, unusable sources and the overlay, with invented texts; Weaviate, Ollama and the Anthropic API faked; registered by settings in the API image with the repository mounted |
| `../tests/test_retrieval_controls.py` | controlled collection list rows and retrieval-mode dispatch, registered by retrieval (suite 11) in the API image with the repository mounted (#386) |
| `20_offline_model.sh` | the Hugging Face libraries run offline in the api container (#618): the pre-cached sentence-transformers model loads with no Hugging Face call; `DO_NOT_TRACK` is `1` in the running api container (#695); registers `../tests/test_offline_ingest.py` (#695, #640) |
| `../tests/test_offline_ingest.py` | API image, no network: real ingest jobs of every supported type (`.txt`, `.md`, and `.pdf`, `.docx`, `.csv`, `.json` from `fixtures.py`; backends faked) complete with every name lookup and non-Unix connect refused and recorded from before the API is imported, so nothing may dial out; `DO_NOT_TRACK` is set and the bundled spaCy model `en_core_web_sm` is the version `unstructured` expects (#695); a `.txt` and a `.md` are also prepared with a stub LLM, their parts checked by the real parser (#640); registered by `20_offline_model.sh` |
| `22_ui_ingest.sh` | §10.9 — ingest through the web UI (#641): every supported type, a ZIP of mixed types, a file split into parts and (full runs) a Prepare and Import, each into a new collection with no stub; a broken PDF, an unsupported type and an over-limit ZIP fail cleanly |
| `browser/ui_ingest.js` | the browser side of suite 22: the Import and Prepare pages driven as a user does, the observations printed as one JSON line (#641) |
| `ui_ingest_weaviate.py` | helper for suite 22, run in the API container: the `VfyUiIngest*` collections' documents and chunk text, read only (#641) |
| `ui_ingest_check.py` | the checks of suite 22, one per subcommand, on the host, and its cleanup (#641) |
| `23_llm_split.sh` | the build and answer models (#671): registers `../tests/test_llm_split.py`, run in every run but an external-Ollama one; in full runs only, with `BUILD_LLM_MODEL` set to a small model, preparation and gold standard use it and query uses the answer model; skipped in external-Ollama mode, since it pulls and deletes a model (#673) |
| `llm_split.py` | helper for suite 23, run in the API container: pulls the small model, runs the three tasks through the services' code and prints the models Ollama reports answering each (#671); refuses in external-Ollama mode (#673) |
| `../tests/test_llm_split.py` | host-only, standard library: `llm_split.py` with stand-ins for `httpx`, `config`, `services` and `time.sleep`: the model pull tried again on a 5xx (3 attempts, waits of 5 s and 10 s) and not on a 4xx or a request error, a failed pull reported as `setup_error` with no task run; and suite 23 turning that into one failed check and no other (#922), registered by suite 23 |
| `24_query_only.sh` | §2.6 and §10.11 — query-only mode (#670): the overlay resolved without starting it; registers `../tests/test_query_only.py`; the start-up refusal of a non-boolean `RAG_QUERY_ONLY`; the loader's refusal on a full instance; with `stack.sh run --query-only`, build and export, `stack.sh query-only-mode`, then the load, the refusals, access and Q&A on the query-only instance, and a key package loaded with its key file on standard input and refused `KEY_FILE_REQUIRED` without it (#676) |
| `26_external_ollama.sh` | §2.7 and §10.12 — external-Ollama mode (#673): registers `../tests/test_external_ollama.py` and `../tests/test_check_external_ollama.py`; with `stack.sh run --external-ollama`, no ollama service, the relay's allow-list (#972), `python -m ollama_check`, `/health/details`, ingest through the host's Ollama, the refused export with models, an import back, a reindex and, outside `RAG_SKIP_SLOW`, hnsw and semantic questions |
| `27_telemetry.sh` | optional Collector acceptance (#285, #517): default-disabled check and guarded enabled traces, metrics, logs and outage acceptance; run with `stack.sh run --telemetry` |
| `telemetry_e2e.py` | full optional telemetry acceptance: pinned Collector startup, OTLP traces/metrics/logs, and outage/recovery behavior; invoked by `27_telemetry.sh` |
| `telemetry_guard.py` | host-side policy checks for the resolved telemetry Compose overlay, pin, mounts, resource bounds and network isolation |
| `../collector_offline.py` | offline Collector packaging/install helper: narrows multi-platform saves to the inspected architecture, verifies pinned config/layers, and reconstructs a clean Docker archive |
| `../tests/test_collector.py` | offline archive corruption and identity, installer preflight, Compose overlay/guard, Packager, and pinned operator-config validation regressions; registered by `01_infrastructure.sh` |
| `../tests/test_telemetry_capture.py` | API-image capture receiver checks for OTLP evidence, resource identity and state transitions; registered by `01_infrastructure.sh` |
| `../tests/test_telemetry_implementation.py` | embedded telemetry implementation copies match their source files; registered by `01_infrastructure.sh` |
| `../tests/test_check_external_ollama.py` | host-side, standard library, run by suite 26 in every run: `scripts/check-external-ollama.sh` with stub `uname`, `lsof`, `ss`, `ip` and `docker`: loopback and docker0 pass, a wildcard or LAN address warns (exit 3), nothing listening fails (exit 1), `--host-only` skips the container check (#673), `--host-only --port N` checks another port and a bad one is a usage error (#954) |
| `query_only_config.py` | host-side, standard library: `docker-compose.yml` with and without `docker-compose.query-only.yml` as `docker compose config` resolves them; only the api's `RAG_QUERY_ONLY` may differ (#670) |
| `../tests/test_query_only.py` | API image, no network (also on the host): `RAG_QUERY_ONLY` parsing, the refused and kept routes, the refusals through the app and their order, `query_only` in the user answers, `lan_mode` in the user answers (#676), the loader (usage, refusals, lock, passphrase, a key package's key file on standard input with `KEY_FILE_REQUIRED` and `KEY_FILE_INVALID` (#676), results `success`/`refused`/`failed`/`interrupted`, the Ctrl-C handler) and the access of a collection it creates (#670) |
| `../tests/test_anonymous_qa.py` | API image, no network (also on the host), from `17_auth.sh`: anonymous questions to one collection (#1109): `RAG_ANONYMOUS_QA` and the limits' ranges, the hosted-model daily cap, the overlay, the routes' policy, opening and closing with each refusal in order, the scope (no other collection, restricted, deleted, a damaged setting), the pipeline's arguments and failures, each limit with `Retry-After` and the daily count on disk, cross-site refusals, no question, answer or address kept, the proxy location, and that exports and copies don't carry the folder |
| `25_weaviate_upgrade.sh` | the Weaviate upgrade path (#805), full runs only: the previous Weaviate (`RAG_WEAVIATE_FROM`, else `origin/main`'s pin) writes data on a throwaway volume, the checkout's reads it back, and again after a Raft snapshot and a restart; only on the verify project |
| `weaviate_upgrade.py` | helper for suite 25, on the host with the docker CLI: the throwaway container, volume and internal network of the verify project, the steps and their checks; its client part runs in one-off api-image containers (#805) |
| `../tests/test_suite_registration.py` | host-only: the suites above run the files #386 registered and `check` their status, registered by infrastructure |
| `suite_inputs.json` | the map of what each suite reads (#1088): `full_run` (files every suite depends on), each suite's `files`, `also` and `refs`, and `no_suite` (files no suite reads) |
| `suite_inputs.py` | host-side, standard library only: `plan` decides which suites a re-review runs and which carry over, and `record` writes the record for the recap; used by `rag-pr-review-tests`, not by `all.sh`. See "Suites carried over on a re-review" |
| `../tests/test_suite_inputs.py` | host-only, needs a git checkout: each reason for a full run, each refusal to write a record, and the map covers every suite, every tracked file and what each suite's tests name; registered by suite 01 |
| `../tests/test_check_review_loop.py` | host-only, needs git: `../check_review_loop.py` passes a real dev-doc review loop and refuses faked ones, each with its rule named (#1205); registered by suite 01 |
| `../tests/test_ci_workflow.py` | host-only: the CI workflow's trigger, permissions, action pins, verify-project sequence, logs artifact, model cache, per-PR/push concurrency, the README badge and embedded copies (#24, #538), registered by infrastructure |
| `../tests/test_security_scan_workflow.py` | host-only: the security-scan workflow's triggers, permissions, action pins and tool checksums, its five scan jobs, the Compose rules in `.semgrep/compose-rules.yml`, the SARIF upload and artifact before each gate, `../security_gate.py` on sample reports and its baseline matching, the committed `.github/security-baseline.json`, and the README and CONTRIBUTING text (#1230), registered by infrastructure |
| `../tests/test_prepush.py` | host-only: content-addressed API context cache, skipped/empty unittest rejection, and isolation/discovery guardrails (#506), registered by infrastructure |
| `../tests/test_prepush_implementation.py` | host-only: exact `IMPLEMENTATION.md` copies of the pre-push gate, contributing guidance, infrastructure runner and workflow checks; registered by infrastructure and auto-discovered by the pre-push gate |
| `../tests/test_weaviate_pin.py` | host-only: the Weaviate image is a plain release tag, stated the same in the offline packaging list, README, SPECIFICATIONS.md and the embedded copies, and Dependabot ignores its updates (#530); the nginx tag in SPECIFICATIONS.md's compose copy and 11.3 image list matches docker-compose.yml (#665), registered by infrastructure |
| `../tests/test_proxy_keepalive.py` | host-only: uvicorn's `--timeout-keep-alive` (`api/Dockerfile`) is longer than nginx's `keepalive_timeout` for the API in `proxy/nginx.conf` and `proxy/nginx.lan.conf`, both are set, no compose file replaces the api's command, and the embedded copies match (#1143); registered by `01_infrastructure.sh` |
| `../tests/test_weaviate_upgrade.py` | host-only: suite 25's helper with a fake `docker`: the tags it upgrades between and its refusals, the read-back comparison, the labels, no published port, the internal network, the snapshot settings, the step order, stopping at a failure, removal after a pass and a failure, never an image; the embedded copies (#805), registered by infrastructure |
| `../tests/test_upgrade_backup.py` | host-only: the README's 1.1.0 → 1.2.0 upgrade blocks, run as written under bash, `zsh -c` and interactive zsh with comments off, against stub `docker`, `git` and `curl`; the stub docker accepts only mounts inside its temp directory and only the README's two container commands: no block holds a `#` comment line; the backup skips a missing volume (a wrong prefix) and counts only existing volumes' archives, and writes each copy to a `.tmp` file that replaces the archive only once `gzip -t` passes, so a failed or corrupt copy prints `backup FAILED` and keeps an earlier archive; the rollback is gated on `git checkout v1.1.0` and checks every archive (`gzip -t`, `tar tzf`) and volume before it empties any, and a failed restore stops before `compose up`; alpine is pinned by version and digest; git ignores `backups/` (#679, #693), registered by infrastructure |
| `../tests/test_backup_scripts.py` | runs from the host, standard library plus the docker CLI: `scripts/backup.sh` and `scripts/restore.sh` (#848) on throwaway volumes of a random project of their own (`rd848t<hex>`, with compose's labels, removed afterwards), run from a scratch git checkout with their own `HOME`: a backup then a restore gives back every file, folder, link, mode and owner; every volume gets its own key, and no two keys match over two runs; the backup folder (0700) holds only `.tgz.age` archives and `.key` files (0600), with no unencrypted archive and no key in the output; a missing volume is skipped and a running container of the project is stopped, not removed; a wrong key, a missing key file and a damaged or cut archive change nothing and stop nothing, and a wrong key or a Docker error in the check shows what age or Docker said; an extraction that fails after the check (a damaged copy fed by a docker wrapper) leaves the volume unchanged, its root's mode and owner included; a Docker error in the key step is shown, with no line holding a secret key; the prefix and location refusals, and the checkout named in another case refused where the filesystem ignores case; both scripts use the project name Compose gives in the checkout (an override `name:`, with `COMPOSE_PROJECT_NAME` from the environment or `.env` winning, and the files in `COMPOSE_FILE`), and stop, printing no value from `.env`, when Compose refuses the configuration (#1121); the closing hint gives the command the stack was started with, or general examples when the containers' labels are missing or differ (#1131); `--restart` starts again only the service that ran, in the same container, also after a failed volume, a stop that fails and a SIGTERM (one that cuts the stop short included), with the project folder the stack was started in, reports a failing start, and refuses before stopping anything when the labels differ, Compose can't read the files or the containers can't be listed (#1122); the README's restore example restores the five volumes every install has (#1123); the age image pins (the README's alpine, an exact `age` package), its tag following the whole Dockerfile and the age folder (a stub docker: a new digest, an added instruction, an added or changed parser directive, or a file added to or changed in `scripts/age` gives a new tag, a comment, a blank line or a `# key=value` comment after the first comment doesn't, and removing the added file gives the tag back, #852, #856, #862; with no `sha256sum` the same tag from `shasum`, and with neither a refusal before any build; an unreadable entry in `scripts/age` stops `rb_image` before any docker call, and the listing leaves `pipefail` off in the scripts that source it, #937), a volume holding an interrupted restore's `.rag-docker-restore.*` folder backed up without it, the folder left in place, and restored without it (#856), and `*.key` in `.gitignore`. Skipped, with a message, only when the docker CLI is missing; it builds the age image (`scripts/age`) if this machine doesn't have it, which needs the network. Registered by infrastructure |
| `../tests/test_version_agreement.py` | host-only: the first-party version strings agree with each other, not with a fixed version: `ui/package.json`, the root versions in `ui/package-lock.json`, `mcp/mcpapp.py`, the two `service.version` defaults in `api/services/telemetry.py` and `RAG_OTEL_SERVICE_VERSION` in `docker-compose.telemetry.yml` and `docker-compose.telemetry.verify.yml` (#605, #656), registered by infrastructure |
| `../tests/test_ui_dependencies.py` | host-only: the copy of `ui/package.json` embedded in `IMPLEMENTATION.md` (`### ui/package.json`) is the file, exactly, so a UI dependency bump that misses the copy fails (#532), registered by infrastructure |
| `../tests/test_tailwind_output.py` | runs from the host, standard library plus the docker CLI: the built UI CSS keeps what the Tailwind 4 migration relies on (RD-157, #773): the `prose` and `prose-sm` rules, `relative`, `hover` on every device with no `@media (hover: hover)`, and the `@source` globs with automatic detection off (a sentinel `.jsx` file under `ui/src/` is scanned, a sentinel `.md` file is not). It builds a scratch copy of `ui/` with `npm ci --ignore-scripts` from the lock file and `vite build` in a throwaway container of the image `ui/Dockerfile` builds with (its `builder` stage), not on the host (#826), so it needs the network unless the image and the npm cache are present, and is skipped, with a message, only when the docker CLI is missing (a docker or build failure fails it); a second class reads `ui/src/index.css`, `NavBar.tsx` and `ui/Dockerfile` directly, and checks that the builder image is an image reference with a tag or a digest (a `--platform` flag, a digest pin and a registry with a port are accepted; a token starting with `-` is refused before it reaches `docker run`); a third checks, with a stub in place of docker, that a build step that times out has its named container removed (#841). Registered by infrastructure |
| `15_transfer_paths.sh` | transfer and tuning paths with no check before (#387): import refusals, `on_conflict`, unknown job ids, `/packages`, the package file unchanged, export without the model store, `retrieve.py` (E8-E10), E11 retrieval, a re-chunk with no chunks; the package expansion caps on import (#317, `test_package_limits.py`) and `docker-compose.yml`'s values for them; run by `05_transfer.sh` |
| `transfer_packages.py` | helper for suite 15; writes one damaged copy of a package per refusal kind |
| `../tests/test_package_refusals.py` | controlled import checks 1 and 2, collection-name and `chunks.jsonl` record refusals, registered by suite 15 |
| `../tests/test_transfer_paths.py` | controlled transfer and tuning route regressions through the app, registered by suite 15 |
| `../tests/test_retrieve_script.py` | controlled `retrieve.py` defaults, flags and exit codes against a stub API, registered by suite 15 |
| `../tests/test_distribution.py` | `package.sh`, `package-offline.sh` and `install-offline.sh` with stubbed `docker`, and the image list, on the host, registered by suite 15; the offline bundle also saves the backup scripts' age image, built from the bundle's own `scripts/age` when missing, and a failed build saves nothing (#852); the Ollama image the script runs is the one in its image list, the install fails when a service is still not running after 60 polls, and `transfer_packages.py` refuses a package with an unsafe member (#490) |
| `06_ui.sh` + `browser/` | §10.4 — roles, gating, explainer, delete guard, help page, Import page file types, the Import page's corpus preparation rules download (#615), the page controls of #400 (see "UI control browser checks") and, last, the login page against nginx's real login rate limit (#577) |
| `14_reindex.sh` | exact-record reindex: a host check that the embedded sources match the real files (`../tests/test_reindex_preservation.py`), 30 record/cutover/vectorizer/concurrency cases, fourteen writer/import/recovery cases, four async lifecycle/parent-cleanup cases, two polling-deadline cases and 44 real Weaviate/handler/restart checks with a refused embedding endpoint; run by `05_transfer.sh` |
| `reindex_cases.py` / `reindex.py` | owned controlled cases / actual backend and ASGI job handlers; only scoped synthetic fixtures, canonical local session IDs and exact successful-creation ownership. Verifier collection names deliberately lie outside the parent prefix-sweep namespace. Polling is bounded to 300s, cleanup settlement to 30s; a still-active job reports its ID/status and preserves a durable exact-name fixture receipt/directory before standalone exit; inspection must confirm terminal writer state before exact-name cleanup |
| `compose_target.py` | refuses a remote or mismatched API/Compose target before the new acceptance suite runs |
| `model_integrity.py` | bundled-model byte checks with the pulled embedding model, using a temporary package/store; registered by transfer (#386) |
| `validate_package.py` | one export package against `RAG_EXPORT_SPECIFICATIONS.md` §4 |
| `09_sampling.sh` | called by suite04 (and thus all.sh), including slow-skip runs; owned synthetic UUID selection without model calls |
| `../tests/test_goldstandard_api_paths.py` | controlled empty-collection session outcome, the start response's `pairs_attempted` and `pairs_failed` (#1040), model reply parser, regenerate 409 `GENERATION_IN_PROGRESS` while generating and 502 `PAIR_GENERATION_FAILED` with the pair unchanged (#398), registered by `09_sampling.sh` |
| `chunk_sampling.py` | standalone inside disposable API: `python - < scripts/verify/chunk_sampling.py`; real SDK seeded selection on owned synthetic UUIDs with supplied vectors, no model calls |

`10_validity.sh` is called by suite05 (and thus all.sh). It runs
`session_validity.py` inside the disposable API, using an owned real collection,
synthetic retained pairs and in-process HTTP without startup sweeps or model calls.
It checks warning metadata, actual deletion marking and explicit historical export.
It then runs `../tests/test_session_validity.py` in the API container: controlled
validity, durable stale-marker and rollback regressions (#275). Last, it runs
`../tests/test_goldstandard_exports.py` in the API container and checks
through the proxy that download refuses other upload state with 400 (#370).

## Environment

| Variable | Default | Effect |
|---|---|---|
| `RAG_VERIFY_PORT` | `8081` | `stack.sh`: the verify project's host port; 8080 is refused |
| `RAG_VERIFY_REFUSE_OTHER_PROJECTS` | `0` | `stack.sh run`: `1` refuses to start while another rag-docker Compose project is running; `0` warns and runs (#608) |
| `RAG_EXPECTED_PROXY_PORT` | `8080` | expected resolved/live proxy host port; `stack.sh` sets it to the verify port |
| `RAG_API` | `http://localhost:8080/api` | where the API is; `stack.sh` sets it to the verify project. Port 8080, the default, is refused as the live stack unless `RAG_VERIFY_LIVE=1` |
| `RAG_EXPORTS_DIR` | `<checkout>/exports` | the host folder behind the API's `/app/exports`; `stack.sh` sets it to the verify project's own folder |
| `RAG_VERIFY_LIVE` | `0` | `1` lets `all.sh` and the suites run against the live `rag-docker` stack, with a warning. Never used by the documented commands or the PR review, and never enables a restart of the live stack |
| `RAG_SKIP_SLOW` | `0` | `1` skips everything that needs an LLM call, and the Weaviate upgrade-path check (suite 25, #805) |
| `RAG_WEAVIATE_FROM` | the tag in `origin/main`'s `docker-compose.yml` | suite 25: the Weaviate tag (`X.Y.Z`) it upgrades from (#805) |
| `RAG_ALLOW_RESTART` | `0` | `1` allows suites to restart the stack (persistence checks, job status across a restart in `02_ingest.sh` and `05_transfer.sh`, the query metrics reload in `03_query.sh`, the batch recovery acceptance in `05_transfer.sh`, retrieval settings and metrics across a restart and the first start from empty volumes in `16_api_paths.sh`, a session and a login lockout across a restart in `17_auth.sh`, and audit records across a restart in `19_audit.sh`); never the `rag-docker` project |
| `RAG_RESTART_LIMIT_S` | `240` | seconds `01_infrastructure.sh`'s restart check allows from `down` to a healthy `/health`: Weaviate's `start_period` plus 60. The result line reports the measured time on a pass and on a fail (#130) |
| `RAG_GS_SAMPLE` | `3` | gold-standard pairs to generate |
| `RAG_FORMAT_TRIALS` | `9` | paired trials for the answer-length comparison |
| `RAG_UI_BASE` | `http://localhost` | the address `06_ui.sh`'s browser opens. The browser runs in the proxy container's network namespace, so `localhost` is the proxy and the `Host` is one the proxy answers for (#664); `RAG_NETWORK` is no longer used |
| `RAG_AUTH_DIR` | `${TMPDIR:-/tmp}/rag-verify-auth-<uid>` | the folder of the test accounts' credentials and cookie jars (#25) |

## Writing a check

`12_persistence.sh` is called by `04_goldstandard.sh` before its slow-model skip, so `all.sh` includes durable session acceptance. It uses a unique real collection, supplied vectors, controlled model pairs, concurrent HTTP requests and a fresh API process reading the saved files. Only its owned fixtures are removed. The same registered script executes `session_persistence_cases.py` in the API image: owned filesystem/concurrency cases additionally hard-kill an owned writer at the replace boundary, pause archive inspection during a concurrent commit, retain generation failure codes and test marker-failure continuation. Native browser criteria verify pending, failed and out-of-order diagnostic refreshes using isolated HTTP responses. The in-container script rejects remote or mismatched `RAG_API` targets before health/backend execution.

The in-container retrieval check first verifies that `RAG_API` selects this Compose proxy on its published loopback port; remote or mismatched deployments are refused before execution. Its disposable collections use legacy staging markers, or persisted scratch ownership when the recovery service is present, so startup can finish cleanup after an interrupted verifier. Normal exit deletes only its own fixtures. Browser criteria cover Top-K 1/50 save payloads, metadata-read failures and out-of-order refresh completion with isolated HTTP responses.

`11_retrieval.sh` is called by 03/all.sh and runs `retrieval_controls.py` on owned real physical configurations/vector queries, controlling only model responses and avoiding startup sweeps.

`check <name> <exit-status> [detail]` — pass `$?` straight in:

```bash
[ "$status" = completed ] && [ "$chunks" -gt 0 ]
check "the job stored chunks" $? "status=$status chunks=$chunks"
```

Two rules the hard way:

- **Never pipe an API response through `echo`.** Shells interpret backslash
  escapes, and an LLM-generated answer containing `\n` becomes invalid JSON.
  Pipe `curl` straight into `python3`, or capture to a file.
- **Make a failing assertion fail loudly.** A check that compares two empty
  strings passes and proves nothing. Several early versions of these tests
  passed vacuously — asserting on a selector that matched nothing, or comparing
  a count to itself.

## Suites carried over on a re-review

When a pull request is evaluated again, a suite whose inputs haven't changed
since it last passed on that PR isn't run again: its result carries over, and
the recap names the run it came from (#1088). `suite_inputs.py` decides this.
CI, `all.sh`, `stack.sh` and the run before a release don't use it.

**The map,** `suite_inputs.json`, places every tracked file:

- `full_run`: files every suite depends on. A change to one reruns everything.
- `suites`: for each suite of `all.sh`, `files` (what it runs or reads), `also`
  (files it reads that still need a place elsewhere in the map, such as a whole
  folder it only lists) and `refs` (files it reads from another git ref).
- `no_suite`: files no suite reads.

A pattern is a path in which `*` matches within one folder, with `**/` at the
start for any folder and `/**` at the end for everything below one.

**The decision.** `plan` hashes each suite's files and compares them with the
record in the PR's latest recap. A suite runs again when its hash changed, or it
failed last time or in this evaluation's targeted stage. Every suite runs when a
`full_run` file changed, a file isn't in the map, the suites, the mode, the tool
or the map changed, git ignores a `.env*` or `docker-compose*.yml` file in the
checkout, or anything is missing, invalid or unreadable. The tool and the map come
from the main checkout. The PR's own map can add inputs to it and never remove one.

**The record.** `record` writes one only when the log shows exactly the planned
suites and the checkout is still the one planned. A full run with a failure
leaves none, and with no record the next head gets a full run.

**Adding a file or a suite.** `test_suite_inputs.py` fails until it is in the map.
Add a file to every suite that runs, reads or exercises it. Use `no_suite` only
when no suite does, and `full_run` when in doubt. A new suite gets an entry under
`suites`, in the order of `all.sh`.

**Limits:**

- An `api/` change reruns every suite.
- `IMPLEMENTATION.md` is an input of most suites, so a change that also updates
  a copy embedded there reruns those suites.
- The hashes don't cover the machine: Docker's version, the model copy or the
  host's Ollama.
- The test finds the files that a suite's scripts and tests name in their text.
  It can't find a name put together while the test runs, or a file only the
  running service reads: whoever adds such a check adds its files to the map.
- When the reviewer added a test file to the checkout, the next head gets a full
  run unless that file is in it.

## Bundled-model integrity

`05_transfer.sh` runs `model_integrity.py` in the verify project's API
container, and `test_model_bundle.py` in the API image with the repository
mounted (#386). To run them by hand, on the verify project
(`bash scripts/verify/stack.sh up`, then paste the `export` lines it prints),
whose model copy holds the embedding model, run:

```bash
docker compose exec -T api python - < scripts/verify/model_integrity.py
bash scripts/verify/stack.sh down
```

This verifies the real model's referenced bytes, copies them into a temporary
package/store, checks valid install and unchanged reuse, and refuses ordinary
mismatched bytes without changing the published manifest or healthy blobs.
The actual shared model store is only read; temporary content is removed. It
needs disk space for two copies of the embedding model and performs several
streamed hash passes. It does not invoke a model parser or claim trusted model
provenance. Controlled regression tests additionally cover digest grammar,
containment, interrupted publication and concurrent blob publication:

```bash
python -m unittest discover -s scripts/tests -p 'test_model_bundle.py'
```

`05_transfer.sh` also checks that a model installed from a bundle is reported
by Ollama's real `/api/tags` (#452): only when the api and ollama containers
both mount `rag-verify-ollama-models`, it installs the embedding model's own
files under the throwaway name `vfy-install-alias:latest`, which writes one
manifest into the verify model copy, and removes that manifest whether the
check passes or fails.

## Cleaning up

Suites create collections prefixed `Vfy` (`RAG_TEST_PREFIX`) and remove them at
the end. On the verify project nothing outlives the run: `stack.sh run` removes
the whole project, volumes included, even when interrupted. If `stack.sh` itself
was killed, remove what is left with:

```bash
bash scripts/verify/stack.sh down
```

`13_identity.sh` is registered by `05_transfer.sh`/`all.sh`. It checks the embedded identity sources on the host, then executes twenty-one owned cache/disk/collision/redirected-slot/noncanonical-ID-refusal/concurrent-insertion/forced-duplicate-race/generation-503 cases in the API image, then a real export/edit/rename-import-twice roundtrip with supplied vectors and synthetic evaluation pairs. It verifies returned lookup mappings, independent four-field RAGAS downloads, fresh-process retention, re-export filenames/provenance, original-package byte equality and the `PACKAGE_CORRUPT` refusal of a noncanonical source session ID. Two controlled cases verify job-poll and cleanup deadlines. Backend/file/archive operations are delegated to worker threads. Successful collection creation records exact cleanup names; a similarly named protected fixture must survive that cleanup. Jobs have a 300-second poll deadline and 30-second cleanup deadline. If a job remains active, the standalone verifier exits 2 without executor joining or deleting its retained fixture directory, reporting the job/status/path. Only its exact owned fixtures are removed; in-container checks reject remote/mismatched targets before health/backend execution. Native browser criteria verify the existing Transfer notes expose source/local session IDs.

The infrastructure suite requires Docker Engine 28.0.0+ and checks both resolved Compose and live Docker bindings for a single loopback proxy publication. When deploying an alternate host port for testing, set `RAG_EXPECTED_PROXY_PORT` to that port as well as `RAG_API`. Its inspection files are kept in a private temporary directory removed on exit. The local profile assumes standard bridge/NAT routing.

Run `python3 scripts/tests/test_loopback_verification.py` from the repository root for the verifier's engine-version and adverse binding regressions. These exercise the actual assertion blocks and resolved default Compose; the live infrastructure suite still requires a running stack.


`reindex_verifier_cases.py` checks actual async failure cleanup and the parent shell cleanup predicate without a backend/model call. The registered suite transports its helper, the actual `lib.sh`, and these controlled tests into an owned temporary API directory. `test_collection_writes.py` checks waiting writers, case aliases, reentrancy, failures, independent collections and actual import/backend entry points, a paused complete replace-import cutover and sidecar restoration, positive ownership before import staging, and ordinary staging failure/recovery cleanup. The live suite refuses altered property vectorization and removes exact durably owned import scratch after an independent process exits without finally.

The concurrency HTTP check uses supplied-vector ingestion fixtures while keeping the upload handler, parser, chunker, worker, source retention and actual backend writes real. Its reindex source check pauses under the writer guard; the upload remains queued until final copy verification. Recovery is separately forced to fail at final creation and verified through an independent API lifespan. These cases do not claim generative model quality.

Tuning normalizes the backend first-character alias for active jobs and ownership, while preserving the caller-spelled identity for source/config/session sidecars. All tuning operations register positive staging ownership before creation and retain recovery before cutover. Explicit deletion of an exact positively owned recovery collection retires its matching journal and metadata snapshots; unrelated or invalid journals remain. Startup alone does not discard retained snapshots merely because a backend collection is missing. Interrupted explicit cleanup remains durable and is resumed at startup.

Issue #140 deletion coverage exercises canonical and accepted lowercase-alias HTTP deletion, both source/config sidecar spellings, durable orphan flags for both session spellings, and unrelated collection preservation. Controlled writer cases also cover backend deletion failure and retained recovery behavior; the controlled verifier invokes the actual deletion handler without a live backend.

## Deferred query configuration browser checks

`browser/query_config.js` runs against the real UI with all API calls stubbed
before startup. It explicitly holds and releases responses to cover a delayed
A save arriving before/after B's load, B's failed load, an A→B→A selection,
concurrent saves in both response orders, and save failure. Every case checks
the actual next Q&A request payload. These fixtures are included in `06_ui.sh`
through `ui_criteria.js`, and can also run without a backend or model:

```bash
# Start the UI separately: cd ui && npm ci && npm run dev -- --host 127.0.0.1
# With puppeteer-core available to Node and a local Chromium installation:
RAG_UI_BASE=http://127.0.0.1:3000 \
RAG_CHROMIUM_PATH=/path/to/chromium \
node scripts/verify/browser/query_config.js
```

The standalone runner uses the existing browser verification dependency
`puppeteer-core` (also available in the verification browser image); set
`NODE_PATH` if it is installed outside normal Node module resolution. This
isolated fixture run does not replace the full verification suite (`stack.sh run`).

## Deferred Chunking configuration checks

`browser/chunking_config.js`, registered in `06_ui.sh` through `ui_criteria.js`,
uses the rendered page with deferred API responses. Ten cases cover late loads,
failed loads, A→B→A selection, stale save completions, pending saves across
selection changes, duplicate-save prevention, late responses against current
edits and errors, the saved notice on a collection change, a configuration
returned for another collection, and a failed collections list. Each affected save checks
its actual collection and chunk-size payload. These fixtures make no backend
writes and complement the live settings suite.

## Health page refresh checks

`browser/health_page.js` (#415), registered in `06_ui.sh` through `ui_criteria.js`,
stubs every API call the Health page makes and holds each health and metrics answer
until the check releases it, driving each refresh through the captured 30 s timer. Ten
cases cover a failed metrics call (an API error, and no answer) keeping the charts last
shown; a 200 without a health body (JSON of another shape, an empty body, text) and a 503
carrying the API's error envelope, each shown as "Service health could not be read:" with
no cards; and late responses from an older refresh, which never replace a newer health
result (success or failure) or newer charts, while a late metrics result after a newer
failed one is still shown. Every case also fails on a React page error. These fixtures
make no backend calls; like the other modules, the file runs standalone with
`RAG_UI_BASE` and `RAG_CHROMIUM_PATH`.

## Q&A page answer checks

`browser/qa_page.js` (#511), registered in `06_ui.sh` through `ui_criteria.js`, stubs every
API call the Q&A page makes and holds each query's answer until the check releases it. Eleven
cases for that: an answer, and a failure, for collection A released after the switch to B show nothing
under B; an answer released after A→B→A is not shown; with a query on A and a newer one on B
in flight, A's answer arriving last does not replace B's; a second Ctrl+Enter while a question
is being answered sends no query; changing the collection clears an answer (with its citations
and latency) and an error already shown; after the switch Ask is enabled at once and asks B;
an answer, and a failure, for A that arrive while B's query is in flight show nothing and leave
B awaited; and changing the collection keeps the question and the citations toggle. All but the
last fail on the code before #511.

One more checks that the exact text for references (#1107) is shown as written, with its line
breaks and without reading it as Markdown or HTML, and that a reply no model wrote shows no latency
and no sources.

Three more cases cover an account that can use no collection (#1128): an empty list shows "No
collections yet: import documents, or ask an AI Engineer for access.", not as an error; the
message is not shown while the list is loading or once it has collections; and a failed list
shows only its alert, until a **Retry** that loads an empty list shows the message instead.

One more checks that an answer loads no image (#1158): with two images at another site in the
answer, the browser sends that site no request, and the page shows the image's description and
the rest of the answer. It fails on the code before #1158.

Like the other modules, it runs on its own against a UI with no backend:

```bash
RAG_UI_BASE=http://127.0.0.1:3000 RAG_CHROMIUM_PATH=/path/to/chromium node scripts/verify/browser/qa_page.js
```

## Export encryption (#27)

`api/services/age_stream.py` writes and reads the age v1 passphrase format on the locked
`cryptography`: `Encryptor` is the writable file `packager._write_archive` streams the tar.gz
into (`tarfile` mode `w|gz`), holding back each full chunk until it knows whether it is the
last; `open_decrypt` parses the header, refuses a work factor above 20 before scrypt, unwraps
the file key under a process-wide lock, checks the header MAC and returns `Decryptor`, the
readable file `packager.open_package` unpacks in `tarfile` mode `r|gz`, checking each member
before extracting it, then drains to authenticate the rest. A `.tar.gz.age` name selects the
encrypted path everywhere: the listing (header check only), the import refusals in
`importer.start_import_job` (`PassphraseError`, mapped to 400 by the router) and check 1. The
passphrase travels as a function argument to the worker thread and is never put in a job
record; the request models hold it as `SecretStr`.

Since #676 the module also writes and reads files for a new X25519 key: `generate_identity`,
the key file in age's identity layout (`identity_file`, `parse_identity`), the `X25519` stanza
on both sides, and `header_kind`, which tells a key package from a passphrase one by its header
alone. Export encrypts to a new key by default and writes `<package>.key` (0600) beside the
package; import and the query-only loader choose the secret by the header (`KEY_FILE_REQUIRED`,
`KEY_FILE_INVALID`, `KEY_FILE_NOT_EXPECTED`). `test_export_encryption.py` runs the 68 testkit vectors that
carry an X25519 key and an independent X25519 decryption, and checks the key build, the key
file, the export choices (LAN mode's `ENCRYPTION_REQUIRED`), the import refusals and that no key
reaches a job record, log or response. Since #860 its `SameSecondNames` tests check that exports
of one collection whose names would be the same get distinct names (`-2`, `-3`) and keep every
file, that a name still taken by a key file or given earlier in the process isn't given again,
that a name taken during the build fails the export and leaves that file, the fallback where
hard links aren't supported, and that the build fails when no name is free. Since #863 its
`SortedChunkKeys` test checks that two exports of the same chunks, read with their keys and
their `properties` keys in different orders, write byte-identical `chunks.jsonl` files whose
lines have sorted keys, and get the same `<id8>`.

`scripts/tests/test_export_encryption.py`, run by `05_transfer.sh` in the API image with no
network, checks the module against the vendored C2SP CCTV vectors
(`scripts/tests/fixtures/age-testkit`, with their source in `SOURCE`) and an independent
decryption written from the specification, and the export, import, listing, refusals and
secrecy rules above. Suite 05 then exports the transfer collection encrypted, validates it
with `validate_package.py` in the API container (`RAG_PACKAGE_PASSPHRASE`), and checks a wrong
passphrase, both refusals and a round trip on the live verify stack.

## Downloading a package and expiry (#677)

`scripts/tests/test_package_download.py`, run by `05_transfer.sh` in the API image with no
network (or on the host with the API's dependencies), checks:

- `EXPORT_RETENTION_HOURS` (1-720);
- the record of exported packages (`<UPLOAD_DIR>/exported_packages.json`) and `expires_at` in
  `GET /packages` and the export job status;
- `GET /packages/{filename}`:
  - the bytes and headers;
  - the deletion of a recorded package after a complete download only;
  - HEAD;
  - bad names, folders and links answering `404 PACKAGE_NOT_FOUND`;
  - an End User refused;
  - the #606 access rule and its audit record;
  - `409 PACKAGE_BUSY` during an import or another download;
- a client that goes away keeping the package (the response driven directly);
- the sweep (expired, fresh, busy, gone, a link);
- the `package.download` and `package.delete` records.

Suite 05's live checks run through the proxy on the verify stack, with fixtures from
`package_retention_stack.py` in the API container:

- a new export's listing entry has `expires_at`;
- a full download returns every byte, removes the package from `./exports` and the listing, and
  is audited as `package.download` (`completed: true`) and `package.delete` (`downloaded`, by the user);
- a 64 MiB recorded package read at 1 MB/s for 2 seconds is kept, its record `completed: false`;
- one sweep deletes a package recorded 25 hours ago (`package.delete`, `expired`, `system`) and
  keeps an unrecorded one;
- an End User is refused `403`.

The same file covers a key export's key file (#676): its name rule, a full download of the key
deleting the key only, a package download leaving the key, expiry deleting both, an unrecorded
key file and a restricted collection's key answering `404 PACKAGE_NOT_FOUND`. Suite 05's block
"a key export (#676)" then checks on the verify stack that a default export is a key export with
`<package>.key` at mode 600 and no plain archive in `./exports` while it runs, that two exports
have different keys, that import without the key is refused `400 KEY_FILE_REQUIRED`, that the key's
full download deletes the key and keeps the package, and that import with the key file's text
completes.

## Transfer page polling and failure checks

`browser/transfer_page.js`, registered in `06_ui.sh` through `ui_criteria.js`, renders the
Transfer page with every API call stubbed in the browser and the page's 2 s poll delay cut to
20 ms (#382). Twenty-nine cases: for each half, a failed poll (a proxy 502) is shown and retried
with the button still busy and cleared by the next good poll; 30 failures in a row stop polling,
show the last error and enable the button again, and a new start clears the message; a poll in
flight when the page is left schedules no further poll. An export start answered after the page
is left starts no polling. An export polled `queued` says it is waiting for another job on the
collection, not "Writing…", until a poll reads `running` (#520). A 409 `SOURCE_INDEX_INVALID`, 503 or 404 from `/tune` is labelled
"Fidelity: unknown", a good lookup shows the fidelity, and a late answer for a collection no
longer selected is ignored. A failed export shows its `error_code`, and a failed package list
is shown without the empty-folder hint until a good Refresh. Three cases cover encryption (#27):
an export passphrase holds Export until it has 12 characters and matches its confirmation, is
sent only when "Passphrase" is chosen, and both fields clear once the export starts; an encrypted
package is labelled, asks for its passphrase, sends it and clears it, and a plain package sends
none. Five cases cover the key export (#676): the three choices with a new key first and chosen,
"Not encrypted" sending `encryption: "none"`, no "Not encrypted" in LAN mode, Download key
offered before the package's Download with the store-apart warning and gone once the key is
downloaded, and a key package asking for its key file, read in the browser and sent as `key`;
the key is never shown as text. One case holds the page's key file read (#860): a read that ends after
another key package was chosen sets nothing, and Import stays disabled; the #860 fix came first, so the
case passes without new code and guards that fix through the held-read harness (#864), not a new one.
Four cases cover downloading a package (#677):
- a finished export offers a Download link to its package with "Expires" in local time, and none
  when it has no expiry;
- the package list says when a package exported here expires, and its Download link follows the
  selected package;
- after a Download click the page re-reads the list, and once the package is gone it shows
  "Downloaded and deleted from ./exports." instead of the link.

Like `query_config.js`, it can run
on its own against a UI with no backend (`RAG_UI_BASE`, `RAG_CHROMIUM_PATH`):

```bash
node scripts/verify/browser/transfer_page.js
```

## Gold Standard page details

`browser/goldstandard_page.js`, registered in `06_ui.sh` through `ui_criteria.js`,
answers every `/api/` call from the Gold Standard page by request interception
(#393). It checks that the export filename is pre-filled as
`{collection}_{YYYYMMDD_HHMMSS}.json` after a generation and after a lookup, made
safe and shortened to 128 characters as the API's default is; that Export opens the
download URL with the filename encoded; that a review row expands to the first 300
characters of the context followed by `…`, then its answer and its ground truth (a
fixture pair whose two differ, so one cannot stand in for the other); that a session with
no collection pre-fills `export_{YYYYMMDD_HHMMSS}.json` and a collection with no safe
characters pre-fills `_{YYYYMMDD_HHMMSS}.json`, as the API names them; and that a sample
size of 0, 101, 2.5 or an empty field disables Generate with a message and sends no
request, while 1 and 100 enable it. Its #380 half
checks how a generation ends and the guards on actions in flight: the outcome shown for a
completed, partially failed, failed, cancelled and empty-collection session (headline, failed
pairs, distinct reasons with counts, at most five); a poll answered 503 or 404 stops, shows
the message, enables Generate and is cleared by Load / refresh; a second Generate click in the
window before the first poll sends no request and asks no confirm; Regenerate is disabled for
the running pair only and repeated clicks send one request; and a refused edit (422) keeps the
modal open with the typed values and the message, and each edit sends only the changed fields.
A second
Chromium, launched without Puppeteer's `--disable-popup-blocking`, clicks Export for
real: a save answered in 1 s opens the download tab, and a control opens none. The
control holds its save answer until the page reports
`navigator.userActivation.isActive` is false (polled every 100 ms, at most 15 s), so it
follows Chromium's user-activation window, not a fixed delay, and it fails unless the
activation was still active when the save request arrived. That tab sends one
read-only download request for the fixture name to the stack under test, which
refuses it as an invalid export name. It runs on its own too, like
`query_config.js`:

```bash
RAG_UI_BASE=http://127.0.0.1:3000 RAG_CHROMIUM_PATH=/path/to/chromium \
node scripts/verify/browser/goldstandard_page.js
```

## UI control browser checks

`browser/ui_controls.js` and `browser/ui_pages.js`, registered in `06_ui.sh` through
`ui_criteria.js` (#400), check the page controls that had no browser check. They share
`browser/stub.js`, which opens the built UI in a fresh browser context and answers every
`/api/` request itself; a request a case did not stub is answered 599 and fails the case, so
nothing reaches the backend or a model. 67 cases:

- `ui_controls.js`: the Collections table (columns, a dash for a null created date) and create
  modal (HNSW slider defaults, bounds and labels, Flat hiding them, the create payload); the Import
  queue, slider visibility per strategy and role, Chunk Size pulling Overlap down, the upload
  form fields and the "+ New" modal; the nav's menus per role, their keyboard and screen-reader
  behaviour and the current-page highlight (#616), and the redirects of a Developer and an End
  User; the login page, logout, the setup-required page, the forced and voluntary password change
  and the return to login on a 401 (#25), with `GET /api/auth/me` answered from the case's role; the Q&A box
  (Ctrl+Enter, plain Enter, Ask disabled while empty or loading), the citations toggle, markdown,
  the latency and error lines and the End User view with `response_format`; the Retrieval page's
  saved and default texts, alpha slider and Save while loading; and the client's handling of
  nginx's HTML 413, 502, 504 and 500 pages, a non-JSON 200 and a JSON message; and query-only
  mode (#670): the "Query-only" tag, the nav and router without the pages that change data, the
  Collections page without create and Delete, and the Transfer page without its import controls.
- `ui_pages.js`: Gold Standard generate (selector, sample size, progress, confirm) and review
  (summary bar, approve, reject, regenerate, edit, failed action, export enabled); the Transfer
  export controls (collection selector, fidelity line, include-models payload, progress and
  result), the package list, the empty hint, Refresh, conflict choice and import failure display;
  the Help page error state and its links to and from Transfer; and the Health latency stat row,
  chart and empty state.

The Transfer polling and `/tune` failure labels stay with `transfer_page.js` (#382). Like
`query_config.js`, each module can run on its own against a UI with no backend:

```bash
RAG_UI_BASE=http://127.0.0.1:3000 RAG_CHROMIUM_PATH=/path/to/chromium node scripts/verify/browser/ui_controls.js
RAG_UI_BASE=http://127.0.0.1:3000 RAG_CHROMIUM_PATH=/path/to/chromium node scripts/verify/browser/ui_pages.js
```

Suite 05 also runs `scripts/tests/test_batch_recovery_fixture.py` in a network-isolated container from the built API image, with the repository mounted read-only so its sibling fixture is available.

Suite 01 also runs `scripts/tests/test_error_envelope.py` in the built API image with
`--network none` and the repository mounted read-only (#373). It sends each request through
the app with Weaviate and Ollama mocked, and checks that an unknown route answers 404
`NOT_FOUND`, a wrong method 405 `METHOD_NOT_ALLOWED` with its `Allow` header and an unhandled
error 500 `INTERNAL_ERROR`, all in the JSON envelope; that `GET /collections` answers 503
`SERVICE_UNAVAILABLE` when Weaviate fails, and `POST /query` when an Ollama call (connect
error, timeout or error status) or a Weaviate query fails after the existence check, with no
metrics record; that a missing help template answers 500 `HELP_RENDER_FAILED`; and that
`CREATE_FAILED` and `DELETE_FAILED` send a fixed message. Each cause is logged, not sent.
It also checks (#411) that other HTTP errors keep FastAPI's own answer (a malformed
multipart upload is FastAPI's 400 with `detail`, not the envelope), that the engineer-format
synthesis failing is the Ollama 503 (and that it used the engineer system prompt), that an
Ollama failure in the reformulation or the synthesis in `hybrid` and `semantic` modes still
names Ollama only (#456), that a Weaviate failure in `hybrid` and `semantic`
modes names Ollama too (Weaviate embeds the question through it there), and that a help
template `RuntimeError` answers `HELP_RENDER_FAILED` with a fixed message, the cause logged (#657). Suite 01 then
checks the envelope through the proxy on the running stack: an unknown route answers 404
`NOT_FOUND`, and `PUT /query` answers 405 with `Allow: POST` and the code
`METHOD_NOT_ALLOWED` (#456), the request going through the lock-checked `api_request` helper.

Suite 02 runs `scripts/tests/test_collection_spelling.py` the same way (#372). With Weaviate
and the job workers mocked, it sends each route that takes a collection name a lowercase-first
spelling (`myDocs`) and checks that the registry, the 201 and 202 answers, the ingest and
retrieval settings files, the query metric and the metrics filter, retained originals found by
`GET /tune`, and the export, tune, ingest and generation workers all get the stored name
(`MyDocs`). It fails on the code before #372. Suite 05 then, on the verify stack, creates and
ingests under a lowercase-first name, reads the tuning options and exports under the stored
name, re-chunks under the lowercase name and, unless `RAG_SKIP_SLOW=1`, checks a query's
metrics under both spellings, and generates a gold-standard session under the lowercase name and checks that the
export of the stored name carries it, as `goldstandard/<session id>.json` with the stored name (#472).

Suite 01 also runs `scripts/tests/test_health.py` the same way (#375). It sends `GET /health/details`
through the app with Ollama's `/api/tags` answered by an httpx mock transport and the Weaviate
client check mocked, and checks the 503 `degraded` body: the LLM or embedding model missing
from Ollama's list (that service `error`, the rest `ok`), Ollama unreachable (both models
`error`), Weaviate not ready or unreachable (Weaviate `error`), Weaviate and Ollama down
together (all three `error`), each with its latency, model names and `resources`; and 200
`ok` when everything is up, also with memory below the recommendation or unreadable
(`resources.memory.status` `below_recommended` or `unknown`; memory is advisory, #415). Without a
session, `GET /health` answers only `{"status"}` by the same rule, and `/health/details` is 401;
an End User gets 403 and a Developer the full body (#750). `browser/ui_criteria.js` (suite 06)
stubs `/api/health/details` and checks that the Health page shows a degraded 503 body with the failing
service red and the others green, that a proxy 502, a refused connection and a 503 without a
health body each show "Service health could not be read:" with the reason and remove the
earlier cards, that the next good load clears it, and that the latency metrics load on every
refresh whatever health answers.

Suite 01 also runs `scripts/tests/test_collection_registry.py` the same way (#388). It points
`UPLOAD_DIR` at a temporary folder and checks that a save replaces
`collection_registry.json` through a uniquely named, fsynced temporary file instead of
rewriting it in place (a hard link to the old file keeps its bytes), leaving no temporary file;
that a failed fsync (a full volume), a failed replace or a registry that can't be serialized
leaves the old file whole and no temporary file; and that a registry that can't be read (not
JSON, a JSON array, not UTF-8, a folder at its path) is kept unchanged and logged while
`POST /collections` still answers 201, `DELETE /collections/{name}` 200 and `GET /collections`
200 with `created_at` `null`, with updates resuming once the file is readable again. It also
checks creates, deletes of both spellings and 20 concurrent creates on a readable registry, and
the `IMPLEMENTATION.md` copy of `api/routers/collections.py`. It also checks (#445) that a save
fsyncs the registry's folder after the replace and closes it, that a failed folder fsync fails
the save with the new file in place and no temporary file, and that API startup (the lifespan,
in a child process with the backend sweeps mocked) removes `.collection_registry.json.*.tmp`
leftovers while keeping the registry, other files, files in subfolders and what a link points
to, logging a leftover it can't remove. A second lifespan run, whose registry sweep raises,
logs the failure and still starts, with the later sweeps run and the registry unchanged
(#488).

Suite 01 ends by running `16_api_paths.sh` (#399), for API paths no other check covered. It
runs `scripts/tests/test_api_paths.py` the same way as `test_health.py`, with `UPLOAD_DIR` a
temporary folder: an upload with no supported file answers 400 `NO_SUPPORTED_FILES` with the
exact message listing a direct file and a ZIP member it skipped, and leaves no job, staging
folder or registration; an unknown ingest job answers 404 `JOB_NOT_FOUND`; a `/query` body
with only `question` and `collection` reaches the pipeline with the defaults (`hnsw`, `top_k`
5, `alpha` 0.75, no citations, `end_user`), and through the real pipeline runs a top-5 vector
search with the end-user prompt; the reformulation, end-user and engineer prompts and their
`[i] ...` contexts equal the SPECIFICATIONS.md §6.1-§6.3 blocks, read from the file; a
successful query records one metric; a saved retrieval config missing newer keys is filled
from the defaults, and one that isn't JSON, can't be read, holds JSON that isn't an object
(an array, a number, a string, a boolean) or has a field of the wrong type (also a fractional
or nested `top_k`) gives the defaults with `is_default: true` and a warning, while coercible
and out-of-range values are still served as saved (#439); so do a `NaN` or infinite `alpha`
and a saved `is_default` key, which answered `"alpha": null` and 500 before #477, while a
finite `alpha` of 1.5 is served as saved. The saved ingest config falls back the same way
(#515): JSON that isn't an object, a field of the wrong type, a `NaN` or infinite
`similarity_threshold` or a saved `is_default` key gives the defaults with `is_default: true`
and a warning, coercible, out-of-range and pre-#53 values are served as saved, and a valid
save replaces the file. `GET /metrics/latency` is
checked for its statistics against hand-worked percentiles, its exact-match `collection` and
`retrieval_mode` filters, and `history_limit` (default 100, 0, 500, 501 refused with 422). A
Weaviate client check that hangs makes `/health` give up on it after 4 s, and an unreadable
`/proc/meminfo` reports memory `unknown` with a note while `/health` stays 200. On the host,
`scripts/tests/test_ollama_entrypoint.py` runs `ollama/entrypoint.sh` with stub `ollama`,
`timeout` and `sleep` commands: models already listed are not pulled, a missing one is pulled
as `timeout 7200 ollama pull`, a failed or timed-out pull is retried after 15 s, and the fifth
failure exits 1 with its error. Then, on the verify stack: the upload and job errors through
the proxy; a new collection's schema has BM25 off for `source_file`, `source_type` and
`chunk_strategy` and refuses an insert with an undeclared property; the running proxy's
loaded configuration (`nginx -T`) reads `/api/` for 300 s and connects for 10 s; the metrics
route's shape, `history_limit=0` and the 422. Unless `RAG_SKIP_SLOW=1`, a query with the
defaults on a text of more than five chunks retrieves 5 chunks without citations and records
one `hnsw` metric with its latencies. With `RAG_ALLOW_RESTART=1`, a saved retrieval config
and that metric read back unchanged after the API restarts, and then a first start: `down -v`
(the model copy is external and kept) and `up -d --wait` must bring every service healthy
within 300 s, reporting the time, and start with no collections. That is SPECIFICATIONS.md's
criterion, a first start from empty data volumes with the models already present; the model
pull from an empty volume is a recorded manual measurement, not timed here (#465). The first
start runs only on `rag-verify` with the overlay in `COMPOSE_FILE` (see "The live stack is
refused"); host tests in `test_verify_stack.py` run this suite with Docker stubbed and check
that it removes no volumes otherwise. It removes the verify project's data, so it runs last in
suite 01.

Suite 03 also runs `scripts/tests/test_metrics.py` in the built API image with
`--network none` and the repository mounted read-only (#374), also in a `RAG_SKIP_SLOW=1` run.
It points `UPLOAD_DIR` at a temporary folder and checks that `POST /query`, sent through the
app with Weaviate and the pipeline mocked, still answers 200 with its answer when the metrics
record can't be written (an unusable file, a full volume, an `UPLOAD_DIR` that can't be
created), with the failure logged naming the metrics file and the record still counted by
`GET /metrics/latency`; that a line left unfinished by a failed write doesn't cost the next
record; that an append bringing `metrics.jsonl` to 1,000 lines compacts it and the newest
records are kept; that a compaction whose temporary write or replace fails leaves the old file
whole and no temporary file, and is tried again; that 1,100 concurrent records all land; and
that a restart restores the last 500 records, loads a file within the bound without rewriting
it, reads a 40 MB legacy file with a peak under 8 MiB and compacts it, loads nothing from a
last 1 MiB with no line break, removes temporary files a crash left, and starts when the file
can't be read or compacted or `UPLOAD_DIR` can't be created. It also checks the
`IMPLEMENTATION.md` copy of `api/services/metrics.py`. With `RAG_ALLOW_RESTART=1`, suite 03
also restarts the API after its LLM queries and checks that `GET /metrics/latency` reports
the same records afterwards (#374); a `RAG_SKIP_SLOW=1` run has no queries to reload and
doesn't reach it.

Suite 03 also checks citation scores (#376), also in a `RAG_SKIP_SLOW=1` run.
`scripts/tests/test_citation_score.py` runs in the built API image with `--network none`, with
the Weaviate client and Ollama mocked: for `hnsw`/`flat` and `semantic` queries the score is
`1 - distance` for cosine, `-distance` for dot and `1 / (1 + distance)` for l2-squared, highest
first; a missing distance, a missing hybrid score and a config with no metric or an unknown
one give `null` (a distance of 0 is a real value); the metric is read again on every query; a
failed metric read answers 503 `SERVICE_UNAVAILABLE` in each distance mode; the pipeline
rounds numbers and passes `null` through, and `/query` returns it. It also checks the
`IMPLEMENTATION.md` copies of the changed files. `citation_score.py` then runs in the verify
project's API container: it creates owned cosine, dot and l2-squared collections, inserts known
vectors, asks `/query` in the `hnsw` and `flat` modes with the models controlled, and checks the
scores against the expected similarities; then it deletes the cosine collection, recreates it
with l2-squared, and checks the next query uses the new metric. With models, the suite checks
that in each of the four modes the citation scores are numbers, highest first.

Suite 03 also checks that `hnsw` and `flat` query vectors are the ones Weaviate makes (#936,
SPECIFICATIONS.md §2.7), in every run. `query_embedding.py` runs in the verify project's API
container with the embedding model real and the reformulation and answer controlled. It reports,
for one text, the norms of Ollama's `/api/embeddings` and `/api/embed` vectors and their cosine
(in external-Ollama mode the relay refuses `/api/embeddings`, #972, and only `/api/embed`'s norm
is shown), and fails only if `/api/embed`'s isn't unit length. It creates an owned `dot` collection (flat
index) and an owned `l2-squared` collection (hnsw index), each with its own three fixtures
embedded by Weaviate; checks that the API's vector for a text is the one Weaviate stored for a
probe object holding only that text (deleted before the questions); and, for a known question in
each collection, that the `hnsw` and `flat` modes cite its own fixture first, with the `semantic`
mode's scores for the same chunks (within 1e-3). Its collections are deleted at the end.
`browser/query_config.js` (suite 06) checks that the Q&A page shows a score with 3 decimals and
`n/a` for a `null` score.

Retrieval deferred cases also cover superseded success/error notices, notice timer
ownership, both orders of an acknowledged success and newer failure, a
three-save race that must not republish the same result over new edits, and a
failure after a published save, which keeps the failed draft while queries use
the saved settings.

### Optional telemetry foundation (#282)

Suite 01 runs `scripts/tests/test_telemetry.py` in the built API image with
`--network none`; its real OTLP/protobuf receiver uses container loopback only.
Checks cover SDK traces/logs/metrics, sentinel privacy across schema surfaces,
configuration/no-op behavior, overload and bounded lifecycle failure. It also
checks embedded copies with `scripts/tests/test_telemetry_implementation.py`.
Suite 01 also runs `scripts/tests/test_tracing.py` for #283 in the same isolated
API image. Synthetic real ASGI and service launchers exercise all five background
job families, raw executor/task/thread propagation, correlation after 202,
concurrent isolation, partial/handled errors, generation failure reporting,
regeneration timeout, async cancellation and a surviving thread waiter. Tests
cover actual Ollama client errors, iterator/batch boundaries, finite routes,
untrusted headers, disabled/failing telemetry and sanitized OTLP links. Backend
operations are faked; no collector setup or full deployed end-to-end claim is
made by these offline tests.


### Operational telemetry (#284)

Suite 01 also runs `scripts/tests/test_telemetry_operations.py` in the built API
image with `--network none`. Real SDK aggregation and a container-local OTLP
receiver check exact counts/durations/active values, repeated IDs without new
series, preserved multiple points, fixed correlated logs, cancellation and
sampled-out/disabled tracing. Actual ingest/export/import/tuning/evaluation
launchers use synthetic dependencies to prove handled outcomes preserve durable
status. No live application content, external model or hosted collector is used.
Exporter error and malformed-wire cases check bounded failure isolation;
collector deployment acceptance remains #285.

## Optional Collector acceptance (#285)

```sh
bash scripts/verify/stack.sh run
bash scripts/verify/stack.sh run --telemetry
# Targeted enabled acceptance, after the same guarded disposable startup:
bash scripts/verify/stack.sh run --telemetry 27
```

Run these serially. The default run's registered `27_telemetry` suite verifies
the API is disabled and explicitly reports enabled capture as unexercised.
The enabled full run uses trusted overlays, the pinned private Collector and a
bounded private protobuf receiver using the API image. Only the proxy publishes
a host port. Narrow guard additions allow resource/log bounds only on these two
services; live image, network, mount and port restrictions remain enforced.

The suite recreates the disposable API through a guarded `telemetry-mode`
command under the inherited lock to compare enabled/disabled settings. It submits
real synthetic uploads, queries and concurrent export jobs; inspects actual
received traces/metrics/logs, parent relationships, correlation and planted
sentinels; stops/restarts only disposable services; and tests a slow receiver.
Capture is memory-bounded (16 MiB, 1000 batches, 1 MiB/request, 16 handlers); overflow
fails inspection. Raw payloads are synthetic and temporary. Summary output records
five warm-ups and 20 timed health requests plus one query/two jobs per mode,
latency distributions, sampled container stats and shutdown timing. Health timings
include host guard overhead; samples are observations, not performance SLOs.
`RAG_SKIP_SLOW=1` explicitly skips model-dependent enabled acceptance and cannot
satisfy full telemetry acceptance. No real backend account or external egress is
needed once dependencies/images/models are available.

Suite 01 always runs capture/evidence regressions and offline/installer/package
regressions in the built API image with network disabled, in both default and
telemetry-enabled runs. Compose-only collector checks run on the host without
starting services. Exact inventory and embedded-source checks also remain
mandatory in suite 01.

Standalone focused checks: `python3 scripts/tests/test_collector.py` (host stdlib and Compose
configuration only), `python scripts/tests/test_telemetry_capture.py` (locked API
dependencies), and the existing verify-stack tests. These complement, not replace,
both full runs.

Verification telemetry assets are absolute harness-owned paths, including when
`--checkout` selects another source tree. Their exact read-only bind identities
are checked; this preserves harness provenance, not a hostile-code sandbox.
Protocol, version and export budgets are fixed in the verification overlay,
independent of ambient operator telemetry variables. Before disabled-mode counting,
the old API, Collector queues and capture handlers terminate; a fresh Collector
and capture process isolate the zero-traffic observation from earlier exports.
Malformed capture shapes fail as incomplete evidence, never partial success.

### Evaluating a collector pin change (#532)

The guard checks the `otel-collector` image against the harness's own
`telemetry/image.json`, so a checkout that changes the collector pin (in
`telemetry/image.json` or `docker-compose.telemetry.yml`) is refused by default,
and no file in the checkout is ever read as a pin. To evaluate such a change,
the evaluator supplies a reviewed pin with `--telemetry-pin FILE`, together with
`--telemetry`, on `run` or `up`:

```sh
bash scripts/verify/stack.sh run --telemetry --telemetry-pin <bundle>/telemetry-pin.json --checkout <bundle>/merged 27
```

- The harness makes no registry lookup. Before the run, the evaluator checks the
  PR's pin against the registry from the host (the tag resolves to the pinned
  digest, and each architecture's config ID matches `image.json`), then copies
  the PR's `telemetry/image.json` outside the checkout. If that check fails or
  can't be done, there is no telemetry run.
- `FILE` must be an existing file outside the checkout under test (after
  resolving symlinks); otherwise `stack.sh` exits 2 before any Docker command.
  The check compares by device and inode, so letter case on a case-insensitive
  volume doesn't matter, and it refuses a file with a second hard link, since
  that link could be a file in the checkout.
- Its `image` must be `<repository>:<tag>@sha256:<digest>` with the harness
  pin's repository, so only the tag and digest can change. Anything else (an
  unreadable file, another form, another repository) is refused by the guard,
  and nothing is built.
- The same pin applies to suite 27's `telemetry-mode` calls, which inherit it
  as `RAG_VERIFY_TELEMETRY_PIN`. `up` and `run` set that variable only from
  the option; an ambient value is ignored. `telemetry-mode` checks the inherited
  pin the same way as `--telemetry-pin`, before any Docker command.

Without the option, the harness's own pin applies, as before.
