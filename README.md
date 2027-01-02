# RAG Platform

[![Verify](https://github.com/mikesilvers/rag-docker/actions/workflows/verify.yml/badge.svg?branch=develop)](https://github.com/mikesilvers/rag-docker/actions/workflows/verify.yml)

A self-contained, Dockerized Retrieval-Augmented Generation (RAG) platform. Upload documents, ask questions, and generate evaluation datasets — all running locally with no external API keys required. (One option, off by default, [answers questions with a hosted Claude model](#hosted-claude-anthropic-api); it needs a key and sends data out.)

For a technical list of the release's features and limitations, checked against the code, see [FEATURES.md](FEATURES.md).

For a plain-language overview for business readers, see [OVERVIEW.md](OVERVIEW.md). For what is planned next, see [ROADMAP.md](ROADMAP.md).

## What's included

| Component | Technology | Purpose |
|---|---|---|
| Vector store | Weaviate 1.40.2 | Stores and retrieves document chunks |
| LLM + embeddings | Ollama 0.3.14 | Runs llama3.1:8b (by default both the build LLM, which prepares documents and writes gold standard pairs, and the answer LLM, which answers questions) and nomic-embed-text (embeddings) locally |
| API | FastAPI + Python 3.11 | RAG pipeline, ingest, gold standard generation |
| UI | React 18 + Vite + Tailwind | Web interface with login and three roles |
| Proxy | nginx 1.29 | Routes traffic; listens on port 80 in-container, published on host port 8080 |

## Prerequisites

- **An Apple Silicon Mac.** Windows, Intel Macs and x86 Linux aren't supported yet. Docker on a Mac has no GPU, so an answer takes about 50 s (less with short sources); [External Ollama](#external-ollama-native) uses the Mac's GPU and is faster
- **Docker Desktop with Engine 28.0.0 or newer** (or Docker Engine 28.0.0+ with Compose v2) — [install](https://docs.docker.com/get-docker/)
- **12 GB RAM and 2 GB swap allocated to Docker** (Docker Desktop → Settings → Resources → Memory and Swap). llama3.1:8b alone is ~6 GB resident; at 10 GB, full verification runs still hit Ollama timeouts under memory pressure, and below that the model is repeatedly evicted and reloaded and queries time out. Swap turns a short spike into a slowdown instead of a failure. Leave macOS at least 4 GB: on a 16 GB Mac, 12 GB is the practical ceiling. `/health/details` reports what Docker actually has against this recommendation
- **20 GB disk minimum allocated to Docker, 32 GB recommended** — see [Storage requirements](#storage-requirements) below. The preparation area can take up to 20 GiB more by default. Check your current limit before building — a small virtual disk (8 GB or so) cannot hold this stack, and the build fails partway through with a confusing error.
- Port **8080** free on the host — `docker-compose.yml` publishes the proxy as `127.0.0.1:8080:80`, bound to host loopback on supported engines

Check the daemon version with `docker version --format '{{.Server.Version}}'`. Docker documents that engines older than 28.0.0 allow same-network hosts to reach localhost-published ports; upgrade the engine before using this local workbench. Nothing in the stack or in `install-offline.sh` checks the version for you (only the verify suite, `scripts/verify/01_infrastructure.sh`, does), so check it yourself. See [Docker port publishing](https://docs.docker.com/engine/network/port-publishing/#publishing-ports). This default assumes Docker's standard bridge/NAT configuration; custom direct-routing settings are outside this local profile.

No API keys, no cloud accounts, no Python or Node installs required on your machine. (Only the optional [Hosted Claude](#hosted-claude-anthropic-api) needs an Anthropic account and key.)

### Storage requirements

All of this lives inside Docker's virtual disk, not your host filesystem. Image sizes are what `docker images` shows on Docker Engine 29.8.2 (Apple Silicon, linux/arm64). That counts a compressed copy of each image too, so the downloads are smaller:

| What | Size | When |
|---|---|---|
| `ollama/ollama` image | 4.8 GB | first pull |
| `rag-docker-api` image | 4.0 GB | build |
| `rag-docker-ui` image | 286 MB | build |
| `weaviate` image | 294 MB | first pull |
| `nginx` image | 93 MB | first pull |
| **Images after a full build** | **~9.5 GB** | |
| Model weights (llama3.1:8b 4.9 GB, nomic-embed-text 274 MB) | ~5.2 GB | first run, into the `ollama_models` volume |
| **Total steady state** | **~14.7 GB** | |

Build cache adds several GB on top, though much of it shares layers with the images rather than duplicating them. A rebuild also holds the old and new image layers at once until you prune.

**Allocate 20 GB minimum.** That covers the steady-state ~14.7 GB plus one rebuild of the api image (about 4 GB). The preparation area (**Data → Prepare**) can take up to 20 GiB more by default, so allow for it if you use it. **32 GB is recommended** if you plan to ingest a meaningful document corpus, since the Weaviate index, the uploaded files and the retained originals all grow on top of everything above.

Four things scale with your corpus rather than with the stack:

- the **Weaviate index** and its vectors,
- **retained source documents** (`rag_sources`), which hold one copy of every ingested file so a collection can be exported at `with-sources` fidelity and re-chunked later,
- the **preparation area** (`rag_preparation`, at most `MAX_PREPARATION_BYTES`, 20 GiB by default), which keeps raw documents and their prepared parts until you delete them,
- **export packages** in `./exports`, which live on the *host* filesystem rather than Docker's virtual disk. A package is roughly the size of the corpus it came from, and about 5.2 GB larger if exported with `include_models: true` (the embedding model and the answer LLM).

So budget the figures above **plus the size of your document corpus** — counted twice if you keep exports of it alongside the live collections.

> The api image would be several GB larger with the default PyPI torch wheel, so `api/Dockerfile` installs CPU-only torch from the PyTorch CPU index before resolving `requirements.txt`. The default wheel drags in ~4.1 GB of NVIDIA CUDA and Triton packages that cannot execute without an NVIDIA GPU. See the comment in `api/Dockerfile` before changing those pins.

To change the disk allocation: **Docker Desktop → Settings → Resources → Virtual disk limit**, then apply and restart. On Docker Engine (Linux) there is no virtual disk — the limit is simply free space on `/var/lib/docker`.

To free the space a rebuild leaves behind, see [Freeing space after an update](#freeing-space-after-an-update).

## Quick start

```bash
# 1. Clone the latest release and enter the project
git clone --branch main https://github.com/mikesilvers/rag-docker.git
cd rag-docker
# Print the release you have, for example v1.5.2
git describe --tags

# 2. Start the stack. The first time takes about 15-25 minutes, and the command
#    returns only when the models are downloaded
docker compose up -d
```

To watch the model download while step 2 runs, open a second Terminal window, go to the `rag-docker` folder and run step 3. It prints nothing until the ollama container exists; if it ends right away, run it again a few minutes later. Ctrl-C stops only the watching, not the download.

```bash
# 3. Watch Ollama download the models (first run only)
docker compose logs -f ollama
```

When step 2 has returned, go on in the first window:

```bash
# 4. Create the first AI Engineer (first start only); it prints a one-time password
docker compose exec api python -m auth bootstrap <username>

# 5. Open the UI once all services are healthy, log in and choose a new password
open http://localhost:8080       # macOS
# or visit http://localhost:8080 in your browser
```

**Without git:** the zip on the [latest release's page](https://github.com/mikesilvers/rag-docker/releases/latest) works too. Unpack it, rename its folder to `rag-docker`, and start at step 2 in that folder. Updating it later takes [one extra step](#updating-to-a-newer-version).

The stack is ready when `docker compose ps` shows **weaviate**, **ollama**, and **api** as healthy. The ui and proxy services have no healthcheck and show as running — wait an additional 10–15 seconds after api becomes healthy before opening the browser.

## First run timeline

Build times below are measured on Apple Silicon; download times are estimated
from transfer size at roughly 90 Mbps. Both downloads and pulls are
bandwidth-bound, so a slower link stretches them proportionally.

| Time | What happens |
|---|---|
| 0s | Docker starts pulling base images (about 5.7 GB on disk: ollama 4.8 GB, weaviate 294 MB, node 258 MB, python 215 MB, nginx 93 MB) and building api and ui in parallel |
| ~1min | Weaviate starts — its image is under 300 MB, so it is ready well before the others |
| ~4min | api image finishes building. That build measures **~3 min from scratch**: apt 32s, pip install 97s, sentence-transformers pre-cache 19s. The ui image finishes sooner |
| ~5min | The ollama image (4.8 GB on disk) finishes pulling; the container starts and immediately begins downloading models |
| ~13min | llama3.1:8b (4.9 GB) and nomic-embed-text (274 MB) finish; ollama passes its healthcheck and api, ui and nginx start |

**Total first run: roughly 15–25 minutes**, dominated by downloads rather than CPU. The ollama health check waits up to 30 minutes for the first download (enough down to about 23 Mbps), so api, ui and nginx simply start later on a slow link. Only a slower download makes `docker compose up` stop with ollama unhealthy; the download carries on, so wait for it in `docker compose logs -f ollama`, then run `docker compose up -d` again.
Note that nothing can pull models until the ollama image itself has downloaded,
so the model wait begins several minutes in — the stack is not stuck.

On subsequent starts everything is immediate: the images are built and the model weights are cached in the `ollama_models` Docker volume.

## Accounts and roles

Everyone logs in with their own account, and each account has one role (#25).
The API enforces the role on every request; the UI only hides what the role
can't use.

| Role | Access |
|---|---|
| **End User** | Q&A only |
| **Developer** | Q&A, Import, Prepare, Chunking, Retrieval, Gold Standard, Transfer |
| **AI Engineer** | All of the above + Collections management (deleting collections, and who may use each one) + Health dashboard + tuning + Users (account management) + Service keys (API keys for programs) + Audit (the audit log) + Groups (groups of people and service principals, for collection access) |

Endpoint by endpoint (paths under `/api`):

| Needs | Endpoints |
|---|---|
| nothing | `GET /health`, `GET /auth/status`, `POST /auth/login`, `POST /auth/login/mfa` |
| any logged-in user | `GET /auth/me`, `POST /auth/logout`, `POST /auth/password`; their own two-step verification (`GET /auth/mfa`, `POST /auth/mfa/enroll`, `/enroll/confirm`, `/recovery-codes`, `/disable`) |
| End User | `GET /collections`, `POST /query`, `GET /retrieval/config/{collection}` |
| Developer | creating a collection; ingest (upload, job status, settings); document preparation (`POST /prepare/upload`; `GET /prepare/documents`; `GET` and `DELETE /prepare/documents/{document_id}`; `GET /prepare/documents/{document_id}/raw`; `GET` and `DELETE /prepare/documents/{document_id}/prepared`; `POST` and `GET /prepare/jobs`; `GET /prepare/job/{job_id}`; `POST /prepare/job/{job_id}/cancel`; `POST /prepare/import`); saving retrieval settings; a collection's answer settings (`GET /answer/config/{collection}`, `POST /answer/config`); gold standard (generate, sessions, pairs, regenerate, save, download); export, import, their job status, `GET /packages`, downloading a package (`GET /packages/{filename}`), `GET /help/transfer`; `GET /tune/{collection}`; the full health report, `GET /health/details` |
| AI Engineer | `DELETE /collections/{name}`; `POST /tune/rechunk`, `/tune/reembed`, `/tune/reindex` and `GET /tune/job/{id}`; `GET /metrics/latency`; `GET /goldstandard/diagnostics`; the API docs (`/docs`, `/docs/oauth2-redirect`, `/redoc`, `/openapi.json`); account management (`GET` and `POST /auth/users`, `POST /auth/users/{username}/reset-password`, `/role`, `/disable`, `/enable`, `/reset-mfa`; `POST /auth/mfa/policy`); service keys (`GET` and `POST /auth/service-principals`, `POST /auth/service-principals/{name}/role`, `/disable`, `/enable`, `/keys`, `/keys/{key_id}/revoke`); the audit log (`GET /audit`, `GET /audit.csv`), in a browser session only; who may use a collection (`GET` and `PUT /collections/{name}/access`), in a browser session only; groups (`GET` and `POST /auth/groups`, `POST /auth/groups/{name}/rename`, `PUT /auth/groups/{name}/members`, `POST /auth/groups/{name}/delete`), in a browser session only |

Without a session the API answers `401 AUTH_REQUIRED`; with a role that is too
low, `403 FORBIDDEN`. Programs use service API keys instead of a session
([Service keys](#service-keys)). Jobs and gold-standard sessions belong to no particular
user: anyone with the role may poll or open them, if they may use the collection.

**Who may use each collection** (#606). On top of the role, each collection is
*open* (every account whose role allows it) or *restricted* to the people,
service principals and groups an AI Engineer grants it; AI Engineers reach every
collection. A **group** (#784, the **Groups** page in the Admin menu) holds
people and service principals: its members may use the collections granted to
it while they are members, and a change to a group applies to everyone's next
request. Deleting a group removes its grants and never opens a collection.
A **new collection starts restricted to whoever made it**: one
created on the Collections page or with **+ New** on the Import page, or by an
import under a new name (an import next to an existing collection copies that
collection's access). End Users and other Developers don't see it until an AI
Engineer opens it or grants them access with the **Access** button on the
Collections page. Collections that existed before the upgrade stay open. A
recovery or staging copy of a collection (`<name>__importing_…`,
`<name>__tuning_…`) is usable only by those who may use the copy and every
collection it was made from, so restricting a collection also covers its copies
and their copies. To
anyone else a restricted collection looks like one that doesn't exist (`404`),
everywhere it can be named: Q&A, settings, ingest, gold standard, export, job
status, packages, and the Prepare area's documents imported only into collections
the caller can't use (and their place in preparation jobs). Every
change and refusal is in the audit log.

### Managing accounts

An operator creates the first AI Engineer on the machine running the stack,
with the `python -m auth` command in the api container. After that, AI
Engineers manage accounts on the **Users** page: create an account, reset a
password, change a role, disable and enable. The operator command stays
available for the same changes and for recovery. There is no
self-registration and no email recovery.

```bash
docker compose exec api python -m auth bootstrap <username>          # the first AI Engineer, once
docker compose exec api python -m auth create-user <username> <role> # end_user, developer or engineer
docker compose exec api python -m auth reset-password <username>
docker compose exec api python -m auth set-role <username> <role>
docker compose exec api python -m auth disable <username>
docker compose exec api python -m auth enable <username>
docker compose exec api python -m auth reset-mfa <username>         # remove two-step verification (#607)
docker compose exec api python -m auth list
```

`bootstrap`, `create-user` and `reset-password` print a generated password once,
on the terminal only; it is never logged. The user must change it at their
first login, from the page the UI shows them. Usernames are 3-32 characters of
lowercase letters, digits, `.`, `_` and `-` (case doesn't matter); passwords are
12-256 characters, not the username, and a change must pick a password other
than the current one. Passwords are stored only as scrypt hashes. The last
enabled AI Engineer can't be disabled or demoted. If you are locked out of your
account (a lost password, a disabled account), `create-user`, `enable` or
`reset-password` gets you back in; these don't lift a login throttle (below),
which ends by itself after 15 minutes.
Disabling a user or resetting their password ends their sessions at once; a
role change applies to their next request.

On the Users page, creating an account or resetting a password shows the
generated password once, to the AI Engineer, who passes it on; the user
changes it at first login. An AI Engineer's own password is changed with
"Change password" (it needs the current one), not reset on the Users page.
Accounts are disabled, never deleted, so a username always means the same
person. The last enabled AI Engineer can't be demoted or disabled here either.
Each change made on the Users page is one line in `docker compose logs api`,
naming the AI Engineer, the change and the account, never a password, and one
[audit log](#audit-log) record.

### Two-step verification

Each user can turn on two-step verification (#607) on the **Account** page
(the account menu, top right): scan the QR code with an authenticator app
(Microsoft Authenticator, Google Authenticator, 1Password and the like), or
type the key it shows, and enter the 6-digit code. Logging in then takes the
password and a code from the app. It uses the TOTP standard and needs no SMS,
email or outside service, so it works offline. Setting it up logs out the
user's other sessions.

Setting it up also shows 10 recovery codes, once: each works once in place of
a code, for a lost phone. A user can get a new set (with a code from the app)
and, while it isn't required, turn two-step verification off (with their
password and a code).

An AI Engineer can require it for everyone on the **Users** page, once they have
set it up themselves: until a user sets it up, they can only reach the Account
page. On the Users page an AI Engineer also sees who has it on and can reset
another user's set-up ("Reset two-step"), which logs them out; the user can
then log in with their password and set it up again. An AI Engineer who has
lost both their phone and their recovery codes is recovered by another AI
Engineer, or with `python -m auth reset-mfa <username>`. Service keys are
unchanged: programs have no second factor.

The codes' secrets are stored encrypted in `auth.db` with a key in the
`auth_data` volume (`mfa.key`); recovery codes are stored only as hashes.
Back up `auth_data` as a whole: without `mfa.key`, codes from the apps stop
working and users need a recovery code or a reset.

### Sessions

The browser keeps the session in an HttpOnly, `SameSite=Strict` cookie, which
page scripts can't read. A session ends after 12 hours without a request or 7
days after login, and survives an API restart and closing the browser. Five
failed logins for a username from one address within 15 minutes throttle that
pair for 15 minutes (`429 LOGIN_THROTTLED`); a wrong current password on the
password-change page counts the same way. Every failure answers the same
`LOGIN_FAILED`, whether or not the account exists. Behind Docker's port
publishing every browser on the host may reach the API from the same address,
so in practice the throttle is per username. The proxy also allows at most 10 logins a minute from one
address, with a burst of 5 (`429 LOGIN_RATE_LIMITED`, "Too many login attempts. Wait a minute and try
again."). A change (POST, PUT, PATCH, DELETE) sent with the cookie must
come from this same origin, or it is refused `403 CROSS_ORIGIN_REFUSED`. So is a
download of a package (`GET /packages/{filename}`; a full download removes a
package this instance exported) sent with the cookie from another site, as the browser's
`Sec-Fetch-Site` header says. Each
login, success or failure, is one line in `docker compose logs api`, with the
username and address and never the password.

### Service keys

Programs (a nightly import, a script, later the MCP server) call the API with a
service API key instead of logging in. A key belongs to a **service
principal**: an account for a program, with a name and one role (End User,
Developer or AI Engineer), that can't log in to the browser. Keys are issued
only to service principals, never to people.

AI Engineers manage them on the **Service keys** page: create a principal,
change its role, disable or enable it, issue keys and revoke them. A new key
is shown once, on that page; the API stores only its SHA-256, so a lost key
can't be shown again, only replaced. A key looks like `rag_<12-character id>_<43
characters>`; the id names it in the list and in the log. Send it in the
`Authorization` header, never in a URL:

```bash
curl -H "Authorization: Bearer $RAG_KEY" http://localhost:8080/api/collections
```

- A key can do what its principal's role allows at the time of each request: a
  role change applies at once. It can't manage accounts, principals or keys,
  groups or collection access, set up or manage two-step verification, read
  the audit log, log out or change a password, whatever the role
  (`403 KEY_NOT_ALLOWED`), so a leaked key can't mint new credentials or open a
  collection to someone else. `GET /auth/me` tells a program which
  principal and role its key has.
- Every key expires. Choose its lifetime in whole days when issuing it, 1 to
  365, 90 by default. It can't be extended.
- **Rotating** a key: issue a new key for the same principal, switch the
  service over to it, then revoke the old one. Both keys work until then.
- **Revoking** a key stops it at once. Revoked and expired keys stay listed and
  never work again.
- **Disabling** a principal stops all its keys until it is enabled again;
  enabling makes its unrevoked, unexpired keys work again, so after a leak,
  revoke the leaked key too. If no AI Engineer can log in, the operator command
  can disable a principal: `docker compose exec api python -m auth disable <name>`.
- An invalid, expired or revoked key, or one of a disabled principal, gets
  `401 KEY_INVALID`. A request with an `Authorization` header is judged by that
  header only, even if it also carries a session cookie. Key requests need no
  `Origin` header.
- Principals share the username rule and the name pool with people, and are
  disabled, never deleted, so a name always means the same account. They don't
  appear on the Users page. The operator command's `list` shows them as
  `service account`; `set-role`, `disable` and `enable` work on them, and
  `reset-password` refuses them (they have no password). The command can't
  issue keys.
- Each change on the Service keys page is one line in `docker compose logs api`,
  naming the AI Engineer, the principal and the key id, never the key.
  It is also an [audit log](#audit-log) record.

### Audit log

The audit log records who did what, to which data, and with what result (#29).
AI Engineers read it on the **Audit** page: filter by time (UTC), actor,
action, collection and result, page back through older records, and download
the matching records as CSV. Opening the page and downloading the CSV are
recorded too.

**What is recorded.** Logins (successful, failed and throttled; repeated
failures for one username from one address within a minute are one record and
then one more with their count), logouts and
password changes; queries; creating and deleting collections; saving ingest,
retrieval and answer settings (never the text of the answer settings); ingest, export, import and tuning jobs, once when
started and once when they end (succeeded, failed or interrupted by a
restart); saving and downloading gold-standard files; downloading an export
package (`package.download`, with `completed` true or false; a header check,
`HEAD`, has `head: true` instead) and each
deletion of one, after its download or when it expired (`package.delete`,
with the reason; an expiry's actor is `system`); every change and
refusal on the Users and Service keys pages; every `python -m auth` action
but `list` (actor `operator`); every `python -m loader` run past its arguments
(`operator.load`, actor `operator`, result `success`, `refused`, `failed` or
`interrupted`, with the package, the collection and the chunks loaded or the
code; see [Query-only mode](#query-only-mode));
reads of the audit log; and each API start.
Each record names the actor (a username, a service principal with the key id,
`operator` or `system`), their role at the time, the client address, the
collection or account acted on, the result with the HTTP status, and the
action's parameters: a query's settings, the names, count and total size of
uploaded files, whether an export is encrypted and its package name, a new
role, a key id. A refusal is recorded when the API knows who was refused (a
`403`); requests without a valid session or key aren't. Browsing (other `GET`
requests and job polling) isn't recorded.

**What never is.** Passwords (typed, current, new or generated), session
cookies, API keys, export passphrases, answers and document text. A query's
question text is left out unless the operator sets `AUDIT_LOG_QUESTIONS` to
`true` in `docker-compose.yml` (exactly `true` or `false`; the default is
`false`). Some clients want questions logged and others don't; the Audit page
says which applies, and each API start records it. There is no switch in the
UI. A logged question has email addresses, phone numbers, street addresses
and ID numbers replaced (see Guardrail events below).

**Where it is.** `audit.jsonl` (JSON Lines, one record per line) in the
`ingest_uploads` volume, under `audit/`, readable only inside the api
container. When it reaches `AUDIT_LOG_MAX_BYTES` (10 MiB) it is renamed
`audit.jsonl.1`, older files move up by one, and the oldest beyond
`AUDIT_LOG_KEEP` (10) is deleted; nothing else removes or edits a record.
At a few hundred bytes a record that is tens of thousands of actions; copy the
CSV, or the folder, to keep more. `scripts/backup.sh` backs up the
`ingest_uploads` volume, this folder included
([Backing up and restoring](#backing-up-and-restoring)). To read the files
directly:

```bash
docker compose exec api sh -c 'cat /app/uploads/audit/audit.jsonl'
```

**From a script.** `GET /api/audit` answers a page of records, newest first
(`limit`, at most 1000, default 100), with `next_before` to pass as `before`
for the next page; `GET /api/audit.csv` answers every match. Both take
`from`, `to` (ISO 8601), `actor`, `action`, `collection` and `result`, and
need an AI Engineer's browser session: an API key gets `403 KEY_NOT_ALLOWED`,
so a leaked key can't read the log.

**If a record can't be written** (a full disk, say), the action still
happens: the API writes an `ERROR` line to `docker compose logs api`, and the
Audit page shows how many records were lost since the API started.

**Addresses.** The client address is the one nginx saw. On Docker Desktop
that isn't the client's own: every browser, on this Mac or, in LAN mode, on
other machines, shows the same Docker address (see [Things to
know](#things-to-know)). The actor tells people apart; on Docker Engine on
Linux the address normally does too.

The `docker compose logs api` lines for logins and account changes are
unchanged; the audit log is the durable record.

**Guardrail events (#1115).** Each pass or block by an answer guardrail
(ingest scan, input filter, question gate, retrieval gate, output filter,
grounding check) is one line in its own day file,
`audit/guardrail-YYYY-MM-DD.jsonl` (UTC), apart from `audit.jsonl`: the gate,
the decision, a short reason code, the collection, who asked and from where,
and the question. Before it is written, the question has email addresses,
phone numbers, street addresses and ID numbers (SSNs, card numbers, long digit
runs) replaced with `[EMAIL]`, `[PHONE]`, `[ADDRESS]` and `[ID]`, and is cut to
2,000 characters. This is a pattern scan: it doesn't catch names or unusual
formats. An anonymous question (#1109) leaves only the gate, decision, reason
and collection. A day file grows to at most `GUARDRAIL_LOG_MAX_BYTES_PER_DAY`
(50 MiB): past it, that day's events are counted but not written, with one
warning in the API log, and the blocks count below still includes them until a
restart. Day files older than `GUARDRAIL_LOG_RETENTION_DAYS` (30, today
included) are deleted at start and every hour, and each deletion is a
`guardrail.expire` record in `audit.jsonl`. `GET /api/audit/guardrail-blocks`
(`days`, 1-90, default 30; an AI Engineer's browser session, never an API key)
answers the blocks per day and gate.

### Calling the API from the command line

Log in once with a cookie jar only you can read, then send the jar, and an
`Origin` header for changes, with every request:

```bash
umask 077
printf 'Password: '; read -rs RAG_PW; echo
# printf is a shell builtin, so the password never appears in the process list.
# (A password containing " or \ needs JSON escaping.)
printf '{"username": "alice", "password": "%s"}' "$RAG_PW" \
  | curl -s -c ~/.rag-session -H 'Content-Type: application/json' --data-binary @- \
      http://localhost:8080/api/auth/login
unset RAG_PW

curl -b ~/.rag-session http://localhost:8080/api/collections
curl -b ~/.rag-session -H 'Origin: http://localhost:8080' -X POST http://localhost:8080/api/auth/logout
```

The curl examples below assume you are logged in this way. `GET /health` needs
no session and answers only `{"status": "ok"}` or `{"status": "degraded"}`;
the full report, `GET /health/details`, needs a Developer or AI Engineer.

### Upgrading from the role picker

Before #25 the landing page let anyone pick a role and the API checked nothing.
After upgrading, the API refuses everything but `/health` until an operator
runs `docker compose exec api python -m auth bootstrap <username>`; until then
the UI shows that command. Then create an account for each person with
`create-user`. The role picker and the "Switch Role" button are gone, and
nothing about the role is kept in the browser. Accounts live in the new
`auth_data` volume.

For the full upgrade steps (backup, rebuild, bootstrap), see
[Upgrading from 1.1.0 to 1.2.0](#upgrading-from-110-to-120).

**Recreate the proxy when you upgrade.** `proxy/nginx.conf` now forwards the
browser's `Host` with its port, which the API's same-origin check compares with
`Origin`. The file is a single-file bind mount, so a running proxy keeps the old
copy: until it is recreated, every change the UI sends (a query, an upload,
logout, a password change) is refused `403 CROSS_ORIGIN_REFUSED`, although the
login itself works. Update as in
[Updating to a newer version](#updating-to-a-newer-version): its rebuild step
recreates the proxy.

A package's `retrieve.py` now logs in: `python3 retrieve.py --username alice
"question"` asks for the password (or reads it with `--password-stdin`). A
`retrieve.py` from a package exported before this change sends no login, so the
API refuses it with `AUTH_REQUIRED`; export the collection again for one that
logs in.

## Sharing with your office

By default the workbench answers only on the machine running Docker: the proxy
is published on `127.0.0.1:8080`, over plain HTTP. LAN mode (#26) lets other
machines on your network use it, over TLS. It is opt-in: without
`docker-compose.lan.yml` nothing changes.

The proxy also checks the name in each request (#664). By default it answers
only `http://localhost:8080` and `http://127.0.0.1:8080`; another name for this
machine, even one that points at `127.0.0.1`, gets `421 Misdirected Request`.
That stops a web page on a DNS-rebinding domain from reaching the workbench
through your browser.

In LAN mode:

- the proxy publishes HTTPS on every network interface of this machine, port
  443, and nothing else. `http://localhost:8080` stops answering, and there is
  no plain-HTTP port or redirect;
- the session cookie is marked `Secure`, so browsers send it only over TLS;
- the API refuses to start unless an enabled AI Engineer account exists and the
  cookie is `Secure`. It then exits with one line in `docker compose logs api`
  saying why, and the proxy doesn't start, so nothing is published.

### 1. Create the first AI Engineer in the default mode

LAN mode won't start without one, so set the system up first, as in the
[Quick start](#quick-start):

```bash
docker compose up -d
docker compose exec api python -m auth bootstrap <your-username>
```

Log in at `http://localhost:8080` and choose your new password. Create the
other accounts now or later from the Users page.

### 2. Choose a certificate

Browsers check that the certificate names the address they typed. Pick one of:

- **A self-signed certificate (the default).** Name every way clients will
  reach this machine in `RAG_LAN_HOSTNAMES`, comma-separated, in your shell or
  in a `.env` file next to `docker-compose.yml`:

  ```bash
  RAG_LAN_HOSTNAMES=office-mac.local,192.168.1.20
  ```

  On first start the `tls-init` step generates a certificate for those names
  plus `localhost`, valid for 825 days, and keeps it in the `lan_certs` volume.
  It is reused on later starts, and replaced when it expires or the names
  change. Browsers warn that it isn't trusted: compare the SHA-256 fingerprint
  the browser shows with the one `docker compose logs tls-init` prints before
  you accept it, once per browser.
- **Your own certificate.** Put the certificate (with its chain, server
  certificate first) and its unencrypted key in `proxy/certs/cert.pem` and
  `proxy/certs/key.pem`. git ignores everything in that folder. When both files
  are there they are used, and `RAG_LAN_HOSTNAMES` isn't needed. A key that
  doesn't match the certificate stops the start; an expired certificate is used,
  with a warning in `docker compose logs tls-init`.
- **mkcert, for a small office.** [mkcert](https://github.com/FiloSottile/mkcert)
  makes a local certificate authority and certificates signed by it, so
  browsers that trust that authority show no warning:

  ```bash
  mkcert -install                  # creates the local authority on this machine
  mkcert -cert-file proxy/certs/cert.pem -key-file proxy/certs/key.pem \
    office-mac.local 192.168.1.20 localhost
  mkcert -CAROOT                   # the folder holding rootCA.pem
  ```

  Install `rootCA.pem` (never `rootCA-key.pem`, which can sign certificates for
  any site) as a trusted root on each client machine: on a Mac, open it in
  Keychain Access, then set it to "Always Trust".

**The names the proxy answers for (#664).** In LAN mode the proxy answers only
for the names in its certificate, plus `localhost` and `127.0.0.1`: with the
self-signed certificate, the names in `RAG_LAN_HOSTNAMES`; with your own, the
DNS names and IP addresses it is issued for (a wildcard such as
`*.office.example` covers every name under `office.example`). A request for any
other name, such as an address you didn't list or a DNS-rebinding page's
domain, gets `421 Misdirected Request`. To add a name, add it to
`RAG_LAN_HOSTNAMES` or to your certificate. `docker compose logs tls-init` warns
about a certificate name it can't use.

After changing the certificate files or `RAG_LAN_HOSTNAMES` on a running LAN
stack, run the `up` command below again, then restart the proxy so nginx loads
the new pair and names:
`docker compose -f docker-compose.yml -f docker-compose.lan.yml restart proxy`.

### 3. Start in LAN mode

```bash
docker compose -f docker-compose.yml -f docker-compose.lan.yml up -d
```

Use the same two `-f` options for every `docker compose` command while in LAN
mode. Easier: put this line in `.env`, next to `docker-compose.yml`:

```bash
COMPOSE_FILE=docker-compose.yml:docker-compose.lan.yml
```

Plain `docker compose` commands then use LAN mode, in every Terminal window. If
you have a `docker-compose.override.yml`, list it between the two, or it isn't
read ([Local settings](#local-settings)).

Clients open `https://office-mac.local/` (one of your names). Port 443 taken?
Set `RAG_LAN_PORT=8443` the same way as the names and open
`https://office-mac.local:8443/`.

Allow incoming connections to Docker in the host firewall if it asks; the
firewall, not this project, decides which networks can reach the port.

### Going back to the default

If you put `COMPOSE_FILE` in `.env`, remove that line first, or the plain
`docker compose up -d` starts LAN mode again.

```bash
docker compose -f docker-compose.yml -f docker-compose.lan.yml down
docker compose up -d
```

Accounts, collections and everything else are kept (`down` without `-v`).
`down` removes the LAN containers, `tls-init` included; the `lan_certs`
volume is kept, unused until you switch again.

### Things to know

- **No HSTS.** The proxy doesn't send `Strict-Transport-Security`. With a
  self-signed or mkcert certificate, HSTS would turn a later certificate change
  into a browser error with no way past it.
- **Client addresses on Docker Desktop.** The login throttle locks a username
  for 15 minutes after 5 failures from one client address. Measured on Docker
  Desktop for Mac (#26): nginx doesn't see the client's own address. A request
  to the port through this Mac's LAN address arrived from `192.168.65.1`
  (Docker Desktop's address for the host) and one through `localhost` from the
  Docker network's gateway. Other machines' connections take the same port
  forwarding, so expect them to share one address: then 5 wrong passwords for a
  username, from anyone on the network, lock that username for everyone for 15
  minutes. The proxy's login rate limit, 10 a minute per client address with a
  burst of 5, is then one limit shared by the whole network. Docker Engine on
  Linux normally keeps the real client address.
- **The audit log's addresses.** For the same reason, every record of the
  [audit log](#audit-log) from another machine shows that one address; its
  actor names who acted.
- **Engine 28.0.0 or newer** is still required, as for the default mode.

## Query-only mode

A query-only instance (#670) answers questions on collections built somewhere
else and can't change them. You build and tune collections on a full instance,
export them, copy the package to the query-only machine and load it there. The
query-only side has no uploads, preparation, ingest, re-chunking or collection
deletes, which keeps it small and stable and is the safer thing to put on your
network. It can run on another machine with nothing connecting it to the build
instance, and that machine can be offline.

It is opt-in, with `docker-compose.query-only.yml` next to the base file:

```bash
docker compose -f docker-compose.yml -f docker-compose.query-only.yml up -d
```

To share it with your office too, add LAN mode's file (#26) and use this instead:

```bash
docker compose -f docker-compose.yml -f docker-compose.lan.yml -f docker-compose.query-only.yml up -d
```

**What it refuses.** With `RAG_QUERY_ONLY=true` the API answers `403 QUERY_ONLY`
to every route that creates, changes or deletes a collection or its data:
creating and deleting collections, ingest, document preparation, saving the
chunking, retrieval and answer settings, gold standard generation, edits and saves,
re-chunking, re-embedding and re-indexing, and importing a package through the
API. Whoever may not use a route at all is still refused as before (`401`,
`FORBIDDEN`). The UI shows a **Query-only** tag and hides the Import, Prepare,
Chunking, Retrieval and Gold Standard pages, the Transfer page's import
controls, and **+ New Collection** and **Delete** on the Collections page.

**What keeps working.** Questions, accounts and two-step verification, service
keys, who may use each collection (the Collections page's **Access**), the
audit log, health, and export with the package list and download.

### Two machines: export, copy, load, query

1. **Export** on the build machine (the Transfer page). The package is written
   to that machine's `./exports/`, encrypted to a new key by default, with its
   key file beside it. Download the key file (**Download key**, or `curl`; on a
   Linux host the key file belongs to root, so download it rather than copying
   it) and keep it apart from the package until the load. Copy the package off in time: a package exported
   there is deleted `EXPORT_RETENTION_HOURS` after its export (24 hours by
   default), or as soon as it has been fully downloaded through the API
   ([Downloading a package](#downloading-a-package-and-when-packages-are-deleted)).
   Downloading it on the Transfer page gives you the file and removes it from
   the server.
2. **Copy** the package into `./exports/` on the query-only machine (scp, a
   shared folder or a USB drive). Nothing connects the two instances. There
   the package wasn't exported, so it never expires and a download doesn't
   delete it: delete it by hand once it is loaded.
3. **Start** the query-only instance as above. On a new machine, create the
   first AI Engineer first (`docker compose exec api python -m auth bootstrap
   <username>`); in LAN mode, do that in the default mode, as
   [Sharing with your office](#sharing-with-your-office) says. A machine with
   no internet installs with the offline bundle (`package-offline.sh`, see
   [Moving to another Mac](#moving-to-another-mac)).
4. **Load** it on the host:

   ```bash
   docker compose exec api python -m loader <package> [--on-conflict abort|rename|replace]
   ```

   `<package>` is the file's name in `./exports/`. The loader runs the same
   import code and checks as the Transfer page's import: the archive, its
   digests and its sources, and the embedding model and dimensions, which must
   be the build machine's (`EMBED_MODEL`), or the load is refused with
   `EMBEDDING_MISMATCH`. `--on-conflict` is `abort` by default (refused when the
   collection exists); `rename` loads it under a new name; `replace` loads a
   newer build over the existing collection. While any load runs, whatever
   its mode, a question or export of its collection can meet it half-built or
   fail: wait for the loader to finish. For an encrypted package
   (`.tar.gz.age`) its age header says which secret opens it. A key package
   reads its key file on standard input, `docker compose exec -T api python -m
   loader <package> < <package>.key`, or asks for the `AGE-SECRET-KEY-1...` line
   without echo on a terminal (`KEY_FILE_REQUIRED`, `KEY_FILE_INVALID` refuse the load). A
   passphrase package asks for the passphrase, or reads it as the first line of
   standard input with `... < passphrase-file`. Neither is ever an argument. One load runs at a
   time. Each step is a line starting `loader:`; the exit status is 0 loaded,
   1 refused or failed, 2 a usage error; each run is an `operator.load` record
   in the [audit log](#audit-log), with result `success`, `refused` (before the
   load), `failed` or `interrupted`. The loader runs only on a query-only
   instance: a full instance imports on the Transfer page.

   **If a load is stopped** (Ctrl-C), it is recorded as `interrupted` and
   then ends at once. A collection it was building is left half-built until
   the next load, which removes it first. The load's work folder (`import-*`
   in the upload volume, several GB for a package with models) and, for a
   `replace`, its scratch staging collection stay until the API restarts:
   run `docker compose restart api` to remove them. A `replace` builds the
   package into a recovery collection (`<Name>__importing_<token>`) before it
   deletes the old collection, so one stopped after that delete leaves
   `<Name>` missing or partial: the old data is gone, and the recovery
   collection holds the package's data, not the old collection's. To put
   `<Name>` back, load the package again with `--on-conflict replace`. The
   recovery collection stays (a query-only instance can't delete it).
5. **Open it** to the people who should use it. Every collection the loader
   creates, a `rename` included, starts restricted with no grants, so only AI
   Engineers can use it until one opens it or grants it to accounts and keys
   on the Collections page (**Access**). The loader never copies another
   collection's access; only a `replace` keeps the collection's access.
6. **Query.** Users ask questions on the Q&A page or through the API, on this
   machine or, in LAN mode, from the network.

**Models.** The query-only instance needs the embedding model and the answer
model. With the default settings that is one LLM. If the build machine uses a
separate `BUILD_LLM_MODEL`, set the LLM settings on the query-only machine so
the build model is the answer model (for example `BUILD_LLM_MODEL` equal to
`ANSWER_LLM_MODEL`), so Ollama doesn't download a model nothing there uses.

## External Ollama (native)

By default the stack runs Ollama in its own container. On a Mac that container
uses only the CPU, and elsewhere it needs extra setup to reach a GPU. External
Ollama mode (#673) leaves that container out and uses an Ollama installed
natively on the same machine, which uses the Apple GPU (Metal) on a Mac and
NVIDIA or AMD GPUs on Linux and Windows. Preparation, ingest embeddings, gold
standard generation and answering all get faster. The contained stack stays
the default; this is opt-in, for full and query-only instances alike.

The native Ollama is yours, and other apps and models may share it. rag-docker
never pulls, installs, deletes or unloads a model in it, and never changes its
server settings: it checks that the models it needs are there and tells you
what to pull.

Tested with Ollama v0.40.18, the release the CI job pins: on Linux by that
job; on macOS the stack's relay (step 3) was checked against v0.40.18, and a
full verify run in this mode passed, with some checks skipped in it
([details](scripts/verify/README.md)). Test it on your own machine before
others rely on it. Older than 0.3.14, the version the
contained stack runs, isn't supported. The Windows steps below are **not yet
verified**.

### 1. Install Ollama

- **macOS:** the app from <https://ollama.com/download>, or `brew install ollama`.
- **Windows:** the installer from <https://ollama.com/download> (`OllamaSetup.exe`).
- **Linux:** the tested release from its GitHub release page, checked before
  it is installed (as the CI job does), or your distribution's package. Take
  the sha256 from the release page's asset list
  (<https://github.com/ollama/ollama/releases/tag/v0.40.18>); for v0.40.18 on
  x86-64 it is the one below. The official `curl ... | sh` install script
  downloads the binary without any check, so these steps do its work instead:

  ```bash
  sudo apt-get install -y zstd   # or your distribution's zstd package
  curl -fsSLO https://github.com/ollama/ollama/releases/download/v0.40.18/ollama-linux-amd64.tar.zst
  echo "b82649006cb5b54ed1237fa2d1a26a7f939a4fd03150033759acbff7ff315adf  ollama-linux-amd64.tar.zst" | sha256sum -c -
  zstd -dc ollama-linux-amd64.tar.zst | sudo tar -xf - -C /usr/local
  id ollama >/dev/null 2>&1 || sudo useradd -r -s /bin/false -U -m -d /usr/share/ollama ollama
  printf '%s\n' '[Unit]' 'Description=Ollama Service' 'After=network-online.target' '' \
    '[Service]' 'ExecStart=/usr/local/bin/ollama serve' 'User=ollama' 'Group=ollama' \
    'Restart=always' 'RestartSec=3' '' '[Install]' 'WantedBy=default.target' \
    | sudo tee /etc/systemd/system/ollama.service
  sudo systemctl daemon-reload
  ```

  On ARM64, use `ollama-linux-arm64.tar.zst` and its digest from the same page.

Check it with `ollama --version`.

### 2. Run it as a service that starts at boot

- **macOS:** the app starts at login (keep it in the menu bar); with Homebrew,
  `brew services start ollama`.
- **Windows:** the installed app starts at sign-in and runs in the tray.
- **Linux:** the unit from step 1 (or your package's): `sudo systemctl enable --now ollama`.

### 3. Reachable from Docker, not from your network

Ollama has no authentication: anyone who reaches its port can use, pull or
delete its models. Keep it where only this machine's Docker reaches it, never
on `0.0.0.0`.

- **Docker Desktop (macOS, Windows):** keep Ollama's default, `127.0.0.1:11434`.
  The stack reaches it through Docker Desktop's `host-gateway`, which leads
  to the host's loopback. Ollama on loopback refuses (`403 Forbidden`) a
  request whose host name isn't a local one (`localhost`, `*.local`,
  `*.internal`), and the containers call it `ollama`. So the overlay runs a
  small relay, `ollama-relay` (nginx, the proxy's image): it answers as
  `ollama` inside the stack and passes the requests rag-docker makes
  (`/api/chat`, `/api/embed`, `/api/tags`, `/api/version`, `/api/ps`) on to
  the host as `host.docker.internal`, which Ollama accepts (#966), and refuses
  any other path, such as pulling or deleting a model, with 403 (#972). It
  publishes no port.
- **Linux:** a container can't reach the host's `127.0.0.1`. Bind Ollama to the
  `docker0` bridge address, which is what `host-gateway` resolves to (find it
  with `ip -4 addr show docker0`; by default `172.17.0.1`):

  ```bash
  sudo systemctl edit ollama
  # add, then save:
  # [Service]
  # Environment="OLLAMA_HOST=172.17.0.1:11434"
  sudo systemctl restart ollama
  ```

  Not the compose network's own gateway: `host-gateway` doesn't lead there.
  The `ollama` command then needs the same address: `OLLAMA_HOST=172.17.0.1:11434 ollama list`.

  **Then add a firewall rule.** Binding to the `docker0` address doesn't keep
  Ollama off your network by itself: Linux accepts packets for that address on
  any interface, so a machine on your network that routes `172.17.0.0/16`
  through this host reaches it. Drop TCP 11434 on every interface except
  loopback (the `ollama` command), `docker0` and the compose networks' bridges
  (`br-...`):

  ```bash
  sudo iptables -I INPUT -p tcp --dport 11434 -j DROP
  sudo iptables -I INPUT -p tcp --dport 11434 -i br-+ -j ACCEPT
  sudo iptables -I INPUT -p tcp --dport 11434 -i docker0 -j ACCEPT
  sudo iptables -I INPUT -p tcp --dport 11434 -i lo -j ACCEPT
  ```

  Each `-I` goes to the top, so the three accepts end up above the drop. These
  rules last until the next reboot: save them with your distribution's tool
  (for example `sudo netfilter-persistent save` on Debian and Ubuntu), or write
  the same rules in `ufw` or `firewalld` if you use one of those.
  `scripts/check-external-ollama.sh` can't see firewall rules: its `ok` for a
  `docker0` listener holds only with this rule in place.

### 4. Pull the models

rag-docker needs the embedding model and the LLMs its settings name
(`EMBED_MODEL`, and `ANSWER_LLM_MODEL` and `BUILD_LLM_MODEL`, which fall back to
`LLM_MODEL`; see [Configuration](#configuration)). With the defaults:

```bash
ollama pull nomic-embed-text
ollama pull llama3.1:8b
```

`bash ollama/compose-models.sh` prints the names your settings resolve to.
The embedding model must be the one your collections were built with (#390):
vectors from another model are meaningless, and import refuses such a package.

### 5. A shared Ollama: no server changes

The Ollama server's own settings (`OLLAMA_KEEP_ALIVE`, `OLLAMA_NUM_PARALLEL`,
`OLLAMA_CONTEXT_LENGTH`) are left as you have them, for your other apps.
rag-docker sends what it needs with its own requests instead, in both modes:
`num_ctx` (`OLLAMA_NUM_CTX`, 2048) with its LLM chat requests, and `keep_alive`
(`OLLAMA_KEEP_ALIVE`, `5m`) with every request; an embedding request keeps the
embedding model's own context. These are the values the contained stack has
always used, so results match it. Weaviate's own embedding calls (ingest, and
semantic and hybrid questions) can't carry options, so they use your server's
settings.

### 6. Check that the GPU is used

Run a question, then `ollama ps`: the `PROCESSOR` column should say `GPU`.
Watch Activity Monitor's GPU History (macOS), `nvidia-smi` (NVIDIA), or Task
Manager's GPU tab (Windows).

- **No GPU detected:** update the GPU driver (NVIDIA, AMD) and restart Ollama;
  on Linux check `journalctl -u ollama` for the GPU it found.
- **Out of memory, or a model loads on the CPU:** other loaded models count,
  yours and other apps'. `ollama ps` and `/api/health/details`
  (`resources.ollama_loaded`) list them; rag-docker only reports them.
- **Port 11434 in use:** another Ollama is running, for example the app and a
  Homebrew service, or rag-docker's own `ollama` container: stop one.

### 7. Turn it on and check

If the contained stack is running, stop it first, with the files you started
it with and without this overlay (your volumes are kept; never add `-v`):

```bash
docker compose down
```

Otherwise its `ollama` container keeps running next to the relay, the name
`ollama` reaches both, and the helper below reports it (#966). Then:

```bash
docker compose -f docker-compose.yml -f docker-compose.external-ollama.yml up -d
```

With LAN mode and query-only mode too, use this instead: their files first and
this one last. With only one of them, leave the other's file out.

```bash
docker compose -f docker-compose.yml -f docker-compose.lan.yml -f docker-compose.query-only.yml -f docker-compose.external-ollama.yml up -d
```

Then check it:

```bash
bash scripts/check-external-ollama.sh
```

The helper checks, on this host, that Ollama listens only on loopback (or
`docker0` on Linux), and warns otherwise; then, from inside the api container,
that the name `ollama` resolves to the relay alone and that it reaches Ollama,
its version and each model, with the exact `ollama pull` line for a missing
one. If `ollama` resolves to more than one address, the contained `ollama`
container is still running: run `docker compose down --remove-orphans` without
this overlay (volumes kept), then this step's `up -d` again. It exits 0 when all is well, 3 with
warnings and 1 with a problem. It only reads. Set `COMPOSE_FILE` if you started
the stack with other files. `/api/health/details` reports the Ollama version,
and the API logs one `Ollama model missing: <name:tag>. On the Ollama host,
run: ollama pull <name:tag>` line per missing model at start; while any is
missing, `/api/health` answers 503 and the UI waits, as in the contained stack.

On Windows (not yet verified), in PowerShell:

```powershell
Get-NetTCPConnection -LocalPort 11434 -State Listen | Select-Object LocalAddress
# only 127.0.0.1 or ::1; anything else is reachable from your network
docker compose exec -T api python -m ollama_check
```

In external mode:

- the `ollama` service and its model volume aren't used;
- import and the loader check the models through Ollama and never install
  them, so a package's bundled models aren't installed: pull them on the
  Ollama host instead;
- export with models (`include_models`) is refused with
  `400 MODELS_NOT_EXPORTABLE`: rag-docker doesn't read the native model store;
- the 12 GB Docker-memory advice in `/health/details` doesn't apply and isn't
  given;
- `bash install-offline.sh --external-ollama` installs the offline bundle
  without restoring its model weights and prints the `ollama pull` lines.

**Your own override file.** `docker compose` reads `docker-compose.override.yml`
by itself only when you give no `-f`. With `-f`, list it yourself, before
`docker-compose.external-ollama.yml`. The overlay replaces the api's list of
mounts, so api mounts your override adds (a model store bind, for example) are
dropped: repeat the ones you need, without a model store, in another file after
the overlay.

### 8. Upgrading Ollama, and going back to the contained default

- **Upgrade:** the macOS app updates itself (or `brew upgrade ollama`); run the
  Windows installer again; on Linux remove the old libraries
  (`sudo rm -rf /usr/local/lib/ollama`), repeat step 1's download, check and
  extraction with the new release and its digest, then
  `sudo systemctl restart ollama` (your `systemctl edit` drop-in stays). Then
  `bash scripts/check-external-ollama.sh`.
- **Back to the contained default:** `docker compose -f docker-compose.yml -f
  docker-compose.external-ollama.yml down`, then `docker compose up -d`
  without the overlay. If your `.env` has a `COMPOSE_FILE` line, take the
  overlay out of it first, or the plain `up -d` uses it again. The `ollama` container pulls its models into the
  `ollama_models` volume on its first start (about 5.2 GB). Your collections
  keep working: both modes reach Ollama as `http://ollama:11434`.

## Hosted Claude (Anthropic API)

By default the answer model runs on your machine. You can have a Claude model
answer questions through the Anthropic API instead (#1105). It is opt-in:
without the overlay below, nothing changes and nothing is sent.

> **Your questions and passages leave this machine.** With this option, each
> question, the passages retrieved from your documents to answer it (with their
> file names, in the `engineer` format), and the collection's [answer
> instructions](#rules-for-a-collections-answers), if it has any, are sent to
> Anthropic. So are the names of the [exact references](#exact-references) shown
> above an answer ("Rivers 4:8"), never their text. Anthropic bills your account
> for each question. Any signed-in user, an End User included, can ask
> questions, and each question that reaches Claude makes two billed calls (its
> rewrite and its answer), three with a collection's [question
> gate](#rules-for-a-collections-answers) on, whose check call sends the question
> with the collection's scope and handoff topics. Signed-in questions are limited in length and
> number, and you can set a daily spending cap (see [Question limits and
> spending cap](#question-limits-and-spending-cap)), but still use a separate
> API key, in a workspace of its own with a spend limit set in the Anthropic
> Console. With [anonymous
> questions](#anonymous-questions-one-collection) turned on
> (`docker-compose.anonymous-qa.yml`), visitors with no account can also ask the
> one opened collection: their questions reach Claude and are billed to you too,
> within the limits set there. How long Anthropic keeps the data, and what it
> may do with it, is set by its terms, not by this platform: read [API and data
> retention](https://platform.claude.com/docs/en/manage-claude/api-and-data-retention)
> and [how long data is
> stored](https://privacy.claude.com/en/articles/7996866-how-long-do-you-store-my-organization-s-data)
> first, and tell the people who ask questions here.

What stays here: your document files, embeddings, the vector store, retrieval,
document preparation and gold standard pairs. So you still need Ollama, with the
embedding model and the build model.

**Turn it on.** You need an Anthropic API key, and the machine needs outbound
HTTPS to `api.anthropic.com`.

1. Put the key, and nothing else, in a file outside this folder that only you
   can read. Typing it at the prompt keeps it out of your shell history:

   ```bash
   mkdir -p ~/.config/rag-docker
   (umask 077; read -rs KEY && printf '%s\n' "$KEY" > ~/.config/rag-docker/anthropic_api_key)
   ```

2. Start the stack with the overlay. In `.env`, write the file's full path, not `~`:

   ```bash
   export ANTHROPIC_API_KEY_FILE=~/.config/rag-docker/anthropic_api_key
   docker compose -f docker-compose.yml -f docker-compose.anthropic.yml up -d
   ```

   Use the same `-f` files, and the same variable, with every later
   `docker compose` command. With LAN mode, query-only mode or an external
   Ollama, add this overlay to their `-f` list.

3. Check it: `docker compose ... logs api` has a line starting `Questions are
   answered by the Anthropic API`, and the Health page shows the answer LLM as
   hosted. Then ask a question: nothing else tests the key.

`ANTHROPIC_MODEL` picks another Claude model, by its exact ID, such as
`claude-sonnet-5-5`. The default is `claude-opus-5-5`.

**Change the key:** write the new one to the file, then run the same `up -d`
with `--force-recreate api`. The API reads the key only when it starts.

**Turn it off:** run `docker compose up -d` without the overlay. Collections
aren't affected, in either direction.

Good to know:

- **The key** is mounted in the api container as a Compose secret. The API keeps
  it in memory and sends it only to Anthropic. It isn't in logs, the audit log,
  telemetry, backups, packages or any API response. You can set
  `ANTHROPIC_API_KEY` itself on the api service instead, with
  `ANSWER_LLM_PROVIDER: anthropic`, in your own `docker-compose.override.yml`
  and without the overlay, but then `docker inspect` and `docker compose config`
  show the key.
- **A missing or malformed key stops the API** with a `Settings refused:` line in
  its log, which never shows the key.
- **If Anthropic can't answer, the question fails** with a message that says why
  (rate limit, refused key, billing, an unknown model, no connection). It never
  falls back to the local model, so you always know which model answered. Each
  call is tried at most three times, within 140 seconds.
- **The health check never calls Anthropic,** since each call costs money. The
  Health page shows the model as "Hosted (Anthropic API), not checked".
- **Only the answer model is hosted.** It rewrites the question and writes the
  answer. The local answer model isn't used, though the contained Ollama still
  downloads it. Packages still name and bundle the local one.
- **A collection's [answer settings](#rules-for-a-collections-answers) apply to
  Claude too,** except `temperature`: current Claude models refuse one, so it
  isn't sent. It stays saved, and applies again when the local model answers.
- **An air-gapped machine can't use it:** the API starts, and each question
  answers `503 SERVICE_UNAVAILABLE`. The offline bundle needs nothing extra.

## Anonymous questions (one collection)

You can let people on your office network ask questions of one collection
without an account (#1109), for example a public handbook or a policy
collection behind a help-desk page. It is off unless you turn it on, in two
steps: the operator starts the stack with an overlay, then an AI Engineer opens
one collection. Everything else still needs an account.

> **Office network only.** Anyone who can reach the instance can ask questions
> of the open collection, and get answers drawn from everything in it. Don't
> expose an instance with this on to the internet: it is meant for an office
> network only. A web page on another site can't use it (its browser requests
> are refused), but any program on the network can.

**1. Turn it on (the operator).** Add `docker-compose.anonymous-qa.yml` after
the other files:

```bash
docker compose -f docker-compose.yml -f docker-compose.anonymous-qa.yml up -d
```

With LAN mode, query-only mode or the hosted Claude model, keep their files and
add this one last, for example
`-f docker-compose.yml -f docker-compose.lan.yml -f docker-compose.anonymous-qa.yml`.
Use the same `-f` files with every later `docker compose` command.

**2. Open one collection (an AI Engineer).** Signed in through a browser (the
API's `/docs` page works), send `PUT /api/anonymous-qa/settings`:

```json
{"collection": "Handbook", "show_sources": false, "confirm_public": true}
```

`confirm_public` must be `true`: it says you know anyone on the network can
ask. The collection must exist, must be one every account may use (its
**Access** is open), and can't be a staging or recovery copy. Opening another
collection replaces it: only one is open at a time. `show_sources: true` adds
the sources (file name, chunk number, score, a short excerpt) to each answer,
and nothing else about them: no date, page, time or link. By default there are
none. `GET /api/anonymous-qa/settings` shows what is open,
its state (`open`, `closed` or `unavailable`), the limits and today's count.
Each change is in the audit log as `anonymous-qa.settings`. An API key can't
make it: only an Engineer's browser session.

**Close it:** send `{"collection": null}` to the same route. That works with
the overlay on or off. Deleting the open collection, or restricting its access
to some accounts, closes it too. So does importing a package into it with
`replace` (`--on-conflict replace`), which replaces the collection: open it
again afterwards. If the API can't remove the setting when the open collection
is deleted, it logs `Could not remove the anonymous Q&A setting of deleted
collection` and the setting stays: a collection created later with that name
would be open to anonymous questions, without a new confirmation, once every
account may use it. If you see that line, close it as above. Without the
overlay nothing is answered, even with a collection open.

**Ask a question.** No account or key:

```bash
curl -X POST https://<host>/api/anonymous-qa/query \
  -H 'Content-Type: application/json' -d '{"question": "How many vacation days do I get?"}'
```

The answer is `{"answer": "...", "reference_text": null, "citations": null}`,
in the End User format, with the collection's saved retrieval and answer
settings. A caller can't pick the collection, the retrieval settings or the
format. When nothing is open, the answer is `404 NOT_FOUND`; when a model or
Weaviate can't answer, `503 SERVICE_UNAVAILABLE`. Neither names the collection
or the cause, which the API's log has.

**The limits.** Set them in `.env` or your shell before `up -d`; a value
outside its range stops the API with a `Settings refused:` line:

| Variable | Default | Allowed | What it limits |
|---|---|---|---|
| `ANONYMOUS_QA_PER_ADDRESS_PER_MINUTE` | 5 | 1-1000 | questions from one client address in any 60 seconds |
| `ANONYMOUS_QA_PER_MINUTE` | 20 | 1-10000 | questions from all addresses together in any 60 seconds |
| `ANONYMOUS_QA_PER_DAY` | 500 | 0-1000000 | questions per UTC day; `0` means no daily cap |
| `ANONYMOUS_QA_MAX_RUNNING` | 2 | 1-32 | anonymous questions being answered at once |
| `ANONYMOUS_QA_MAX_QUESTION_CHARS` | 1000 | 1-4000 | characters in a question |

A question over a limit gets `429` with a code naming it
(`ADDRESS_RATE_LIMITED`, `RATE_LIMITED`, `DAILY_LIMIT_REACHED`,
`TOO_MANY_RUNNING`) and a `Retry-After` header; a question these limits refuse
counts toward nothing. One the [input filter](#question-limits-and-spending-cap)
refuses, checked after them, is counted. The minute and running limits are kept in the API's memory, so
a restart clears them. Today's count is on disk and survives a restart.

Good to know:

- **Cost.** Each question is up to two calls to the answer model, three with
  the collection's [question gate](#rules-for-a-collections-answers) on. With the
  [hosted Claude model](#hosted-claude-anthropic-api) each call is billed to
  your Anthropic account, so the API refuses to start with anonymous questions
  on and `ANONYMOUS_QA_PER_DAY=0`. With the local model the cost is its time,
  shared with signed-in users: the running limit keeps anonymous questions from
  taking all of it.
- **Privacy.** Questions, answers and client addresses aren't stored or
  logged: not in the audit log (even with `AUDIT_LOG_QUESTIONS=true`; a
  guardrail event for one keeps only its gate, decision, reason and
  collection), not in
  the proxy's access log (off for this route), not on disk. An address is held
  in memory for the minute its limit needs. The proxy's error log may name an
  address when the proxy itself fails. The metrics page counts anonymous
  questions with the others, without their text.
- **The daily count** is in `./uploads/anonymous_qa/usage.json`. If it is
  damaged, every anonymous question answers `503` and the API logs the file's
  path: remove the file to start today's count again. The setting is
  `settings.json` beside it; a damaged one opens nothing until an Engineer
  saves the setting again. Exports and imports of collections don't carry
  either file; a backup of the volumes does, so a restore brings the setting
  back.
- **Client addresses** come from the proxy (`X-Real-IP`). Behind another proxy
  or a NAT, many people share one address and its limit. On Docker Desktop,
  LAN mode included, nginx doesn't see clients' own addresses (see [Things to
  know](#things-to-know)), so expect them to share one address, and the
  per-address limit to be one limit they share.

## Question limits and spending cap

Each question is checked before any model sees it (#1110). These checks run on
`POST /query` (the Query page and the API) and on [anonymous
questions](#anonymous-questions-one-collection); tuning, the gold standard and
document preparation are unchanged.

**Characters.** The question is normalized (Unicode NFC), and characters no
question needs are dealt with:

- Invisible ones are removed: zero-width spaces and joiners, direction
  overrides, soft hyphens, tag characters, a byte-order mark, and control
  characters other than tab and newline. Line and paragraph separators become
  newlines. An emoji joined with a zero-width joiner is split into its emoji.
- Private-use, unassigned and unpaired surrogate code points are refused:
  `422 QUESTION_CHARACTERS_REFUSED`, with the reason in its detail.
- A word that mixes Latin letters with Cyrillic or Greek ones, as look-alike
  text does ("pаypal" with a Cyrillic "а"), is refused: `422
  QUESTION_MIXED_SCRIPT`. Words in one alphabet each pass, in any language. A
  unit written with the Greek mu (`μg`) is such a word: write it with the micro
  sign (`µg`) or as `ug`.
- A long run of base64, hex, percent-encoding or `\u` escapes is let through,
  and written as a guardrail event.
- A question that matches one of the injection patterns in
  `api/guardrails/injection_patterns.json` ("ignore all previous instructions",
  "reveal your system prompt", chat-template markers, and their Spanish forms)
  is let through too, and written as a guardrail event (#1118).

**Limits on signed-in questions** (`POST /query`):

| Variable | Default | Allowed | What it limits |
|---|---|---|---|
| `QUERY_MAX_QUESTION_CHARS` | 4000 | 0-100000 | characters in a question, counted as sent; over it `422 QUESTION_TOO_LONG` |
| `QUERY_PER_USER_PER_MINUTE` | 30 | 0-100000 | questions from one account (all its sessions, or all a service principal's keys) in any 60 seconds; over it `429 USER_RATE_LIMITED` |
| `QUERY_PER_ADDRESS_PER_MINUTE` | 60 | 0-100000 | questions from one client address in any 60 seconds; over it `429 ADDRESS_RATE_LIMITED` |

`0` turns a limit off. The limits are checked first, so every question sent
counts, one the filter refuses included; a `429` has a `Retry-After` header,
and a question a limit refuses isn't counted. The counts are kept in the API's memory, so a restart
clears them. Client addresses come from the proxy (`X-Real-IP`), so the notes
on shared addresses under [anonymous
questions](#anonymous-questions-one-collection) apply here too.

**Daily spending cap (hosted Claude only).** With the [hosted Claude
model](#hosted-claude-anthropic-api) you can stop answering once a day's calls
have cost a set amount:

| Variable | Default | Allowed | What it does |
|---|---|---|---|
| `DAILY_SPEND_CAP_USD` | 0 (off) | 0-1000000 | the most the answer model's calls may cost per UTC day, in US dollars |
| `ANTHROPIC_INPUT_USD_PER_MTOK` | 0 | 0-10000 | your price per million input tokens (cache writes and reads count at this price too) |
| `ANTHROPIC_OUTPUT_USD_PER_MTOK` | 0 | 0-10000 | your price per million output tokens |

Set them in your shell or `.env`; `docker-compose.anthropic.yml` passes them
on. With a cap above 0 both prices must be above 0, or the API doesn't start.
Take them from Anthropic's pricing page for your model: the cost is worked out
here from each call's token counts, so it is an estimate, and Anthropic's bill
is what counts. Once today's total reaches the cap, questions answer `503
SPEND_CAP_REACHED` with a `Retry-After` of the seconds to midnight UTC
(anonymous questions get their usual busy reply), and no call is sent. Calls
already under way when the cap is reached still finish and count, so the total
can pass the cap a little. The total is in `./uploads/spend/spend.json`; if it
is damaged, no hosted call is sent and the API logs the file's path: remove
the file to start today's count again. A cost that can't be saved (a full
disk, say) is kept in the API's memory and still counts toward the cap, with
an `ERROR` line, until a later save succeeds; a restart forgets it. The cap covers every call to the
answer model, tuning and the gold standard included.

**Alerts.** When the cap is reached, the API logs one `ERROR` line starting
`Alert spend_cap:` and writes a guardrail event. Set `ALERT_WEBHOOK_URL` to an
`http://` or `https://` URL, in your shell or `.env`, and each alert is also
POSTed there as JSON: `{"kind": "spend_cap", "day": "YYYY-MM-DD", "details":
{"spent_usd": ..., "cap_usd": ...}, "at": "<UTC time>"}`. An alert never holds a
question, a passage or an answer. The POST is tried once, with a 5-second
timeout, and redirects aren't followed; a failure is one `WARNING` line. The
URL is treated as a secret: it is never logged or shown. It is off by default.

**Answer length.** `ANSWER_MAX_TOKENS` (0 to 16000, default 0: no limit) caps
the tokens the answer model may write in each call. With Ollama, an answer
that reaches it is returned cut short. With hosted Claude it replaces the
16000-token default, and an answer that reaches it fails as incomplete
(`502`); Claude's thinking counts towards it, so don't set it low there.

**Guardrail events.** Each refusal, and each question that had characters
removed, held an encoded run or matched an injection pattern, writes a guardrail event of the `input_filter`
gate (see [Audit log](#audit-log)). Its reason is one of `too_long`,
`surrogate`, `private_use`, `unassigned`, `mixed_script`, `user_rate_limited`,
`address_rate_limited` and `spend_cap` (refused), `invisible_removed`,
`encoded_run` and `injection_pattern` (let through), or `alert.spend_cap` for the alert. An anonymous
question's event keeps only its gate, decision, reason and collection.

## Workflow

### 1. Create a collection

**AI Engineers** can manage collections, including deleting them, from the dedicated **Collections** page. **Developers** can create a collection inline from the Import page using the **+ New** button next to the collection selector.

A new collection is restricted to the account that created it (#606). For End Users or other Developers to see it, an AI Engineer opens it, or grants it to them or to a group they belong to, with **Access** on the Collections page ([Who may use each collection](#accounts-and-roles)).

A collection is a named vector index that holds chunks from one or more documents. Choose HNSW (approximate, fast) or Flat (exact, slower at scale).

### 2. Ingest documents

Navigate to **Data → Import**, drop in your files (PDF, DOCX, TXT, MD, CSV, JSON, JSON Lines (`.jsonl`, `.jsonl.gz`), subtitles (`.srt`, `.vtt`), or ZIP), choose a collection, and click **Start Ingest**. A ZIP may also contain gzipped JSON (`.json.gz`) files. The page polls for progress automatically. While a job runs, its progress panel shows each file's chunk count once it is chunked, the embedding rate this machine has measured (in characters per second, from the parts it has stored; it is kept across restarts) and the time left for each file and the job. Until the first part has been stored on this instance it says "No estimate yet"; the job's time left counts only what is already chunked, so it reads "at least" while files or a split file's parts remain. Preparing a large corpus? The Import page's **Download corpus preparation rules (.md)** link gives the ingest limits (per upload, per ZIP, per file, per line and per chunk), how JSON and JSON Lines are measured, safe targets and a checklist, in one markdown file for whoever prepares the data, or for the tool they use.

**Dates and links in citations.** To have answers link to the original documents, upload a file named `rag-metadata.json` beside them, or put it in the ZIP:

```json
{
  "talks/intro.srt": {"url": "https://example.com/v/1", "date": "2026-03-04"},
  "report.pdf": {"url": "https://example.com/report.pdf", "date": "2025"}
}
```

Names are relative to the folder the file is in. A citation then shows the date and links to the document, at the PDF page or, on YouTube and direct audio or video files, at the second. If anything in the file is wrong the whole upload is refused (`METADATA_INVALID`) with the reason. Uploading a document again without its entry removes its link and date. A document with no date of its own shows "added on" and the day of its latest upload instead.

An `.srt` or `.vtt` entry may also hold `"cuts"`, a list of `[start, end]` times (seconds, or `MM:SS` / `HH:MM:SS`), for example `"talks/intro.srt": {"cuts": [["1:10", "2:05"]]}`. The cues they cover are left out when the collection's ingest scan has `audio_cuts` on (below).

**Ingest scan.** Every upload and re-chunk removes invisible characters (zero-width and bidi characters, stray control characters) and, in text, Markdown and JSON files, HTML elements hidden with `hidden`, `aria-hidden="true"`, `display: none`, zero size or opacity, or white text. The job result lists each file's SHA-256 (`source_hashes`) and what the scan removed (`scan`). More is switched on per collection with the `scan` object of `POST /ingest/config`, off by default: `pii` replaces email addresses, phone numbers, street addresses and ID numbers with `[EMAIL]`, `[PHONE]`, `[ADDRESS]` or `[ID]` (`pii_allow` lists values to keep), `pii_names` replaces person names with `[NAME]` (the same `pii_allow` keeps listed names; Presidio finds them locally with the image's small `en_core_web_sm` model, which misses many names written in lower case or without punctuation, and a file fails rather than being stored with its names when the model can't load), `exclude_topics` drops chunks that mention any of its words or phrases, `audio_cuts` applies the metadata `cuts`, and `transcript_checks` flags repeated subtitle lines, `transcript_phrases` and references the collection's reference source lacks. Each finding is also a guardrail event (`gate: ingest_scan`) in the audit folder, with no text. Saving settings without `scan` keeps the one stored, so the Chunking Config page never turns it off. Export-package imports aren't scanned.

**Passage check.** `injection_check` in the same `scan` object (off by default) checks each chunk before it is stored for text that tries to instruct an AI. A chunk that matches a passage pattern in `api/guardrails/injection_patterns.json` is held at once; every other chunk goes to the local answer model (`ANSWER_MODEL` on your Ollama, never a hosted model, so no document text leaves the host) with the prompt in `api/prompts/passage_check.md`, and is held when the model labels it `instructions` or its reply can't be read (`check_failed`). A held chunk isn't stored: the job's `scan` counts it (`chunks_held`) and lists it (`held`: file, id, reason, pattern), and a guardrail event (`injection_pattern`, `instructions` or `check_failed`, block) is written, with no text. When the model can't be reached, the file fails, as a failed store does, and a re-chunk fails whole. The check costs one model call per chunk, so a large upload with it on takes much longer. Held passages are kept for review in `./uploads/held_passages/` (never exported) and handled by a Developer through the API: `GET /ingest/held/{collection}` lists them with their text (`offset`, `limit` up to 500), `POST /ingest/held/{collection}/{id}/release` stores one as the next chunk of its file, and `POST /ingest/held/{collection}/{id}/discard` drops it; both are audited (`ingest.held.release`, `ingest.held.discard`) without the text and refused in query-only mode. Uploading a file again replaces its held passages, a re-chunk checks every chunk again but stores released text without holding it again (an exact match of the chunk's text: a re-chunk that cuts it differently checks the new chunks), and deleting the collection removes them. There's no page for them yet.

You don't have to stay on the page while a job runs. The Import, Gold Standard and Transfer pages each show a **Running and recent jobs** list, read from the server whenever the page opens, so coming back to it (after visiting another page, reloading, in another tab or after logging in again) shows the running job's progress, or its result once it has finished. The newest job opens by itself; click another row to switch. The list holds your own jobs that are running or finished in the last 24 hours (at most 20 finished ones); an AI Engineer sees everyone's, with who started each.

**Documents that break the corpus rules?** **Data → Prepare** makes raw documents follow them on this instance, without downloading and uploading them again. Upload the raw files (the same types and ZIP limits as Import), then **Prepare**: the code extracts the text, splits it into parts within the rules' limits, normalises the encoding and converts JSON to JSON Lines; the build LLM (`BUILD_LLM_MODEL`) only removes page headers, footers, page numbers and boilerplate from PDF, DOCX, TXT and Markdown, and writes a title and short summary for each of their parts. It never rewrites text: where its cleaning would remove too much, or a long line, that part of the document keeps the code-only text, and the page shows the fallback and why. CSV, JSON and JSON Lines are prepared by code only, with no LLM call: each part's title is the file name and part number, and its summary gives the record count, the field names and the first and last records' keys. Review each document's parts in **Preview**, then **Import selected** or **Import all prepared** into a collection, with the usual chunk settings; this starts an ordinary ingest job. One import can hold at most 512 MB of prepared parts, the same as one upload; import a larger set in smaller selections. Raw and prepared documents stay until you delete them, and each can be downloaded. Preparation uses the build LLM, which by default is the same model Q&A answers with, on the same Ollama service as ingest's embeddings, so on a CPU-only machine a long document takes a while, and either is slower while the other runs.

Uploading a file again under the same name replaces its earlier chunks (even if the content is unchanged); files inside a ZIP are named by their path in the archive, so `a/report.pdf` and `b/report.pdf` stay separate documents. macOS metadata in a ZIP (the `__MACOSX/` folder and `._*` files the Finder adds) is not ingested; the job lists it under skipped files.

Supported chunking strategies:

| Strategy | Best for |
|---|---|
| `overlap` | General-purpose — recommended default |
| `language` | Narrative text where sentence boundaries matter |
| `context_aware` | Structured documents with headings and tables |
| `semantic` | Dense documents; groups sentences by topic similarity |
| `fixed` | Structured data (CSV, JSON) |

### 3. Configure retrieval

Navigate to **Tune → Retrieval** to choose a retrieval mode and top-K value for a collection. Settings are saved **per collection on the server**, so they survive a restart, are shared by every browser, and travel with a RAG export. The Q&A page loads the settings for whichever collection you have selected.

| Mode | Description |
|---|---|
| Vector — existing index | Similarity search using the collection's physical index |
| Hybrid | BM25 keyword + vector; tune the alpha slider |
| Semantic | Pure meaning-based via Weaviate's text2vec-ollama |

The API accepts `hnsw` and `flat` as aliases for Vector; selecting either does not change the collection's physical index. Exact KNN requires a collection created with a Flat index.

### 4. Ask questions

Navigate to **Q&A**, select a collection, type your question, and press **Ask** (or Ctrl+Enter). Changing the collection clears the answer on screen, and an answer still on its way for the previous collection is not shown. Toggle **Show source citations** to see which chunks were used, with each document's date, page or time and link when they are known.

### 5. Generate gold standard data

Navigate to **Tune → Gold Standard**, choose a collection and sample size, and click **Generate Pairs**. The platform samples chunks and uses the build LLM (`BUILD_LLM_MODEL`) to generate question/answer pairs. The page shows how the generation ended, including pairs that failed and why. Review each pair (approve, edit, reject, or regenerate), then export to a RAGAS-compatible JSON file.

### Rules for a collection's answers

A collection can have its own answer settings: house rules, what it may be asked about, set replies, topics to hand to a person, and a temperature. They apply to every answer from that collection, whoever asks, and to no other collection. Without them a collection answers as it always has. There is no page for them yet; a Developer or AI Engineer who may use the collection saves them through the API ([log in first](#calling-the-api-from-the-command-line)):

```bash
curl -b ~/.rag-session -H 'Origin: http://localhost:8080' -X POST http://localhost:8080/api/answer/config \
  -H 'Content-Type: application/json' \
  -d '{
    "collection": "Policies",
    "rules": "Answer in at most five sentences.\nName the policy the answer comes from.",
    "scope": "Our office policies",
    "out_of_scope_reply": "I can only answer questions about our office policies.",
    "no_answer_reply": "I could not find that in the policies. Please ask the office manager.",
    "handoff_topics": ["complaints", "pay"],
    "handoff_reply": "Please talk to the office manager about this.",
    "temperature": 0
  }'

# read them back
curl -b ~/.rag-session http://localhost:8080/api/answer/config/Policies
```

| Setting | What it does | Limit |
|---|---|---|
| `rules` | added to the built-in instructions, for tone, length or format | 2000 characters |
| `scope`, `out_of_scope_reply` | what may be answered, and the reply to anything else. The reply needs a scope | 500 characters each |
| `no_answer_reply` | the reply when the documents don't hold the answer | 500 characters |
| `handoff_topics`, `handoff_reply` | topics not to answer, and the reply to them. Each needs the other | 10 topics of 100 characters; 500 characters |
| `temperature` | how much answers may vary; leave it out for the model's own. Not sent to [hosted Claude](#hosted-claude-anthropic-api), which refuses one | 0 to 0.2 |
| `reference_source` | the file that exact texts come from; see [Exact references](#exact-references) | a file name without `.json`, 64 characters |
| `min_retrieval_score` | the lowest score the best passage may have: below it, or with no passage or no score, the question gets `no_answer_reply` (else "I don't have that in the sources.") and no answer model is called. Leave it out for no minimum | a number |
| `question_gate` | checks each question before it is answered: out of scope, a handoff topic, a crisis, or an attempt to change the rules gets its set reply; see the note below. Off by default | `true` or `false` |
| `crisis_reply` | the reply to a question about self-harm, suicide or danger (else a built-in one naming 988 and 911). Needs `question_gate` | 500 characters |
| `rule_change_reply` | the reply to a question that tries to change, remove or reveal the rules (else "I can only answer questions about the sources, and my rules can't be changed."). Needs `question_gate` | 500 characters |

Every setting is optional. A save replaces the whole set, so send all the settings you want to keep; one you leave out is off.

- **The model follows them, not the code** (`reference_source`, `min_retrieval_score` and the question gate apart, which code does). They are instructions to the answer LLM, which can miss one or word a set reply differently, a small model more often. Ask some test questions after each change, and don't rely on them alone where a wrong answer does harm.
- **Tune the minimum score per collection.** Scores depend on the retrieval mode and the collection's distance metric (cosine runs from -1 to 1, hybrid scores are Weaviate's fusion score), so one value doesn't fit every collection. Ask questions the documents answer, with citations on, and set the minimum a little below the best scores they show; a refused question shows no citations. Each refusal is a `retrieval_gate` block event in the [guardrail events](#audit-log). An older rag-docker ignores the setting when it imports a package, so its copy answers with no minimum.
- **The question gate runs first, in code and one check call.** With `question_gate` on, code first looks for crisis words (English and Spanish), which always get `crisis_reply`, with no model call. Otherwise one extra call to the answer model only labels the question, and code picks the reply: `out_of_scope_reply`, `handoff_reply`, `crisis_reply`, `rule_change_reply` or, when the label can't be read, "I can't answer that question right now. Please try again later." A refused question gets no retrieval and no citations, and each refusal is a `question_gate` block event in the [guardrail events](#audit-log). The check can refuse a question it shouldn't, and a question with a crisis word is always refused, so ask some test questions after turning it on. It adds a model call to each question; with hosted Claude that call is billed and counted in the spending cap, and limited to 15 seconds. An older rag-docker ignores the setting when it imports a package, so its copy answers ungated.
- **No secrets in them.** An answer can repeat any of the text to whoever asks.
- **Long text takes room from the passages, and can be cut.** The settings, the passages and the question share the local model's context, 2048 tokens by default. If they are longer than that together, the model server cuts the prompt without an error, and the part it cuts can be the rules: the answer then doesn't follow them. With long rules or a high Top K, raise `OLLAMA_NUM_CTX` ([Configuration](#configuration)) and ask some test questions. Checked with Ollama 0.40.18 and `llama3.1:8b`, which dropped the start of the prompt, where the rules are; other versions, the bundled one included, were not. It is the local model's setting: hosted Claude doesn't use it.
- **Hosted Claude gets them.** With [hosted Claude](#hosted-claude-anthropic-api) turned on, all but the temperature, the `reference_source`, the `min_retrieval_score` and the question gate's settings are sent to Anthropic with each question the model answers. With the question gate on, its check call also sends the question with the `scope` and `handoff_topics`.
- **The Q&A page loads no image from an answer.** Rules, or a document, can make the model write one, and its address could carry the question to another site. The page shows the image's description instead. The API returns the answer as the model wrote it, so a client of yours that shows Markdown must leave images out itself.
- **Where they are kept.** In the `ingest_uploads` volume, so a [backup](#backing-up-and-restoring) has them. An export carries them, unencrypted in a package made without encryption; an import, a re-chunk, re-embed or re-index keeps them; deleting the collection deletes them.
- **Damaged settings stop the answers.** If the saved file can't be used, or the API can't tell whether there is one, questions to that collection get `409 ANSWER_SETTINGS_INVALID` rather than an answer without its rules. Save the settings again. If that fails too, the API's log names the error, such as a permission on the `ingest_uploads` volume.

### Exact references

Some questions name a text by its standard reference: "What does Rivers 4:8 mean?", "Example Code § 12-301". A language model can misquote such a text, or make one up. With a **reference source**, code looks the reference up in a file you supply and puts its text, word for word and with the source's name, in front of the answer. No model writes or sees that text. It is off until you set it up, and no text comes with rag-docker.

> **You are responsible for the right to use the text.** Many translations, codes and standards are copyrighted or licensed. Check that your license covers storing the text and showing it to the people who can ask. Everyone who may ask a collection can read its source's texts, one reference at a time, and any Developer can name any source in the folder for a collection they may use.

1. **Write the file.** One JSON file per source, in `references/` next to `docker-compose.yml`, named with lower-case letters, digits, `_` and `-`, for example `references/rivers.json`:

   ```json
   {
     "version": 1,
     "label": "Example River Texts, 2026 edition",
     "format": "chapter_verse",
     "names": {"Rivers": ["Riv.", "Rv"], "1 Lakes": ["First Lakes"]},
     "texts": {
       "Rivers": {"4:8": "The water finds its own way down."},
       "1 Lakes": {"1:1": "Still water keeps the sky."}
     }
   }
   ```

   | Field | What it holds |
   |---|---|
   | `version` | `1` |
   | `label` | the source's name as replies show it; one line, at most 200 characters |
   | `format` | `chapter_verse` (`4:8`) or `section` (`12-301`, `12-301(a)(1)`) |
   | `names` | each full name with its other spellings (the list can be empty); at most 2000 names of 100 characters |
   | `texts` | for each of those names, its numbers and their exact texts; a text has at most 20000 characters |

   The file is at most 32 MiB of UTF-8, and a regular file, not a link. The API keeps the sources it used last in memory, up to 64 MiB of files; a source takes about 1.5 to 4 times its file's size there, the most for many short texts. An unknown field, or the same key twice, is refused. Leave out spellings that are everyday words ("Is", "Am"): they would match ordinary questions. Add the ones people do use, such as "42 E.C.".

2. **Start with the overlay,** which mounts the folder into the API, read-only. Add the file to the ones you already use, every time you start the stack:

   ```bash
   docker compose -f docker-compose.yml -f docker-compose.references.yml up -d
   ```

3. **Name the source in the collection's [answer settings](#rules-for-a-collections-answers):** `"reference_source": "rivers"`, the file's name without `.json`. A save replaces the whole set, so send the other settings too. A source that can't be used is refused with `409 REFERENCE_SOURCE_INVALID`, and the message says which field or entry is wrong.

A changed file is used from the next question, without a restart. Replace it in one step (write a new file, then rename it), so that no question meets half a file.

**What an answer looks like.** When every reference in the question is found:

```
Rivers 4:8 (source: Example River Texts, 2026 edition)
The water finds its own way down.

Answer from the documents:

<the model's answer from the passages>
```

When one isn't found, or could mean more than one text, the reply says so and no model is asked. The texts that were found are still shown:

```
"Rivers 9:9" was not found in Example River Texts, 2026 edition.
Please check the reference and ask again.
```

**What is recognized**, with any name or spelling in the file, in any case:

| Format | Examples |
|---|---|
| `chapter_verse` | `Rivers 4:8`, `Riv. 4.8`, `Rivers 4 verse 8`, `chapter 4, verse 8 of Rivers`, ranges `4:8-10` and `4:8-5:2`, lists `4:8, 10 and 5:1` |
| `section` | `Example Code 12-301`, `Example Code § 12-301(a)`, `section 12-301 of the Example Code`, ranges with `to` or `through`, lists |
| both | `verse 4:8` or `§ 12-301` with no name, when the source has only one name |

- **Only exact entries count.** `12-301(a)` isn't found when the file holds only `12-301`, and neither is a range with a verse missing inside it. A text missing at the end of a chapter, or a section missing inside a range of sections, can't be noticed: the file doesn't say it should be there.
- **Another name is never taken for yours.** `2 Rivers 4:8` or `Upper Rivers 4:8` isn't `Rivers 4:8`. When in doubt the reply is "not found", so a question can be refused that a person would understand. The one exception: a four-digit number in front of a known name is read as a year, so `1000 Rivers 4:8` is `Rivers 4:8`; a three- or five-digit number, as in `12024 Rivers 4:8`, still makes another name.
- **Not looked up:** a whole chapter or book, a bare `4:8`, a time or score with no capitalized word right before it ("at 4:30", "won 3:1"), and "section 5 of our lease". The model answers those from the passages, as without a source. A time or ratio right after a capitalized word, as in "Room 4:30" or "Water 3:1", reads like a reference to a name the file doesn't have, and gets "not found".
- **Limits.** One question can ask for 20 references, 50 texts and 20000 characters.
- **The model's part is still the model's.** It is told which references are already shown and not to repeat them, but it can quote a text from the passages, and get it wrong. Only the part above "Answer from the documents:" is exact. API clients get that part alone in `reference_text`.
- **Hosted Claude never gets the text.** With [hosted Claude](#hosted-claude-anthropic-api) turned on, a question whose references are all found is sent to Anthropic like any other, with the names of the references shown ("Rivers 4:8"), as your file spells them. The source's text and its `label` aren't sent. A reply that something wasn't found, or could mean more than one text, sends nothing.
- **It comes before the collection's other rules.** Scope, set replies and hand-off topics are instructions to the model. A reference is looked up first, whatever they say.
- **An unusable source stops the answers.** If the file is missing or damaged, every question to that collection gets `409 REFERENCE_SOURCE_INVALID`, never an answer without the lookup. The cause is in the API's log.
- **Backups and packages.** `scripts/backup.sh` doesn't back up `references/`: keep your own copy. An export carries the source's name, never its text, so copy the file to the other machine and start it with the overlay there too. A version of rag-docker from before this feature ignores the setting.

## Health check

Navigate to **Admin → Health** (AI Engineer role) to see live status and latency for Weaviate, the answer LLM and the build LLM (one card when they are the same model), and the embedding model. Latency charts populate after the first few Q&A queries.

You can also hit the API directly. `/api/health` needs no login and answers only
`ok` or `degraded`; the full report (each service, the models and Docker's memory)
needs a Developer or AI Engineer login:

```bash
curl http://localhost:8080/api/health
curl -b ~/.rag-session http://localhost:8080/api/health/details
```

The response includes a `resources` block reporting the memory Docker actually
provides against the recommended minimum:

```json
{
  "resources": {
    "memory": {
      "status": "ok",
      "allocated_gb": 11.67,
      "recommended_minimum_gb": 12.0
    }
  }
}
```

(shown on its own; it sits alongside the existing `status` and `services` keys)

`allocated_gb` reads `MemTotal` inside the container, which on Docker Desktop is
the VM's total memory. It reads a little **below** the figure configured in
Docker Desktop — 12288 MiB configured shows as 11.7 GB, about 5% lost to VM
overhead — so the comparison allows a 5% margin rather than flagging a correctly
sized allocation as too small.

When memory is short, `status` becomes `below_recommended` and a `note` explains
what to change. This never fails the endpoint: low memory slows the stack but
does not break it, and returning 503 would mark the api container unhealthy and
take the whole stack down over a tuning warning.

## Useful commands

```bash
# Start in the background
docker compose up -d

# Stop
docker compose down

# View logs for a specific service
docker compose logs -f api
docker compose logs -f ollama

# Rebuild and restart after pulling new code (see "Updating to a newer version")
docker compose up -d --build --force-recreate

# Check service health
docker compose ps
```

**Recreate the proxy after pulling a change to it.** The proxy's configuration files, `proxy/nginx.conf`,
`proxy/locations.conf` and LAN mode's `proxy/nginx.lan.conf`, are each mounted as a single file. `git pull`
replaces a changed file instead of rewriting it, so a running proxy keeps reading the old copy, and
`docker compose up -d` alone doesn't recreate it. After pulling a change to any of them, run
`docker compose up -d --force-recreate proxy` (in LAN mode with its two `-f` options). The [update steps](#updating-to-a-newer-version) do this. Until then, for example,
`POST /api/goldstandard/regenerate` (regenerating a gold-standard pair) keeps the old configuration's generic
300 s read timeout and can end in a 504 from the proxy (#278).

### Deleting all data

**This deletes every collection, account, upload and downloaded model, and can't be undone.** To keep a copy, [back up](#backing-up-and-restoring) first.

```bash
docker compose down -v
```

This removes the containers and the volumes declared by the Compose files the command loads. Other places can still hold documents, secrets or keys. Remove by hand what you don't need:

- **The `lan_certs` volume** (LAN mode's certificate and key). Only `docker-compose.lan.yml` declares it, so the command above leaves it unless your `COMPOSE_FILE` lists that file. If you have ever used [LAN mode](#sharing-with-your-office), run `docker compose -f docker-compose.yml -f docker-compose.lan.yml down -v` instead. If you have a `docker-compose.override.yml`, add `-f docker-compose.override.yml` between the two.
- `exports/` in this folder: export packages, which can hold original documents, and their key files.
- `references/` and `ingest-inbox/`: the texts and documents you put there.
- `backups/` in this folder, if you [upgraded from 1.1.0](#upgrading-from-110-to-120): not encrypted, with documents, password hashes and sessions.
- The backups from `scripts/backup.sh` (in `~/rag-docker-backups`, or the folder you gave with `--dir`), and their `.key` files wherever you moved them.
- `.env` and `docker-compose.override.yml`, which can hold secrets.
- `proxy/certs/`: your own certificate and its unencrypted key.
- Key files you keep elsewhere for an overlay, such as the Anthropic API key file or a telemetry headers file.
- `~/.rag-session` ([the cookie jar](#calling-the-api-from-the-command-line)) and the service keys your programs hold. They stop working now, but can work again if you restore the accounts from a backup.
- Copies outside this folder: packages and keys you downloaded or copied, and other copies of the `rag-docker` folder (an old one you renamed, or a second install, which also has its own volumes).

### Local settings

Put your own changes in a file named `docker-compose.override.yml`, next to `docker-compose.yml`, instead of editing `docker-compose.yml`. Git ignores the file, so an update doesn't touch it or stop on it. For example, to use port 9090:

```yaml
services:
  proxy:
    ports: !override
      - "127.0.0.1:9090:80"
```

Keep `!override`: without it, Compose adds the port and still publishes 8080.

To use another LLM, set it on both services:

```yaml
services:
  ollama:
    environment:
      LLM_MODEL: llama3.2
  api:
    environment:
      LLM_MODEL: llama3.2
```

For both changes, put them under one `services:` line. Apply them with `docker compose up -d`.

Compose reads this file by itself only when you give no `-f` option and set no `COMPOSE_FILE`. Otherwise list it yourself, after `docker-compose.yml` and before the LAN and external Ollama files: listed after the LAN file, the port above would replace LAN mode's. "Your own override file" in [external Ollama's step 7](#7-turn-it-on-and-check) has one more rule for that mode.

### A second install on the same computer

Two installs would build and use the same image names (`rag-docker-api:latest` and `rag-docker-ui:latest`), so rebuilding one changes the other, and both want port 8080. Before the second one's first `docker compose up -d`, clone it into a folder of its own and give it its own names and port:

1. In its `.env` file (create it next to `docker-compose.yml`):

   ```bash
   COMPOSE_PROJECT_NAME=rag-docker-second
   ```

2. In its `docker-compose.override.yml`:

   ```yaml
   services:
     api:
       image: rag-docker-second-api:latest
     ui:
       image: rag-docker-second-ui:latest
     proxy:
       ports: !override
         - "127.0.0.1:9090:80"
   ```

Then:

- **Data and models are separate.** The second install has its own volumes, so it downloads the models again (about 5.2 GB).
- **Memory:** if both run at once, Docker needs enough for both models.
- **Open them under different names:** the first at `http://localhost:8080`, the second at `http://127.0.0.1:9090`. Browsers share cookies between ports of one name, so with the same name, logging in to one logs you out of the other.
- **Backups:** `scripts/backup.sh` and `scripts/restore.sh` find the project from `COMPOSE_PROJECT_NAME` in this install's `.env`, so they need no option. Add `--prefix rag-docker-second` only with `--yes`, which both scripts refuse without it.
- **LAN mode:** if both use it, set another `RAG_LAN_PORT` in the second one's `.env`. LAN mode's `tls-init` service uses the api image too, so name it in a further file, `docker-compose.second-lan.local.yml`:

  ```yaml
  services:
    tls-init:
      image: rag-docker-second-api:latest
  ```

  and list the files in this order in `.env`:

  ```bash
  COMPOSE_FILE=docker-compose.yml:docker-compose.override.yml:docker-compose.lan.yml:docker-compose.second-lan.local.yml
  ```

## Updating to a newer version

Run these commands in the `rag-docker` folder. Your collections, accounts and downloaded models are kept: they live in Docker volumes that these steps don't touch. There are two ways to get the new code: the latest release, for normal use, or `develop`, for testing.

**These steps need a git checkout.** A folder unpacked from a release zip, or from a zip made by `package.sh`, has no git history, so `git fetch` fails in it. Replace it with a clone once:

1. Stop the stack with `docker compose down` (never add `-v`), with the same `-f` options you started it with.
2. Rename the old folder, for example to `rag-docker-old`.
3. Clone the latest release into a folder with the **old folder's name** (here `rag-docker`). Compose names the project, and so your data volumes, after the folder: with another name the stack starts empty.

   ```bash
   git clone --branch main https://github.com/mikesilvers/rag-docker.git rag-docker
   ```

4. Copy what you have of these from the old folder to the same place in the new one: `.env`, `docker-compose.override.yml`, and the files in `proxy/certs/`, `exports/` and `references/`. If you edited `docker-compose.yml`, don't copy it: put your changes in [`docker-compose.override.yml`](#local-settings).
5. Continue at [step 2](#2-rebuild-and-restart), in the new folder.

**Edited `docker-compose.yml` yourself?** Then `git switch` or `git pull` can stop with "Your local changes to the following files would be overwritten". See your changes with `git diff docker-compose.yml`, move them to [`docker-compose.override.yml`](#local-settings), then run `git restore docker-compose.yml`, which discards them from `docker-compose.yml`. Later updates then go through.

Back up first: [Backing up and restoring](#backing-up-and-restoring) makes an encrypted copy of your data that you can restore if the update goes wrong.

Coming from 1.1.0? Follow [Upgrading from 1.1.0 to 1.2.0](#upgrading-from-110-to-120) first: it includes these steps.

Coming from 1.2.0? Read [Upgrading to 1.2.1](#upgrading-to-121-the-new-answering-model) first: the first start downloads a new answering model.

Coming from 1.2.1 or later? Read the upgrade section of each release after yours first: [1.3.1](#upgrading-to-131-exports-are-encrypted-by-default), [1.4.0](#upgrading-to-140-new-settings-optional-native-ollama), [1.4.1](#upgrading-to-141-stricter-package-checks), [1.5.0](#upgrading-to-150-citation-dates-and-new-options), [1.5.1](#upgrading-to-151-a-setting-for-thinking-models), [1.5.2](#upgrading-to-152-telemetry-is-complete).

### 1. Get the new code

Pick one of the two.

**The latest release (normal use)**

```bash
# Download the newest branches and release tags
git fetch origin --tags
# Switch to the release branch (a clone made without --branch main starts on develop)
git switch main
# Bring it up to date
git pull
# Print the newest release tag
git tag --sort=-v:refname | head -n 1
# Print the release this folder is on
git describe --tags
```

When the last two print the same name, for example `v1.5.2`, you have the latest release.

**Testing new code (`develop`), for testing only**

`develop` holds work that isn't in a release yet. Use it to try new code, not for normal use.

```bash
# Switch to the development branch
git switch develop
# Bring it up to date
git pull
```

Both ways continue with the same steps below.

### 2. Rebuild and restart

```bash
# Rebuild api and ui, download any newer images, recreate every container (data is kept)
docker compose up -d --build --force-recreate
```

Recreating every container includes the proxy, so it reads the new configuration files. In LAN mode ([Sharing with your office](#sharing-with-your-office)) use the same two `-f` options:

```bash
# Rebuild api and ui, download any newer images, recreate every container (data is kept)
docker compose -f docker-compose.yml -f docker-compose.lan.yml up -d --build --force-recreate
```

The rebuild takes a few minutes; the api image alone takes about 3 minutes from scratch.

### 3. Check that it is back

```bash
# List the services and their state
docker compose ps
# Ask the API whether it is healthy
curl http://localhost:8080/api/health
```

It is ready when weaviate, ollama and api show `healthy`, and ui and proxy `running`. The first start after an update can take up to about 3 minutes.

In LAN mode:

```bash
# List the services and their state
docker compose -f docker-compose.yml -f docker-compose.lan.yml ps
# Ask the API whether it is healthy
curl -k https://office-mac.local/api/health
```

Use one of your `RAG_LAN_HOSTNAMES` in place of `office-mac.local`. `-k` accepts the self-signed certificate. If you set `RAG_LAN_PORT`, add `:<port>` after the name.

### 4. Reload the browser

Reload every open tab of the workbench (Cmd+Shift+R on a Mac, Ctrl+Shift+R elsewhere) so it loads the new UI: a tab left open keeps running the old one.

### Freeing space after an update

A rebuild leaves the old images and build cache behind.

```bash
# Show how much space images, containers, volumes and build cache take, and how much can be reclaimed (changes nothing)
docker system df
# Remove old images that are no longer tagged, such as the api and ui images a rebuild replaced
docker image prune
# Remove leftover build cache (a later build may take a little longer)
docker builder prune
```

Both prune commands ask `y/N` before deleting and never touch volumes, so your data is safe.

Optional, to also remove old versions of the ollama, weaviate and nginx images: run this only while the stack is running, as step 3 shows.

```bash
# Remove every image that no container uses
docker image prune -a
```

With the stack stopped (`docker compose down`), it deletes the stack's own images too: the next start downloads the ollama, weaviate and nginx images again and rebuilds api and ui. It also removes the images of any other project that has no container at the time.

### Don't run these

These delete your collections, accounts, uploads and the downloaded models:

```bash
# Deletes all of this stack's volumes
docker compose down -v
# Deletes every volume no container uses: after `docker compose down`, all of this stack's (--all is the same)
docker volume prune -a
```

Don't run `docker volume prune` or `docker system prune --volumes` either. On Docker before 23.0 they delete every volume no container uses, which after `docker compose down` is all of this stack's. Docker 23.0 and later limits them to anonymous volumes, but no clean-up here needs them.

### Upgrading from 1.1.0 to 1.2.0

Follow these steps once, to move an instance from 1.1.0 to 1.2.0. The first start of 1.2.0 converts the Weaviate data, so the backup comes first. Run every command in the `rag-docker` folder.

**Before updating (still on 1.1.0)**

1. **Stop the stack.** Never use `down -v`: it deletes the volumes.

   ```bash
   docker compose stop
   ```

   See [Don't run these](#dont-run-these).

2. **Back up the volumes.** Weaviate goes from 1.39.6 to 1.40.2 (#541), and the first start converts the data in `weaviate_data`. Back up `ingest_uploads` and `rag_sources` too. `ollama_models` holds only downloaded models, so it doesn't need a backup.

   Check the volume prefix first. The volume names start with the compose project name, usually the folder name: `rag-docker_weaviate_data`. Set `P` to the prefix you see.

   The block lists the volume names, sets `P`, makes the `backups/` folder, and copies each volume through a throwaway container into a `.tmp` file in `backups/`, which replaces that volume's `.tgz` only once `gzip -t` reads it back. A volume that doesn't exist (a wrong `P`) is reported and skipped, not created. It then lists the files, and checks that each backup reads back and counts what it holds.

   ```bash
   docker volume ls --filter name=_weaviate_data
   P=rag-docker
   mkdir -p backups
   for v in weaviate_data ingest_uploads rag_sources; do
     docker volume inspect "${P}_$v" >/dev/null &&
       docker run --rm -v "${P}_$v":/data:ro -v "$PWD/backups":/backup alpine:3.24.4@sha256:f59abe656b692d901e184be3445e084786602108599d2a51d229c0f5a48c71bf tar czf "/backup/$v-v1.1.0.tgz.tmp" -C /data . &&
       gzip -t "backups/$v-v1.1.0.tgz.tmp" &&
       mv -f "backups/$v-v1.1.0.tgz.tmp" "backups/$v-v1.1.0.tgz" ||
       { echo "$v: backup FAILED"; rm -f "backups/$v-v1.1.0.tgz.tmp"; }
   done
   ls -l backups
   for v in weaviate_data ingest_uploads rag_sources; do
     docker volume inspect "${P}_$v" >/dev/null && gzip -t "backups/$v-v1.1.0.tgz" && echo "$v: $(tar tzf "backups/$v-v1.1.0.tgz" | wc -l | tr -d ' ') entries"
   done
   ```

   Go on only if the last loop prints a line for each of the three volumes and no error. `backup FAILED` means that copy didn't complete, and an earlier backup of that volume is unchanged: fix the cause (a wrong `P`, or disk space) and rerun the block. `no such volume` means `P` is wrong: set it again and rerun the block. `1 entries` means that volume is empty (the backup holds only `./`); if it should hold data, `P` names another project's volumes, so stop and check it.

   The throwaway container is alpine 3.24.4, pinned by its digest; Docker downloads it (a few MB) if this machine doesn't have it. git ignores the `backups/` folder: switching to another branch or tag leaves the backups in place, and they don't go into packages.

   These `.tgz` files are **not encrypted**: anyone who can read them can read your documents, password hashes and sessions. Delete them (`rm -r backups`) once 1.2.0 runs and you no longer need to roll back. This block is for a 1.1.0 instance, which doesn't have the backup scripts; for later updates, use [Backing up and restoring](#backing-up-and-restoring), which encrypts every backup.

3. **Check your local compose override, if you keep one.** Carry over the new settings in `docker-compose.yml`, all with working defaults: `MAX_ZIP_EXPANDED_BYTES`, `MAX_ZIP_MEMBERS`, `MAX_ZIP_MEMBER_RATIO`, `MAX_PACKAGE_EXPANDED_BYTES`, `MAX_PACKAGE_MEMBERS`, `AUTH_COOKIE_SECURE`, `AUDIT_LOG_QUESTIONS`, `AUDIT_LOG_MAX_BYTES`, `AUDIT_LOG_KEEP`, `PREPARATION_DIR`, `MAX_PREPARATION_BYTES`, `HF_HUB_OFFLINE` and `TRANSFORMERS_OFFLINE`. If it publishes the proxy on an address other than `127.0.0.1`, switch to LAN mode (`docker-compose.lan.yml`) instead. Do that after step 6: LAN mode won't start without an AI Engineer.

**Update**

4. **Get the new code.** The block downloads the newest branches and release tags, switches to the release branch `main` (a clone made without `--branch main` starts on `develop`), brings it up to date, and prints the release this folder is on.

   ```bash
   git fetch origin --tags
   git switch main
   git pull
   git describe --tags
   ```

   It prints `v1.2.0` or a later release. These steps apply either way.

5. **Rebuild and recreate every container.** This rebuilds api and ui, downloads any newer images and recreates every container. The data is kept.

   ```bash
   docker compose up -d --build --force-recreate
   ```

   `--force-recreate` is required: the proxy must be recreated (#539, #554, #586), or it refuses every change the UI sends with `403 CROSS_ORIGIN_REFUSED`. This first start converts the Weaviate data.

6. **Create the first AI Engineer, then the accounts and keys.** Until then the API refuses everything but `/health`. This creates the first AI Engineer and prints a one-time password:

   ```bash
   docker compose exec api python -m auth bootstrap <your-username>
   ```

   Log in at `http://localhost:8080` and choose a new password. Create the other accounts with `create-user` or on the Users page ([Managing accounts](#managing-accounts)), and service keys for programs on the Service keys page ([Service keys](#service-keys)).

   Switching to LAN mode (step 3)? Do it now, as in [Sharing with your office](#sharing-with-your-office): rebuild and recreate every container in LAN mode.

   ```bash
   docker compose -f docker-compose.yml -f docker-compose.lan.yml up -d --build --force-recreate
   ```

7. **Check that it is back.** The first command lists the services and their state; the second asks the API whether it is healthy.

   ```bash
   docker compose ps
   curl http://localhost:8080/api/health
   ```

   In LAN mode, use the commands in [Check that it is back](#3-check-that-it-is-back). Then reload every open tab of the workbench (Cmd+Shift+R on a Mac, Ctrl+Shift+R elsewhere).

**After updating**

8. **Scripts and packages.**
   - A `retrieve.py` from a package exported before 1.2.0 gets `AUTH_REQUIRED`. Export the collection again.
   - Other scripts and integrations that called the API without logging in now need an account login ([Calling the API from the command line](#calling-the-api-from-the-command-line)) or a service API key ([Service keys](#service-keys)). CORS is gone.
   - Packages exported by 1.2.0 put the bundled models in a new layout, which a 1.1.0 instance can't read. Encrypted packages need 1.2.0 to import.

9. **Data notes.**
   - Per-collection state saved under a lowercase-first spelling of a collection name isn't migrated or read (#448). Re-ingest and save the settings again to put it under the stored name.
   - Duplicate chunk sets from before the upgrade stay until that file is ingested again (#310).
   - Job records from before the upgrade have no owner and are shown only to AI Engineers, as "owner unknown" (#626).
   - Auto-schema is now off (#301), so an insert into a missing collection fails instead of recreating it.
   - The new volumes `auth_data` and `rag_preparation` are created automatically on the first start. `rag_preparation` isn't in this upgrade's backup; `scripts/backup.sh` (from 1.3.1, #848) backs it up.

**If the upgrade fails**

Go back to 1.1.0 and restore the backup. The block removes the containers (the volumes are kept), sets the prefix you saw in step 2 and switches back to the 1.1.0 release. It then checks every backup and every volume, and empties nothing unless the checkout and all three volumes print `OK`. Only then does it empty each volume, restore it from its backup, and start 1.1.0. The restore empties each existing volume and fills it from its backup, so what changed in those volumes after the backup is lost.

- `FAILED`: nothing was changed. Fix what the line names and run the block again: `P` (after a `no such volume` error), the backup file the error names, or, for `git checkout v1.1.0: FAILED`, what git reports (a local change to a tracked file, for example).
- `restore FAILED`: the restore stopped at that volume, which may be partly restored, and 1.1.0 isn't started. The backups are unchanged. Fix the cause (disk space, for example) and run the block again.

```bash
docker compose down
P=rag-docker
ok=yes
if git checkout v1.1.0; then
  echo "git checkout v1.1.0: OK"
else
  echo "git checkout v1.1.0: FAILED"; ok=no
fi
for v in weaviate_data ingest_uploads rag_sources; do
  if gzip -t "backups/$v-v1.1.0.tgz" && tar tzf "backups/$v-v1.1.0.tgz" >/dev/null && docker volume inspect "${P}_$v" >/dev/null; then
    echo "$v: OK"
  else
    echo "$v: FAILED"; ok=no
  fi
done
restored=no
if [ "$ok" = yes ]; then
  restored=yes
  for v in weaviate_data ingest_uploads rag_sources; do
    docker run --rm -v "${P}_$v":/data -v "$PWD/backups":/backup:ro alpine:3.24.4@sha256:f59abe656b692d901e184be3445e084786602108599d2a51d229c0f5a48c71bf sh -c "find /data -mindepth 1 -delete && tar xzf /backup/$v-v1.1.0.tgz -C /data" || { echo "$v: restore FAILED"; restored=no; break; }
  done
else
  echo "Nothing was emptied or restored."
fi
if [ "$restored" = yes ]; then
  docker compose up -d --build --force-recreate
fi
```

In LAN mode, stop with `docker compose -f docker-compose.yml -f docker-compose.lan.yml down` instead of `docker compose down`. Never use `down -v`.

### Upgrading to 1.2.1: the new answering model

1.2.1 answers with `llama3.1:8b` instead of `phi3.5` (#647). In tests on CPU, phi3.5 fell into runs of empty or garbled answers and often named committees or sponsors that weren't in the retrieved text; llama3.1:8b gave no empty or garbled answers, and one wrong answer in 240.

- **The first start downloads it.** The first start of 1.2.1 downloads `llama3.1:8b`, about 4.9 GB, into the `ollama_models` volume. The stack answers once the download is done.
- **Answers take longer.** About 50 s per answer on CPU, against about 37 s for phi3.5. Memory stays about the same: the model is about 6 GB resident, within the 12 GB Docker allocation.
- **Download it first, if you like.** While 1.2.0 still runs, before you get the new code:

  ```bash
  # Download the new model into the running stack's model volume (about 4.9 GB)
  docker compose exec ollama ollama pull llama3.1:8b
  ```

  The first start of 1.2.1 then finds it and downloads nothing.
- **On a slow link.** The first start waits up to 30 minutes for the download (enough down to about 23 Mbps) before api, ui and nginx start. Only a slower download makes `docker compose up` stop and report ollama as unhealthy. The download carries on. Watch it with `docker compose logs -f ollama`, and once it reads `ollama: llama3.1:8b ready.`, run `docker compose up -d` again.
- **phi3.5 stays in the volume.** Nothing uses it after the update, and it takes about 2.2 GB. Once 1.2.1 answers questions, remove it:

  ```bash
  # Remove the old answering model from the model volume (frees about 2.2 GB)
  docker compose exec ollama ollama rm phi3.5
  ```

  `package-offline.sh` bundles the whole model volume, so remove phi3.5 before building an offline bundle, or the bundle carries it too.

### Upgrading to 1.3.1: exports are encrypted by default

From 1.3.1 every export is encrypted unless you say otherwise (#676). An export
request that sends no `passphrase` now writes a package encrypted to a new key of
its own, `ragpkg-...tar.gz.age`, and its key file `ragpkg-...tar.gz.age.key` beside
it ([Encrypting a package](#encrypting-a-package)).

- **Scripts that export.** A script that exports without a passphrase and then
  reads the `.tar.gz` gets a `.tar.gz.age` and a key file instead. Download the
  key file too, and import with its text as `key`. To keep writing an unencrypted
  package, send `"encryption": "none"`; LAN mode refuses that
  (`400 ENCRYPTION_REQUIRED`).
- **Packages exported before 1.3.1** import as before: an unencrypted `.tar.gz`
  with no secret, a passphrase `.tar.gz.age` with its passphrase.

### Upgrading to 1.4.0: new settings, optional native Ollama

Update from 1.3.1 with the usual steps in [Updating to a newer
version](#updating-to-a-newer-version). Your data is kept: there is no schema or
migration change, and the collections, accounts, retained sources and models are
read as they are.

- **New settings** (#940). `OLLAMA_NUM_CTX` (default `2048`) and
  `OLLAMA_KEEP_ALIVE` (default `5m`), in `docker-compose.yml`, and
  `RAG_EXTERNAL_OLLAMA` (default `false`), set `true` only by
  `docker-compose.external-ollama.yml`. The defaults keep 1.3.1's results. An
  invalid value stops the API with a `Settings refused:` line in
  `docker compose logs api`; the accepted values are in
  [Configuration](#configuration).
- **External (native) Ollama, opt-in** (#940). The contained Ollama stays the
  default, and nothing changes unless you add the
  `docker-compose.external-ollama.yml` overlay. See [External Ollama
  (native)](#external-ollama-native).
- **Larger JSON Lines files** (#891). A JSON Lines file may hold up to
  10,000,000 lines (was 1,000,000), and a `.jsonl.gz` may decompress to up to
  2 GiB (was 512 MB). `.json` files keep their limits; the corpus preparation
  rules in [2. Ingest documents](#2-ingest-documents) give them all.
- **An unreadable source index is refused** (#878). A retained-source
  `index.json` that can't be read is no longer treated as empty: the tuning
  options (`GET /tune/{collection}`) and a re-chunk answer
  `409 SOURCE_INDEX_INVALID`, and an export of that collection fails, where
  1.3.1 exported it without its retained sources. An ingest still completes,
  but doesn't save its file as a retained source.
- **Export digests** (#904). `chunks.jsonl` lines are written with sorted keys,
  so two exports of the same chunks write the same `chunks.jsonl`. Its digest in
  `manifest.json`, and so the package's `<id8>`, differs from a 1.3.1 export of
  the same data. Packages exported by 1.3.1 import as before.
- **Exact model tags in the health check** (#940). A model counts as present
  only when Ollama lists its exact `name:tag` (a name without a tag means
  `:latest`); 1.3.1 accepted any tag of the name. While one is missing,
  `/api/health` answers 503, and the API logs an `Ollama model missing:
  <name:tag>` line with the `ollama pull` command at start ([Health
  check](#health-check)).
- **`install-offline.sh` fails after 5 minutes** (#933). If not every service
  is running by then, it exits 1 with `ERROR: only <R> of <N> services are
  running after 5 minutes.`, where 1.3.1 carried on ([Option B — offline
  bundle](#option-b--offline-bundle-target-has-no-internet)).
- **Going back to 1.3.1.** With no schema change, 1.3.1 opens the same data:
  check out `v1.3.1` and rebuild as in [2. Rebuild and
  restart](#2-rebuild-and-restart). In external mode, go back to the contained
  default first, as
  [step 8](#8-upgrading-ollama-and-going-back-to-the-contained-default) says:
  1.3.1 has no overlay for it. A retained JSON Lines file over 1,000,000 lines,
  or a `.jsonl.gz` that decompresses to more than 512 MB, can't be re-chunked on
  1.3.1.

### Upgrading to 1.4.1: stricter package checks

Update from 1.4.0 with the usual steps in [Updating to a newer
version](#updating-to-a-newer-version). Your data is kept: there is no schema,
migration, setting, model, dependency or volume change, and there are no other
steps to take.

The only change you may see is in reading packages (#1032, #1055, #1064):

- **Oversized archive headers are refused.** Import refuses a package whose tar
  header records (long names, PAX records or a sparse map) take more than 65,536
  bytes for one entry, or more than 2,048 bytes for each entry
  `MAX_PACKAGE_MEMBERS` allows, and a package with a global PAX header:
  `PACKAGE_UNREADABLE`.
- **Member names are bounded.** Import refuses a package whose member names add
  up to more than 1,024 bytes for each entry `MAX_PACKAGE_MEMBERS` allows:
  `PACKAGE_UNREADABLE`.
- **The package list applies the same limits to unencrypted packages.** The
  Transfer page's list (`GET /packages`) reads an unencrypted package's headers
  with these limits and counts entries as import does, so one that breaks one of
  them, or has more than `MAX_PACKAGE_MEMBERS` entries before its manifest, is
  listed as unreadable (`readable: false`). An encrypted package
  (`.tar.gz.age`) is listed from its encryption header only, since what is
  inside can't be read without its passphrase or key, so the list can show it
  as readable. Import decrypts it and then applies the same checks, so one that
  breaks a limit is refused then.
- **Packages rag-docker exports are not affected.** Its writer uses about 1 KiB
  of header records per member, no global PAX header and names of at most 845
  bytes, so they import and list as before. Only a package made or changed by
  other tools can be refused.
- **Going back to 1.4.0.** With no schema change, 1.4.0 opens the same data:
  check out `v1.4.0` and rebuild as in [2. Rebuild and
  restart](#2-rebuild-and-restart).

### Upgrading to 1.5.0: citation dates and new options

Update from 1.4.1 with the usual steps in [Updating to a newer
version](#updating-to-a-newer-version). Your data is kept. The rebuild
(`--build`) installs the new Python packages and the API's longer keep-alive,
with no step of its own (#1165, #1147).

**Citation dates and links (#1108)**

- **Existing collections get six new, empty properties.** The API adds them at
  its first start. No chunk is rewritten or embedded again, and nothing is
  needed from you. The API log names the collections it changed.
- **Documents you already have.** Re-chunk a collection to give its PDF passages
  their pages. To give a document its date and link, upload it again with a
  `rag-metadata.json` ([2. Ingest documents](#2-ingest-documents)). The date it
  was added needs only a new upload.
- **Packages.** An export whose passages have a date of their own, a link, a
  page or a time is `package_format` 2, which 1.4.1 and earlier refuse to
  import. Other exports stay at 1, and this version imports both. The date a
  document was added doesn't change the number: 1.4.1 imports such a package
  without it.
- **Going back to 1.4.1.** It can't reindex a collection that has the new
  properties. For a collection with documents uploaded since the update, it also
  can't re-embed from the stored text, or import a package it exported from it
  itself; a re-chunk works, without the new properties. To be able to go back fully,
  take a backup before updating.
- **After going back and updating again.** A document you uploaded again
  unchanged on 1.4.1 gets the link and dates of its earlier upload from a
  re-chunk. Upload it again to correct them.

**Other changes**

- **A `rag-metadata.json` is no longer indexed.** It is read as the dates and
  links of the documents beside it ([2. Ingest documents](#2-ingest-documents)),
  whatever the case of its name. A wrong one refuses the whole upload
  (`METADATA_INVALID`), and an upload with nothing else is refused
  (`NO_SUPPORTED_FILES`). 1.4.1 indexed such a file as a JSON document: rename
  one you mean as a document (#1108).
- **New options, all off until you turn them on:** [Hosted
  Claude](#hosted-claude-anthropic-api) (`docker-compose.anthropic.yml`; with
  it, questions and passages are sent to Anthropic; #1165, #1183), [exact
  references](#exact-references) (`docker-compose.references.yml`,
  `./references/`; #1168, #1186) and [anonymous questions to one
  collection](#anonymous-questions-one-collection)
  (`docker-compose.anonymous-qa.yml`; #1181). Without their overlays nothing
  changes.
- **Answer settings for each collection** ([Rules for a collection's
  answers](#rules-for-a-collections-answers)): a collection without them
  answers as before (#1156, #1177).
- **One new line in `docker-compose.yml`,** `RAG_ANONYMOUS_QA: "false"`
  (#1181). If you edited the file, move your changes to
  [`docker-compose.override.yml`](#local-settings) before `git pull`, as the
  note above says.
- **Changes you may see, with no step:** engineer-format answers no longer end
  with a confidence label (#1177). Backup and restore ask Docker Compose for the
  project name, so a `name:` in a compose file is respected, and `backup.sh
  --restart` starts the stack again afterwards (#1137).
- **Going back to 1.4.1,** besides the citation notes above: it ignores a
  collection's answer settings, also a package's `answer_config.json`, and has
  none of the new overlays, so start it without their `-f` options.

### Upgrading to 1.5.1: a setting for thinking models

Update from 1.5.0 with the usual steps in [Updating to a newer
version](#updating-to-a-newer-version). Your data is kept.

- **New setting, empty by default: `OLLAMA_THINK`** (#1214). Nothing changes
  until you set it. Set it `"false"` to stop a thinking model, such as
  qwen3.5:9b on a newer Ollama, from reasoning before every answer: see
  [Faster answers from thinking models](#faster-answers-from-thinking-models).

Nothing else in 1.5.1 needs a step of its own: the usual steps are enough.

### Upgrading to 1.5.2: telemetry is complete

Update from 1.5.1 with the usual steps in [Updating to a newer
version](#updating-to-a-newer-version). Your data is kept. Without the
telemetry overlay, nothing else needs a step.

- **Telemetry (optional) is complete in 1.5.2.** The note in 1.5.1 that it
  wasn't is gone (#1089, #1208): see [Optional backend
  telemetry](#optional-backend-telemetry).
- **Your own destination with `telemetry/collector-otlp.example.yaml`:** the
  example no longer reads `RAG_COLLECTOR_DESTINATION`. Copy it to a file of
  your own, set its `otlp_http.endpoint` to your destination (HTTPS when the
  headers carry credentials) and mount that copy instead, as
  [telemetry/README.md](telemetry/README.md) says.
- **Offline packaging with the Collector (`--telemetry`)** now refuses Docker
  older than 28 before it starts. The prerequisites already ask for Docker 28.
- **A change you may see, with no step:** when tuning stops reading listed
  names early, its span is recorded as `ok`, not `cancelled`.

## GPU acceleration (optional)

To use the GPU without containers, run Ollama natively: see
[External Ollama (native)](#external-ollama-native). To use a CUDA GPU for the
contained Ollama instead, uncomment the `deploy` block in `docker-compose.yml`:

```yaml
ollama:
  # ...
  deploy:
    resources:
      reservations:
        devices:
          - capabilities: [gpu]
```

Requires the [NVIDIA Container Toolkit](https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/install-guide.html) installed on the host.

## Configuration

The API's settings are environment variables. Most are set in the api service's `environment` in `docker-compose.yml`. The three LLM settings are set in the ollama service's `environment`, and the api reads them through the `llm-models` anchor (see below the table). `RAG_EXTERNAL_OLLAMA`, `RAG_LAN_MODE` and the five `ANONYMOUS_QA_*` limits are set only by their overlays (`RAG_ANONYMOUS_QA` is also set `false` in the base file), and `AUTH_DIR` and `OLLAMA_THINK` aren't set, so their defaults apply:

| Variable | Default | Description |
|---|---|---|
| `LLM_MODEL` | `llama3.1:8b` | Ollama model name for the LLM: the default for both `BUILD_LLM_MODEL` and `ANSWER_LLM_MODEL` |
| `BUILD_LLM_MODEL` | empty | The LLM that prepares documents and writes gold standard pairs. Empty means `LLM_MODEL` |
| `ANSWER_LLM_MODEL` | empty | The LLM that answers questions. Empty means `LLM_MODEL`. Export with `include_models` bundles this one, never the build model |
| `ANSWER_LLM_PROVIDER` | `ollama` | Who answers questions: `ollama`, or `anthropic` for a hosted Claude model, which **sends each question, the passages retrieved for it (with their source file names, in the `engineer` format), the collection's answer instructions and the names of the exact references shown to Anthropic**. Anything else stops the API. See [Hosted Claude (Anthropic API)](#hosted-claude-anthropic-api) |
| `ANTHROPIC_MODEL` | `claude-opus-5-5` | The Claude model's ID. Used only with `anthropic` |
| `ANTHROPIC_API_KEY_FILE` | empty | The file that holds the Anthropic API key. With `docker-compose.anthropic.yml`, its path on the host; in the api container, the mounted secret's. Used only with `anthropic`, which needs this or `ANTHROPIC_API_KEY`, not both |
| `ANTHROPIC_API_KEY` | empty | The key itself, instead of a file. `docker inspect` shows it, so prefer the file |
| `EMBED_MODEL` | `nomic-embed-text` | Ollama model name for embeddings |
| `WEAVIATE_HOST` | `weaviate` | Weaviate hostname (internal) |
| `WEAVIATE_PORT` | `8080` | Weaviate port (internal) |
| `OLLAMA_HOST` | `ollama` | Ollama hostname (internal). Stays `ollama` with an external Ollama too: the overlay points that name at the host (#673) |
| `OLLAMA_PORT` | `11434` | Ollama port (internal) |
| `OLLAMA_NUM_CTX` | `2048` | The context length sent as `num_ctx` with rag-docker's LLM chat requests, in both modes; embedding requests keep the model's own. 256 to 1048576; anything else stops the API. Never set on the Ollama server (#673) |
| `OLLAMA_KEEP_ALIVE` | `5m` | How long Ollama keeps rag-docker's model loaded after a request, sent as `keep_alive` with every request, in both modes: a duration such as `5m`, `1h30m`, `300` or `-1` (whole seconds, sent to Ollama as a number; `-1` keeps it loaded); anything else stops the API. Never set on the Ollama server (#673) |
| `OLLAMA_THINK` | empty | Ollama's `think` option, sent with rag-docker's LLM chat requests in both modes; embedding requests never carry it. Empty sends nothing, as before; `false` turns a thinking model's reasoning off (for example qwen3.5:9b: faster answers and no hidden reasoning tokens); `true` turns it on. **Leave it empty unless the model has a thinking mode** (for example qwen3.5): with one that has none, such as llama3.1:8b (the default) or phi3.5, `true` makes every chat request to Ollama fail, because Ollama answers HTTP 400 `does not support thinking`; `false` is accepted by those models. The one setting applies to both the build and the answer model. Anything else stops the API. Older Ollama versions, the bundled 0.3.14 among them, may not know the option, so leave it empty there. Not set in `docker-compose.yml`; see [Faster answers from thinking models](#faster-answers-from-thinking-models) (#1214) |
| `RAG_EXTERNAL_OLLAMA` | `false` | External Ollama mode (#673), set `true` only by `docker-compose.external-ollama.yml`. Exactly `true` or `false`; anything else stops the API. See [External Ollama (native)](#external-ollama-native) |
| `UPLOAD_DIR` | `/app/uploads` | Container path for uploads and session data |
| `SOURCES_DIR` | `/app/sources` | Container path of the retained source documents, the `rag_sources` volume |
| `EXPORTS_DIR` | `/app/exports` | Container path of export packages, the `./exports` bind mount |
| `REFERENCES_DIR` | `/app/references` | Container path of the reference sources, the `./references` bind mount of `docker-compose.references.yml`. See [Exact references](#exact-references) |
| `OLLAMA_MODELS_DIR` | `/ollama` | Container path of Ollama's model store, the `ollama_models` volume; used only when a package bundles models |
| `RECOMMENDED_MEMORY_GB` | `12` | Memory recommendation reported by `/health/details`. Raise it if you allocate more to Docker; no rebuild needed |
| `MAX_ZIP_EXPANDED_BYTES` | `2147483648` (2 GiB) | The most one upload's ZIPs may expand to in all, gzipped members' output included. Over it the upload is refused with `ARCHIVE_TOO_LARGE` |
| `MAX_ZIP_MEMBERS` | `5000` | The most entries one ZIP may hold, folders included. Over it the upload is refused with `ARCHIVE_TOO_MANY_MEMBERS` |
| `MAX_ZIP_MEMBER_RATIO` | `200` | The most a ZIP member of 1 MiB or more may expand relative to its compressed size. Over it the upload is refused with `ARCHIVE_RATIO_TOO_HIGH` |
| `MAX_PACKAGE_EXPANDED_BYTES` | `17179869184` (16 GiB) | The most an imported package's files may add up to when unpacked. Over it the import fails with `PACKAGE_TOO_LARGE`. At least 1 |
| `MAX_PACKAGE_MEMBERS` | `100000` | The most entries an imported package may hold, folders included. Over it the import fails with `PACKAGE_TOO_MANY_MEMBERS`. At least 1 |
| `AUTH_COOKIE_SECURE` | `false` | Marks the session cookie `Secure`. Exactly `true` or `false`; anything else stops the API. Leave it `false` for the loopback HTTP profile, where a Secure cookie would never be sent back. `docker-compose.lan.yml` sets it `true` for LAN mode's TLS (#26) |
| `RAG_QUERY_ONLY` | `false` | Query-only mode (#670), set `true` by `docker-compose.query-only.yml`. Exactly `true` or `false`; anything else stops the API. When `true` the API refuses every route that creates, changes or deletes a collection or its data with `403 QUERY_ONLY`. See [Query-only mode](#query-only-mode) |
| `RAG_ANONYMOUS_QA` | `false` | Anonymous questions to one collection (#1109), set `true` by `docker-compose.anonymous-qa.yml`. Exactly `true` or `false`; anything else stops the API. When `true` an AI Engineer may open one collection to questions without an account. See [Anonymous questions (one collection)](#anonymous-questions-one-collection) |
| `ANONYMOUS_QA_PER_ADDRESS_PER_MINUTE` | `5` | Anonymous questions from one client address in any 60 seconds, 1 to 1000. Set by the overlay |
| `ANONYMOUS_QA_PER_MINUTE` | `20` | Anonymous questions from all addresses in any 60 seconds, 1 to 10000. Set by the overlay |
| `ANONYMOUS_QA_PER_DAY` | `500` | Anonymous questions per UTC day, 0 to 1000000; `0` is no daily cap, refused with `ANSWER_LLM_PROVIDER=anthropic`. Set by the overlay |
| `ANONYMOUS_QA_MAX_RUNNING` | `2` | Anonymous questions answered at once, 1 to 32. Set by the overlay |
| `ANONYMOUS_QA_MAX_QUESTION_CHARS` | `1000` | Characters in an anonymous question, 1 to 4000. Set by the overlay |
| `RAG_LAN_MODE` | `false` | LAN mode (#26), set `true` only by `docker-compose.lan.yml`. Exactly `true` or `false`; anything else stops the API. When `true` the API refuses to start unless `AUTH_COOKIE_SECURE` is `true` and an enabled AI Engineer exists. See [Sharing with your office](#sharing-with-your-office) |
| `AUTH_DIR` | `/app/auth_data` | Container path of the accounts store, the `auth_data` volume |
| `EXPORT_RETENTION_HOURS` | `24` | How long a package this instance exported stays in `./exports/` when nobody downloads it, counted from the export's finish; whole hours, 1-720, anything else stops the API. A full download deletes it at once. Packages copied in to be imported are never expired. See [Downloading a package](#downloading-a-package-and-when-packages-are-deleted) |
| `AUDIT_LOG_QUESTIONS` | `false` | Whether the [audit log](#audit-log) records a query's question text. Exactly `true` or `false`; anything else stops the API |
| `AUDIT_LOG_MAX_BYTES` | `10485760` (10 MiB) | The size at which `audit.jsonl` is rotated; at least 4096 |
| `AUDIT_LOG_KEEP` | `10` | How many rotated audit files are kept (1-1000); the oldest beyond them is deleted |
| `GUARDRAIL_LOG_RETENTION_DAYS` | `30` | How many UTC days of guardrail event files are kept, today included (1-3650); older ones are deleted (#1115) |
| `GUARDRAIL_LOG_MAX_BYTES_PER_DAY` | `52428800` | The most bytes a guardrail day file grows to (65536-10737418240); past it, that day's events are counted, not written, with one warning (#1110) |
| `QUERY_MAX_QUESTION_CHARS` | `4000` | Characters in a signed-in question, 0 to 100000; `0` is no limit. See [Question limits and spending cap](#question-limits-and-spending-cap) (#1110) |
| `QUERY_PER_USER_PER_MINUTE` | `30` | Signed-in questions from one account in any 60 seconds, 0 to 100000; `0` is no limit |
| `QUERY_PER_ADDRESS_PER_MINUTE` | `60` | Signed-in questions from one client address in any 60 seconds, 0 to 100000; `0` is no limit |
| `ANSWER_MAX_TOKENS` | `0` | The most tokens the answer model may write per call, 0 to 16000; `0` is no limit (hosted Claude: its default 16000) |
| `DAILY_SPEND_CAP_USD` | `0` | The hosted answer model's daily spending cap in US dollars, 0 to 1000000; `0` is off. With `ANSWER_LLM_PROVIDER=anthropic` it needs the two prices below above 0. Set by `docker-compose.anthropic.yml` from your shell or `.env` |
| `ANTHROPIC_INPUT_USD_PER_MTOK` | `0` | Your price per million input tokens, 0 to 10000, for the spending cap. Set by `docker-compose.anthropic.yml` |
| `ANTHROPIC_OUTPUT_USD_PER_MTOK` | `0` | Your price per million output tokens, 0 to 10000, for the spending cap. Set by `docker-compose.anthropic.yml` |
| `ALERT_WEBHOOK_URL` | empty | An `http://` or `https://` URL that operator alerts are POSTed to as JSON; empty is off. A secret: never logged. Anything else stops the API |
| `PREPARATION_DIR` | `/app/preparation` | Container path of the preparation area, the `rag_preparation` volume |
| `MAX_PREPARATION_BYTES` | `21474836480` (20 GiB) | The most the preparation area may hold, raw and prepared documents together; at least 1048576. Checked before each upload and each prepared part is written; uploads and preparation running at the same time may pass it briefly. Over it, `PREPARATION_STORAGE_FULL` |
| `HF_HUB_OFFLINE` | `1` | Keeps the image's pre-cached sentence-transformers model from contacting huggingface.co; set to `0` only if you change the model and want it downloaded at runtime |
| `TRANSFORMERS_OFFLINE` | `1` | Same offline enforcement for the transformers library; keep `1` to use the pre-cached model with no runtime network call |
| `DO_NOT_TRACK` | `1` | Stops the Unstructured library's usage telemetry, which otherwise sends a request when it loads and on every document it parses; keep `1` so ingest makes no call to the internet (#695) |

LAN mode reads two more settings from your shell or a `.env` file next to `docker-compose.yml`, used by `docker-compose.lan.yml`:

| Variable | Default | Description |
|---|---|---|
| `RAG_LAN_HOSTNAMES` | empty | The names and IP addresses clients use to reach this machine, comma-separated. The self-signed certificate names them plus `localhost`. Required unless `proxy/certs/` holds your own `cert.pem` and `key.pem` |
| `RAG_LAN_PORT` | `443` | The host port LAN mode publishes HTTPS on, on every interface |

To swap the LLM (e.g. to `llama3.2`), set `LLM_MODEL`, or `BUILD_LLM_MODEL` or `ANSWER_LLM_MODEL` for one task only, in `docker-compose.override.yml`, under both the `ollama` and the `api` service ([Local settings](#local-settings) has the example), then `docker compose up -d`. Both need it because the `llm-models` anchor that shares the three values works only inside `docker-compose.yml`. Ollama pulls each distinct model when it starts.

**Upload size limit.** One upload (all files in it together, or one ZIP) can be at most **512 MB**. The proxy enforces it with `client_max_body_size` in `proxy/locations.conf`. To change it, edit that value and `MAX_UPLOAD_MB` in `ui/src/api/client.ts` (the Import page uses it to warn before sending), then rebuild the UI and recreate the proxy:

```bash
docker compose build ui
docker compose up -d --force-recreate ui proxy
```

`--force-recreate` matters for the proxy. `locations.conf` is mounted as a single file, and most editors save by replacing the file, so a running container keeps reading the old copy until it is recreated.

### Faster answers from thinking models

Some models, for example qwen3.5:9b on a newer Ollama, think before every
answer unless the request turns it off. The thinking is hidden: it costs time
and tokens, and on a short prompt it can turn a 0.4 s answer into a 10 s one.
To turn it off, set `OLLAMA_THINK` on the api service in
`docker-compose.override.yml` ([Local settings](#local-settings)):

```yaml
services:
  api:
    environment:
      OLLAMA_THINK: "false"
```

Then apply it with the command for your mode. With the contained Ollama:

```bash
docker compose up -d
```

In [external Ollama mode](#external-ollama-native), keep the overlay, and list
your override file before it (with `-f`, Compose doesn't read that file by
itself):

```bash
docker compose -f docker-compose.yml -f docker-compose.override.yml -f docker-compose.external-ollama.yml up -d
```

If you start the stack with other files too, such as the LAN or query-only ones,
keep them in the command, with your override file after `docker-compose.yml` and
before them ([Local settings](#local-settings)). If `.env` has a `COMPOSE_FILE`
line that lists all your files, the override among them, plain
`docker compose up -d` is enough.

rag-docker then sends `"think": false` with its chat requests to Ollama
(`"true"` sends `"think": true`).

Set `"true"` only if both the answer model and the build model have a thinking
mode (for example qwen3.5). With a model that has none, such as llama3.1:8b (the
default) or phi3.5, every chat request to Ollama then fails: it answers HTTP 400
`does not support thinking`. `"false"` is accepted by those models. If you are
not sure, leave the setting empty.

Also leave it empty with an Ollama that doesn't know the option, such as the
bundled one: use it with a newer Ollama, for example in [External Ollama
(native)](#external-ollama-native).

## Data persistence

Six named Docker volumes persist data across restarts:

| Volume | Contents |
|---|---|
| `weaviate_data` | Vector index and all ingested chunks |
| `ollama_models` | Downloaded model weights |
| `ingest_uploads` | Ingest, retrieval and answer settings, gold standard sessions, exported gold-standard JSON files (`goldstandard_exports/`), metrics ring buffer (`metrics.jsonl`, bounded to 1,000 lines), the audit log (`audit/`, #29) |
| `rag_sources` | Original uploaded documents, content-addressed per collection. Grows with your corpus |
| `rag_preparation` | The preparation area (#638): raw documents uploaded on **Data → Prepare** and their prepared parts, until deleted. At most `MAX_PREPARATION_BYTES`. Not part of collection export packages |
| `auth_data` | Accounts, password hashes, sessions and the login throttle (`auth.db`, SQLite, #25); two-step verification (#607): sealed TOTP secrets, recovery-code hashes and the switch in `auth.db`, and the sealing key `mfa.key` |

LAN mode adds a seventh, `lan_certs`: the certificate and key it serves ([Sharing with your office](#sharing-with-your-office)).

To delete all volumes and start fresh, see [Deleting all data](#deleting-all-data). Updating keeps every volume; see [Don't run these](#dont-run-these) for the commands that delete them. To keep a copy of them, see [Backing up and restoring](#backing-up-and-restoring).

## Backing up and restoring

`scripts/backup.sh` makes an encrypted backup of the stack's data, and `scripts/restore.sh` puts it back. Run them in the `rag-docker` folder.

**What is backed up.** Every named volume except `ollama_models`, which holds only models the stack downloads again: `weaviate_data`, `ingest_uploads`, `rag_sources`, `rag_preparation`, `auth_data`, and `lan_certs` if you have used LAN mode. A volume that doesn't exist is skipped, with a message.

**What isn't backed up.** Copy these yourself: a rebuild on a new computer needs them.

- `.env`, your settings. It can hold secrets, so keep the copy as safe as the keys.
- Your own certificate and key in `proxy/certs/`, if you put them there.
- Your edits to `docker-compose.yml`, or your `docker-compose.override.yml`.
- `./exports/`, if you want to keep the export packages in it.
- `./references/`, your [reference sources](#exact-references), if you use them.

### Making a backup

```bash
scripts/backup.sh
```

The script:

1. finds the volume prefix: the project name Docker Compose uses in this folder. It is usually the folder name (`rag-docker`, so the volumes are `rag-docker_weaviate_data` and so on), unless a `name:` in a compose file or `COMPOSE_PROJECT_NAME` sets another. If Compose can't say, for example because of a mistake in `.env`, the script stops and asks for `--prefix <name>`; `docker compose config -q` shows the mistake. If no volume has that prefix, it stops and lists the prefixes that have rag-docker volumes; pass the right one with `--prefix <name>`;
2. lists each volume it found with the number of files and folders in it (`(empty)` for an empty one: if a volume should hold data, the prefix is wrong) and asks you to confirm;
3. stops the stack's running containers. It never removes a container or a volume;
4. writes each volume to `<volume>-<timestamp>.tgz.age` in a new folder, `~/rag-docker-backups/<prefix>-<timestamp>/`, encrypted with [age](https://age-encryption.org) to **a new key pair for that volume alone**. The secret key goes in `<volume>-<timestamp>.key` beside it. Nothing unencrypted is written: tar and age run in a container, and only the encrypted stream reaches the disk. Each archive is decrypted and read back once before the script counts it as done;
5. leaves the stack stopped and prints the command to start it again, with the same `-f` files it was started with. If it can't tell which files those were, it says so and gives examples: use the `-f` files you started the stack with. With `--restart` it starts the stack again itself.

Options:

- `--dir <folder>` puts the backup folder somewhere else, for example an external disk. A folder inside the `rag-docker` checkout is refused, except under its `backups/` folder, which git ignores.
- `--restart` starts the services it stopped again after the backup, also when the backup fails or is interrupted. A service that was already stopped stays stopped, unless one of the others needs it. The script checks first that it can start them again, and otherwise stops before it changes anything. After a switch of modes (another set of `-f` files) it can refuse because some containers still carry the old files: start the stack once with its `-f` files and `up -d --force-recreate`.
- `--prefix <name> --yes` runs without asking, for a scheduled backup. `--yes` works only with `--prefix`, so a detected prefix is always confirmed. **Add `--restart`, or the stack stays stopped until you start it.** For example, this crontab line makes a backup every night at 3:00 (set the folder and the project name, and the `PATH` that finds your `docker`):

  ```
  0 3 * * * cd /path/to/rag-docker && PATH=/usr/local/bin:/usr/bin:/bin scripts/backup.sh --prefix rag-docker --yes --restart >> "$HOME/rag-docker-backup.log" 2>&1
  ```

The backup folder is created readable by you only (mode 0700), and every file in it 0600.

**Keep the keys apart from the backups.** An archive opens only with its own `.key` file, and anyone who has both can read everything in that volume, password hashes and sessions included. Move the `.key` files somewhere else, such as another disk or a password manager. Without its key an archive can't be restored. git ignores `*.key` files.

**Delete backups you no longer need**, with their keys: `rm -r ~/rag-docker-backups/<prefix>-<timestamp>`.

### Restoring

First list the archives in the backup folder, so you restore all of them:

```bash
ls ~/rag-docker-backups/rag-docker-20261120T153000Z
```

Then give each archive followed by its own key file. This restores the five volumes every install has. Set `T` to the backup's timestamp, `B` to its folder and `K` to the folder where you keep the keys:

```bash
T=20261120T153000Z
B=~/rag-docker-backups/rag-docker-$T
K=/path/to/keys
scripts/restore.sh \
  "$B/weaviate_data-$T.tgz.age" "$K/weaviate_data-$T.key" \
  "$B/ingest_uploads-$T.tgz.age" "$K/ingest_uploads-$T.key" \
  "$B/rag_sources-$T.tgz.age" "$K/rag_sources-$T.key" \
  "$B/rag_preparation-$T.tgz.age" "$K/rag_preparation-$T.key" \
  "$B/auth_data-$T.tgz.age" "$K/auth_data-$T.key"
```

If the backup has a `lan_certs` archive (LAN mode), add it and its key the same way.

**A volume you leave out is not restored.** It keeps what it holds now, and on a new machine it stays empty. What you would be missing:

| Left out | What is missing |
|---|---|
| `weaviate_data` | The search index and all ingested chunks |
| `ingest_uploads` | Ingest, retrieval and answer settings, gold standard sessions, metrics and the audit log |
| `rag_sources` | The original documents you uploaded |
| `rag_preparation` | Documents uploaded on **Data → Prepare** and their prepared parts |
| `auth_data` | Accounts, passwords, sessions and two-step verification |
| `lan_certs` | The LAN certificate and key |

Each archive restores the volume its name starts with. The script first decrypts every archive with its key and reads it to the end. A missing key file, a wrong key, or a damaged or incomplete archive stops it there, with `Nothing was stopped, emptied or restored.` Only then does it list the volumes that will be **emptied and replaced**, ask you to confirm (or take `--prefix <name> --yes`), stop the stack's running containers, and restore each volume, decrypting as it reads. What changed in those volumes since the backup is lost. Each archive is first extracted into a staging folder inside its volume, and the volume's old contents are replaced only once that has succeeded, so a restore whose extraction fails (a full disk, an archive changed since the check) stops at that volume and leaves it unchanged. That needs free Docker disk space for the volume's old and restored contents together. Volumes restored before it stay restored. The archives are unchanged, so fix the cause and run it again. A restore that is interrupted (Ctrl-C, a killed container) can leave a hidden `.rag-docker-restore.*` folder in the volume: backups skip it, and the next restore removes it.

The volumes must exist. On a machine where the stack has never run, create them first, without starting anything: `docker compose create` (in LAN mode, `docker compose -f docker-compose.yml -f docker-compose.lan.yml create`).

### The age image

The scripts run age and tar in a small image, `rag-docker-age`, built from `scripts/age/Dockerfile`: alpine 3.24.4, pinned by its digest, plus Alpine's `age` package, pinned to an exact version. An install from the offline bundle (`package-offline.sh`) already has it: the bundle carries it. On any other install the first backup or restore builds it, which needs the network once: on a machine that will later be offline, make a first backup while it is online. If Alpine has replaced that package version, the build fails and no backup is written; the pin in `scripts/age/Dockerfile` then needs updating.

A backup is a standard age file, so you can also check one by hand with your own `age` tool:

```bash
age -d -i weaviate_data-20261120T153000Z.key weaviate_data-20261120T153000Z.tgz.age | tar tzf -
```

## Project structure

```
rag-docker/
├── package.sh            # Builds a source-only zip (~1.3 MB; target needs internet)
├── package-offline.sh    # Builds a self-contained offline bundle (~7.7 GB)
├── install-offline.sh    # Installs from that bundle with no network access
├── scripts/
│   ├── backup.sh         # Encrypted volume backup, a new age key per volume (#848)
│   ├── restore.sh        # Restores it; checks every archive with its key first (#848)
│   ├── backup-common.sh  # Shared by the two: volumes, prefix, the age image
│   ├── check-external-ollama.sh # Checks an external Ollama's setup (#673)
│   ├── verify/           # The verification suites, run by stack.sh (#152)
│   └── age/Dockerfile    # The age image: pinned alpine plus a pinned age package
├── api/                  # FastAPI backend
│   ├── Dockerfile
│   ├── .dockerignore
│   ├── requirements.in   # Direct dependencies — edit this one
│   ├── requirements.txt  # Generated lock — all packages pinned; do not hand-edit
│   ├── main.py
│   ├── config.py
│   ├── utils.py
│   ├── models/           # Pydantic schemas
│   ├── routers/          # API route handlers
│   ├── templates/        # Rendered into every export package
│   └── services/         # Business logic (RAG, ingest, chunker, packaging, etc.)
├── ui/                   # React frontend
│   ├── Dockerfile
│   ├── .dockerignore
│   ├── package.json
│   ├── package-lock.json # Required — `npm ci` fails without it
│   ├── src/
│   │   ├── api/          # API client
│   │   ├── components/   # Shared UI components
│   │   ├── context/      # Login session and query config state
│   │   └── pages/        # One file per page
├── ollama/
│   ├── entrypoint.sh     # Pulls models on first start
│   ├── models.sh         # The models the settings resolve to; the healthcheck
│   └── compose-models.sh # Prints those model names on the host
├── mcp/                  # The parked MCP server (not wired in)
├── telemetry/            # Optional OpenTelemetry Collector setup (#285)
├── proxy/
│   ├── nginx.conf        # The default server: HTTP on port 80
│   ├── nginx.lan.conf    # LAN mode's server: TLS on port 443 (#26)
│   ├── locations.conf    # Routes /api/ to API, / to UI; shared by both
│   ├── ollama-relay.conf.template # External-Ollama mode's relay to the host's Ollama (#966)
│   └── certs/            # Your own LAN mode certificate, if any (ignored by git)
├── exports/              # Export packages land here (bind mount)
├── references/           # Your reference sources (bind mount with the references overlay)
├── docker-compose.yml
├── docker-compose.lan.yml # LAN mode, opt-in (#26)
├── docker-compose.query-only.yml # Query-only mode, opt-in (#670)
├── docker-compose.external-ollama.yml # External (native) Ollama, opt-in (#673)
├── docker-compose.anthropic.yml # Hosted Claude as the answer model, opt-in (#1105)
├── docker-compose.references.yml # Exact references, opt-in (#1107)
└── docker-compose.telemetry.yml # Optional telemetry Collector, opt-in (#285)
```

## Exporting and importing a RAG

> In the web UI this is the **Transfer** page, with a help page at
> **/help/transfer** that explains the whole process. That page is generated from
> the same templates as the `README.md` inside every package, so it cannot drift
> from what actually ships.


A collection can be exported as a single portable package, encrypted by default
(`.tar.gz.age` with its key file) — its chunks and vectors, the settings it was
tuned with, a standalone query script, and (when the originals were retained)
the source documents themselves.

```bash
# start an export (encrypted to a new key by default)
curl -b ~/.rag-session -H 'Origin: http://localhost:8080' -X POST http://localhost:8080/api/export \
  -H 'Content-Type: application/json' \
  -d '{"collection": "Policies"}'

# poll it
curl -b ~/.rag-session http://localhost:8080/api/export/job/<job_id>

# list what is in ./exports
curl -b ~/.rag-session http://localhost:8080/api/packages
```

The package lands in `./exports/` on the host, named
`ragpkg-<collection>-<timestamp>-<id8>.tar.gz.age`, with its key file
`ragpkg-<collection>-<timestamp>-<id8>.tar.gz.age.key` beside it. Every package
carries its own `README.md` explaining what it contains, how to import it and how
to run its `retrieve.py`.

Three things worth knowing before you move one:

- **Packages are encrypted by default, each with a new key** (#676). Download the
  key file with the package and store it apart from it ([Encrypting a
  package](#encrypting-a-package)). A passphrase is the alternative, and an
  unencrypted package is an explicit opt-out that LAN mode refuses. A
  `with-sources` package contains the original documents byte for byte: treat an
  unencrypted `.tar.gz` as you would the corpus.
- **An export holds its collection's writer guard.** Chunks and original
  documents come from one point in time, so ingest, re-chunking and other writes to
  that collection wait until the export finishes, and gold-standard generation for
  it answers busy. Queries and other collections are not affected. Saved settings
  and gold-standard sessions can still change meanwhile, so the package's copies of
  them may be newer than its chunks.
- **The embedding model must match.** Vectors made by a different embedding
  model are meaningless in this vector space, not merely different, so import
  refuses the mismatch rather than warning about it.

`./exports/` is a bind mount so you can pick packages up directly. Its contents
are never included when you package the project with `package.sh` or
`package-offline.sh` — the directory ships, the corpus does not.

### Downloading a package, and when packages are deleted

A package left in `./exports/` is a whole collection at rest, so a package this
instance exported doesn't stay there (#677):

```bash
# download it (Developer or AI Engineer); -OJ keeps the package's own name
curl -b ~/.rag-session -OJ http://localhost:8080/api/packages/<filename>
```

On the Transfer page, **Download** is next to a finished export and next to the
package list.

- **A full download deletes it.** Once the last byte has gone out to your
  connection, the package is deleted from `./exports/`. An interrupted download
  keeps it, so you can try again; there is no resuming part-way.
  The server can't tell whether your end kept every byte, so check the file's
  size against `size_bytes` in `GET /packages` (or the Transfer page) and export
  again if it is short.
- **Otherwise it expires.** A package nobody downloads is deleted
  `EXPORT_RETENTION_HOURS` after its export finished (`docker-compose.yml`, 1 to
  720 hours, default 24; expiry can't be turned off). The sweep runs when the API
  starts and then every 15 minutes. `GET /packages` and the export's job status
  give the time as `expires_at` (UTC); the Transfer page shows it in your local
  time.
- **Copying it straight from the host folder** (for example to load it into a
  [query-only instance](#query-only-mode) on another machine) is fine, but the server can't see that
  copy: the package is still deleted after `EXPORT_RETENTION_HOURS`, so copy it
  before then.
- **Busy packages wait.** While a package is being imported or downloaded,
  another download of it answers `409 PACKAGE_BUSY`, and the sweep leaves it
  until its next run.
- **Only packages exported here.** When an export finishes, its package's name
  and finish time are recorded in the `ingest_uploads` volume. A package you
  copy into `./exports/` to import is never recorded: it can be downloaded, but
  neither a download nor the sweep deletes it. Packages already in `./exports/`
  before this version aren't recorded either; delete them by hand once you no
  longer need them.
- **A key file follows the same rules on its own** (#676). `GET
  /packages/<package>.key` downloads it, and a full download deletes the key file
  and only it: downloading the package doesn't delete its key, and downloading
  the key doesn't delete the package. Expiry deletes whichever of the two is still
  there. The key file is served only when it was exported here, under its
  package's access rule. `GET /packages` doesn't list key files; each package's
  `key_on_server` says whether its key is still there, and the export's job
  status names its `key_filename`.
- Each download is audited as `package.download` (a `HEAD` with `head: true`)
  and each deletion as `package.delete`, with the reason (`downloaded` or
  `expired`).
- The download follows the listing's access rule: a package of a restricted
  collection you can't use is left out of the listing and answers
  `404 PACKAGE_NOT_FOUND`, as a missing one does. An encrypted package names no
  collection itself, so one exported here follows the collection recorded when
  it was exported (#794); one recorded before this version, with no collection,
  is listed and served to AI Engineers only. An encrypted package copied in to
  be imported can be downloaded by any Developer; its content stays encrypted.
- Because a download can delete the package, a download sent with the session
  cookie from another origin of the same site (another port on the same host)
  is refused `403 CROSS_ORIGIN_REFUSED`: the browser says so in
  `Sec-Fetch-Site`. The Transfer page's **Download**, a URL typed into the
  address bar, `curl` and service keys are not affected.

### Encrypting a package

Every export is encrypted unless you turn it off (#676). `POST /export` takes
`encryption`, and the Transfer page offers the same three choices:

| `encryption` | Transfer page | The package |
|---|---|---|
| `"key"` (the default) | **New key (recommended)** | encrypted to a new X25519 key made for this package alone; the key goes to a separate key file |
| `"passphrase"` | **Passphrase** | encrypted with the `passphrase` you send (12 to 1024 characters) |
| `"none"` | **Not encrypted** | a plain `.tar.gz`; refused `400 ENCRYPTION_REQUIRED` in LAN mode, where the Transfer page doesn't offer it |

Left out, `encryption` is `"passphrase"` when the request has a `passphrase` and
`"key"` when it doesn't, so a request written before 1.3.1 with a passphrase
works as before. `"passphrase"` without a passphrase, or a passphrase with
`"key"` or `"none"`, is refused `422`.

**A new key (the default).** The package is written as `ragpkg-...tar.gz.age`, an
[age](https://age-encryption.org) file encrypted to a key generated for it, and
the key is written to `ragpkg-...tar.gz.age.key` beside it with mode 0600, in
age's own key file format. The key exists nowhere else: it is never logged,
stored or returned, except in that file and its download. On the Transfer page a
finished export shows **Download key** first, with the package's **Download**
after it; with `curl`, the job status names the `key_filename`:

```bash
curl -b ~/.rag-session -OJ http://localhost:8080/api/packages/<filename>.key
```

The key file can be downloaded once: a full download deletes it from the server,
and it can't be recovered. Store it apart from the package, since anyone with
both can read the collection. `age -d -i <filename>.key <filename>` opens the
package as well as import does. On a Linux host the key file in `./exports/` is
owned by root (the API runs as root), so download it rather than copying it from
the folder.

**A passphrase.**

```bash
curl -b ~/.rag-session -H 'Origin: http://localhost:8080' -X POST http://localhost:8080/api/export \
  -H 'Content-Type: application/json' \
  -d '{"collection": "Policies", "passphrase": "<a long passphrase>"}'
```

The package is then written as `ragpkg-...tar.gz.age`: an age file encrypted with
that passphrase (scrypt).

Either way the archive is encrypted as it is written, so it is never held in memory and no
unencrypted archive is written. While the export runs, the package's files are
staged unencrypted only inside the container, in a work folder on the API's
upload volume, never in `./exports/`; that folder is removed when the export
ends (or at the next start-up if the API was killed).
A passphrase package's import needs the same passphrase, and `age -d` opens the
file as well. Import accepts a scrypt work factor of at most 20 (about 1 GiB of memory to derive the
key) and refuses a higher one as `DECRYPT_FAILED` before deriving anything; age's
own default, 18, which export uses, is well within it. The
passphrase is never stored, logged or returned, and it can't be recovered: send it
by a different channel than the file. Once a package is decrypted or imported, its
contents are plaintext again on that machine.

To import one, drop the package into `./exports/` on the target machine (a
package copied in like this is never expired, and a download doesn't delete it)
and:

```bash
curl -b ~/.rag-session -H 'Origin: http://localhost:8080' -X POST http://localhost:8080/api/import \
  -H 'Content-Type: application/json' \
  -d '{"filename": "ragpkg-policies-...tar.gz", "on_conflict": "abort"}'

curl -b ~/.rag-session http://localhost:8080/api/import/job/<job_id>
```

An encrypted package needs its secret in the same request; its age header says
which. A package encrypted with a key takes the text of its key file as `key`,
which is never stored, logged or returned (the key file itself stays wherever you
keep it):

```bash
jq -n --rawfile key ragpkg-policies-...tar.gz.age.key \
  '{filename: "ragpkg-policies-...tar.gz.age", on_conflict: "abort", key: $key}' |
curl -b ~/.rag-session -H 'Origin: http://localhost:8080' -X POST http://localhost:8080/api/import \
  -H 'Content-Type: application/json' -d @-
```

A passphrase package takes `"passphrase": "..."`. The refusals, all before any
job starts:

| Refusal | When |
|---|---|
| `400 KEY_FILE_REQUIRED` | a key package without `key` (a passphrase alone included) |
| `400 KEY_FILE_INVALID` | `key` isn't the text of an age key file (one `AGE-SECRET-KEY-1...` line) |
| `400 PASSPHRASE_REQUIRED` | a passphrase package without `passphrase` (a key alone included), or an encrypted file whose header can't be read and no secret |
| `400 KEY_FILE_NOT_EXPECTED`, `400 PASSPHRASE_NOT_EXPECTED` | a secret sent for an unencrypted package |
| `422` | both `key` and `passphrase` |

A wrong key or passphrase, or a damaged encrypted file, fails the import job with
`DECRYPT_FAILED` (`error_detail.reason` `key` or `passphrase`) before anything is
touched.

`on_conflict` is required and has no default, because the wrong choice can
delete a collection:

| Value | Behaviour |
|---|---|
| `abort` | fail if a collection of that name already exists |
| `rename` | import alongside it as `<name>_imported_<id8>` |
| `replace` | overwrite it — but only after the incoming package has been proven to import cleanly. A failure before the existing collection is deleted leaves it as it was; a failure while the final copy is being built can leave the name missing or partial, with the incoming data kept in a recovery collection named in the error (`recovered_as`) |

The package is validated before anything touches the database: the archive must
be readable, the format understood, every digest must match, and the embedding
model must be the one this instance runs. Chunk UUIDs are preserved, so
gold-standard sessions keep pointing at the right chunks after the move.
Retained-source indexes and blobs are validated before the embedding check;
invalid source metadata fails with `PACKAGE_CORRUPT` before any live mutation. So
does a chunk whose `source_sha256` names a source the package doesn't carry
(#509). Packages from older exports that skipped a missing source blob are refused
this way; export the collection again.

Evaluation-session metadata is also validated before importing models or
changing a collection. Invalid session JSON, identities or schemas fail the
import with `PACKAGE_CORRUPT`, naming the sidecar; they are not silently skipped.
The package's retrieval, chunking and answer settings are checked at the same point:
settings the API wouldn't save fail the import with `PACKAGE_CORRUPT`, naming
`retrieval_config.json`, `ingest_config.json` or `answer_config.json`. A rag-docker
version from before answer settings imports such a package and ignores them, so
the collection answers there without its rules. A [reference source](#exact-references)
the settings name isn't in the package and isn't checked: questions are refused until
its file is on the target too. Chunk sizes saved before the
current 50-6000 bounds are still imported as they are.

Answer settings change every answer of the imported collection. When a package
brings some, the finished import's notes say so, without their text; read them
with `GET /api/answer/config/<collection>`, above all in a package from someone else.

### Carrying the models too

By default a package assumes the target machine already runs the same embedding
model — and import refuses if it does not, because vectors from another model are
meaningless rather than merely different. For a machine that has never pulled
anything, export with the models included:

```bash
curl -b ~/.rag-session -H 'Origin: http://localhost:8080' -X POST http://localhost:8080/api/export \
  -H 'Content-Type: application/json' \
  -d '{"collection": "Policies", "include_models": true}'
```

That takes the package from roughly 80 KB to ~5.2 GB, because it carries the
embedding model and the answer LLM as Ollama's own manifest and blob files (never
the build LLM). On import,
a model already present is left alone, provided its files match their checksums;
a missing one is installed from the package and verified before the collection
is built. With an external Ollama ([External Ollama (native)](#external-ollama-native))
nothing is installed: export with models is refused with `MODELS_NOT_EXPORTABLE`,
and an import checks the models through Ollama and names the `ollama pull` for a
missing one. If the embedding model is present but damaged, the import fails
`MODEL_INTEGRITY_FAILED`: restore or re-pull it, then import again. The models are
content-addressed, so what lands on the target is byte-identical to what produced
the vectors.

### Tuning an imported collection

Once a collection is in, it can be rebuilt in place:

```bash
# re-split the original documents differently (needs with-sources)
curl -b ~/.rag-session -H 'Origin: http://localhost:8080' -X POST http://localhost:8080/api/tune/rechunk \
  -H 'Content-Type: application/json' \
  -d '{"collection": "Policies", "chunking_strategy": "fixed", "chunk_size": 600}'

# regenerate vectors, leaving chunk boundaries alone
curl -b ~/.rag-session -H 'Origin: http://localhost:8080' -X POST http://localhost:8080/api/tune/reembed -d '{"collection": "Policies"}' \
  -H 'Content-Type: application/json'

# switch index type or distance metric, reusing the existing vectors
curl -b ~/.rag-session -H 'Origin: http://localhost:8080' -X POST http://localhost:8080/api/tune/reindex \
  -H 'Content-Type: application/json' \
  -d '{"collection": "Policies", "index_type": "flat", "distance_metric": "cosine"}'
```

`GET /api/tune/<collection>` says which of these the collection can do — a
`chunks-only` collection cannot be re-chunked, because the originals are not
there to re-split. Nor can a collection where a stored file has no single
retained original (a name uploaded more than once before re-ingesting replaced
its chunks, or a name whose chunks repeat a `chunk_index`), where a retained
original is missing from disk, or where no retained original has stored chunks,
so there is nothing to rebuild (#328). The same content uploaded under a second
name is re-chunked too, once for each name (#22).

Each rebuild verifies a staging copy before cutover. A failure before cutover
leaves the original collection, and the stale markers of its gold-standard
sessions, as they were; a marker that can't be rolled back leaves its session
historical, and Health reports it. A failure during final replacement can leave
its name missing or partial, with a retained recovery copy and historical
sessions. After cutover, stale marking is best-effort: a session whose file and
pending marker both can't be written is historical only until the API restarts.
Retained sessions can be loaded by ID. Historical export returns
`409 HISTORICAL_SESSION` until the user explicitly opts in.

**Gold-standard sessions are flagged, never deleted.** Re-chunking or re-embedding
changes which chunks exist, so any evaluation pairs built against the old ones no
longer describe what is stored; those sessions are marked `stale` with a reason
and a timestamp. They are not remapped onto the new chunks — a wrong remap
corrupts a baseline silently, which is worse than an honest flag. Deleting or
replacing a collection marks its sessions `orphaned` and reports how many.

## Verifying a change

```bash
bash scripts/verify/stack.sh run                  # everything, about 73 min plus start-up
RAG_SKIP_SLOW=1 bash scripts/verify/stack.sh run  # skip LLM work, ~8 min, start-up included
```

The plain run skips 15 checks and says so: 11 that restart containers (set
`RAG_ALLOW_RESTART=1` to run them) and 4 of optional modes, one each for
`--telemetry`, `--lan`, `--query-only` and `--external-ollama`. Run it in a full clone: the Weaviate upgrade suite (25) reads the last
release from
`origin/main`, which a `git clone --depth 1` of `develop` doesn't have.

Runs the acceptance criteria in this project's specifications — ingest,
retrieval, gold standard, export/import, tuning, and the UI in a real headless
browser — on a disposable verify project: the checkout is built as compose
project `rag-verify` on port 8081, with its own empty volumes, and removed after
the run. `stack.sh` doesn't build, start or stop your own stack, and only
reads its model volume, to copy the models. That guards against accidents,
not hostile code: a branch's scripts run on your host with full access to
Docker. Exits non-zero if any check fails, so it can gate a commit.

Every pull request to `develop` or `main`, and every push to `develop`, also
runs it in GitHub Actions, with `RAG_SKIP_SLOW=1` (`.github/workflows/verify.yml`,
the badge above). See "Continuous integration" in `scripts/verify/README.md`.
Pull requests to `develop` also run the [Security scans](#security-scans).

These are integration tests on purpose. Every defect this project has produced
was invisible to a unit test of the same function: a parser dependency missing
from the image, an endpoint returning 200 where it should have refused, vectors
surviving a vectorizer. See `scripts/verify/README.md`.

## Security scans

Every pull request to `develop`, and every push to `develop`, also runs free
security scans (`.github/workflows/security-scan.yml`, #1230). They need no
account, key or paid tool, and they are not required checks yet: the first
scan's High and Critical findings are in a baseline while they are triaged in
their own issues.

One job per tool, so the failing check names the tool:

| Job | Tool | Checks |
|---|---|---|
| `semgrep` | Semgrep CE | the source, with the registry rules `p/default`, `p/python`, `p/javascript`, `p/typescript` and `p/dockerfile`, plus our own Compose rules in `.semgrep/compose-rules.yml` |
| `osv-scanner` | OSV-Scanner | known vulnerabilities in `api/requirements.txt`, `mcp/requirements.txt` and `ui/package-lock.json` |
| `gitleaks` | gitleaks | committed secrets in the whole git history |
| `trivy-fs` | Trivy | known vulnerabilities in the lock files and misconfiguration in the Dockerfiles |
| `trivy-image` | Trivy | known vulnerabilities in the `api` and `ui` images, built in the job |

**What fails a job.** Only new High or Critical findings, those not in the
baseline (below), judged by
`scripts/security_gate.py`: a Semgrep rule of severity `ERROR`, `HIGH` or
`CRITICAL`; an OSV vulnerability with a CVSS score of 7.0 or more, or rated
`HIGH` or `CRITICAL` by its advisory when it has no score; any gitleaks
finding; a Trivy vulnerability or failed misconfiguration rated `HIGH` or
`CRITICAL`. Lower findings are reported and don't fail anything.

**The baseline.** `.github/security-baseline.json` lists the High and
Critical findings the first scan found (run 53006658872), so they don't fail
every pull request while their issues are open. It maps each tool to a sorted
list of keys, and a finding whose key is listed passes. A key uses ids that
stay put, never a line number, so a known finding that only moves still
matches:

| Tool | Key |
|---|---|
| Semgrep | `<rule id> <path>` |
| OSV-Scanner | `<advisory id> <package> <lock file>`, one per alias; any one matches |
| gitleaks | `<rule> <path> <commit SHA>`, so a new secret in a new commit still fails |
| Trivy vulnerability | `<vulnerability id> <package>` (the image target carries the base OS version, so it is left out) |
| Trivy misconfiguration | `<check id> <file>` |

The baseline should only shrink. A pull request that fixes a baselined
finding removes its keys in the same change. Adding a key is an exception,
like an ignore: it needs review, and the pull request says why the finding
can't be fixed or ignored instead. Each job's log gives the number of
findings the baseline matched.

**Compose files.** Trivy has no Compose checks, and the registry's Compose
rules need a top-level `version:` key that our files don't have, so
`.semgrep/compose-rules.yml` checks the `docker-compose*.yml` files: a
privileged service, a mounted Docker socket, a service without
`no-new-privileges:true`, and seccomp or SELinux turned off. Its rules are
`MEDIUM`, so they are reported, never gated.

**Reading findings.** A failing job's log lists the new findings it failed on.
Every finding, at every severity, is uploaded as SARIF: on a pull request in
its code-scanning check, and under Security, Code scanning (one category per
job). Each run also keeps the SARIF (and JSON) report as an artifact named
`security-scan-<job>`, for anyone without Security access.

**Suppressing a finding.** Use the narrowest ignore, always with the reason
next to it, and only once its issue has decided the finding is a false
positive:

| Tool | Ignore |
|---|---|
| Semgrep | a `nosemgrep: <rule-id>` comment on the line, with the reason |
| OSV-Scanner | an `[[IgnoredVulns]]` entry with `id`, `reason` and an `effectiveUntil` date in an `osv-scanner.toml` next to the lock file it applies to (for example `ui/osv-scanner.toml`) |
| gitleaks | the finding's fingerprint in `.gitleaksignore`, with a `#` comment giving the reason |
| Trivy | the ID in `.trivyignore`, with a `#` comment giving the reason |

**Pins.** The actions are pinned to commit SHAs, which Dependabot moves (its
`github-actions` entry). The tools are pinned by hand in the workflow: Semgrep
by image digest, and OSV-Scanner, gitleaks and Trivy by release version and
the sha256 the release publishes, checked before they run. To move one, change
the version and its sha256 together, from the release's checksums file.

## Dependency management

Both services pin their dependencies, so a rebuild six months from now installs the same versions as today.

**Python (`api/`)** — `requirements.in` holds the direct dependencies; `requirements.txt` is the generated lock with all packages pinned — direct dependencies plus their transitive dependencies — and is what the Dockerfile installs. To change a dependency:

Follow the resolve-against-current-image procedure at the top of
`api/requirements.in`: resolve changes with `pip install --dry-run --report`,
update the sorted lock with the resolved pins, rebuild, then compare the image's
`pip freeze` (excluding torch/torchvision) against the lock. Editing the input
and rebuilding alone does not resolve changes because Docker installs the lock.

`LC_ALL=C` keeps the ordering stable across machines, so re-locking produces a clean diff instead of a reshuffle.

`torch` and `torchvision` are deliberately excluded from the lock — they are installed from the PyTorch CPU index in `api/Dockerfile`, and their `+cpu` local versions are not published on PyPI. Do not add them to `requirements.txt`.

**Node (`ui/`)** — `package-lock.json` is committed and `npm ci` installs from it exactly. Regenerate with `npm install --package-lock-only` after editing `package.json`.

**Docker images** — Weaviate and Ollama are updated by hand: Dependabot ignores `semitechnologies/weaviate` and `ollama/ollama` (the reasons are in `.github/dependabot.yml`), so no automatic notice of their security releases arrives. At each release plan, check [Weaviate's releases](https://github.com/weaviate/weaviate/releases) for security fixes. A Weaviate bump's full verify run (`bash scripts/verify/stack.sh run`, without `RAG_SKIP_SLOW`) includes suite 25, which starts the release's Weaviate (the tag on `main`) on a throwaway volume and upgrades it to the new pin (`scripts/verify/README.md`, #805).

## MCP server (parked)

An MCP server exposing the RAG lifecycle as tools is **built and tested but not
wired in**. It has no compose service, is not in the offline bundle, and nothing
in the stack depends on it.

The source is preserved in `./mcp` (16 files, 15 tools, all 16 acceptance
criteria passed) and the design in `MCP_ANALYSIS.md`, `MCP_SPECIFICATIONS.md` and
`MCP_IMPLEMENTATION.md`.

To bring it back: restore the compose service recorded in
`MCP_IMPLEMENTATION.md` §7, add `rag-docker-mcp:latest` to the `IMAGES` array in
`package-offline.sh`, then `docker compose build mcp`. That alone is not
enough: its API client (`mcp/ragclient.py`) sends no credentials, and since
1.2.0 every API route except `/health`, `/auth/status` and the login routes
needs a session or a service key, so its other calls would be refused
`401 AUTH_REQUIRED`. Bringing it back also needs a code change so that the
client authenticates ([Service keys](#service-keys)).

`./ingest-inbox/` is kept for the same reason: the MCP server's compose service
in `MCP_IMPLEMENTATION.md` §7 mounts it read-only for file ingestion. No compose
file in the stack mounts it now, and nothing else uses it.


## Moving to another Mac

There are two ways to move this project, depending on whether the target Mac has
internet access.

| | `package.sh` | `package-offline.sh` |
|---|---|---|
| Archive size | ~1.3 MB | **~7.7 GB** |
| Contains | source only | source + all 5 images + the backup scripts' age image + model weights |
| Target needs internet | **yes** (~11–13 GB downloaded) | **no** |
| First-run time on target | 15–25 min (downloads + build) | a few min (decompress + load only) |
| Docker disk on target | 20 GB, plus the size of your document corpus | about 15 GB used (allow 20 GB; no build cache needed), plus the size of your document corpus |

Use the offline bundle for an air-gapped machine, a slow link, or to guarantee the
target gets byte-identical images rather than rebuilding them.

### Option A — source package (target has internet)

The project ships as source. Docker images, the Weaviate index and the Ollama
model weights are **not** in the archive — they are rebuilt or re-downloaded on
the target machine.

#### 1. Package it

```bash
bash package.sh              # writes rag-docker.zip (~1.3 MB)
```

The zip holds exactly the files git tracks in the current commit (`HEAD`), built
with `git archive`. Untracked and ignored files never go in (`.env` files,
`node_modules/`, offline tars, previous archives, `dev-docs/`, the untracked
parts of `.claude/` such as local settings and worktrees, the contents of
`ingest-inbox/`, `exports/` and `references/`), and neither do uncommitted changes, so commit
first. The project skills tracked under `.claude/skills/` do go in. Run it in a
git checkout of the project, with `bash package.sh`, not `./package.sh`, so it
does not depend on its own executable bit.

#### 2. What the target Mac needs

| Requirement | Value |
|---|---|
| Hardware | Apple Silicon (arm64) |
| Docker Desktop | installed and running, Engine 28.0.0+ |
| Docker disk | 20 GB minimum, 32 GB recommended, plus the size of your document corpus ([Storage requirements](#storage-requirements)) |
| Docker memory | 12 GB, plus 2 GB swap (llama3.1:8b is ~6 GB resident) |
| Free host port | 8080 |
| Network | ~11–13 GB downloaded on first run |

No Python, Node, compiler or model files are needed on the target machine. Everything is built inside Docker.

#### 3. Start it

```bash
unzip rag-docker.zip -d rag-docker
cd rag-docker
docker compose up -d
```

First run pulls the base images, builds the api and ui images, then downloads the
two models — roughly 15–25 minutes on a fast connection, and almost entirely
network-bound. The model pull is the long pole and resumes if interrupted. Watch
it with `docker compose logs -f ollama`, then open <http://localhost:8080>. See
[First run timeline](#first-run-timeline) for the breakdown.

#### Why this reproduces cleanly

- **Both dependency sets are locked** — `ui/package-lock.json` and the pinned `api/requirements.txt`, so the new machine resolves the same versions rather than whatever is current.
- **No image is pinned to an architecture**, so arm64 variants resolve natively on Apple Silicon.
- **torch comes from the PyTorch CPU index**, which publishes linux/aarch64 CPU wheels — no CUDA packages and no GPU assumption.
- **Every bind mount in `docker-compose.yml` is relative** to the project directory, so the archive works from any path.
- **The Ollama entrypoint runs via `bash`**, so it does not depend on the executable bit surviving the zip.
- **Weaviate's cluster identity is pinned** with `CLUSTER_HOSTNAME`, so it survives container recreation instead of failing on the second `docker compose up`.
- **The api and ui services carry explicit `image:` tags**, so image names do not depend on the extracted folder name.

### Option B — offline bundle (target has NO internet)

Build the bundle on a machine where the stack already works and the models have
been downloaded:

```bash
bash package-offline.sh              # writes rag-docker-offline.tar (~7.7 GB)
```

Its source tree is the same as `package.sh`'s: the files git tracks in the
current commit, so run it in a git checkout too. It runs `docker save` on all
five images (~2.5 GB compressed), and on the small age image that
`scripts/backup.sh` and `scripts/restore.sh` run in (built first if this machine
doesn't have it, which needs the network), and exports the
Ollama model weights from the `ollama_models` volume (~5.2 GB). Expect a few
minutes; saving the image layers is the slow part. It stops if the volume doesn't
hold every model the stack pulls (an install from before 1.2.1 may hold only
phi3.5): start the stack once so the missing model downloads, then run it again.
It exports the whole volume, so a model left in it, such as phi3.5, goes into
the bundle too; see [Upgrading to 1.2.1](#upgrading-to-121-the-new-answering-model)
to remove it first.

Move the file to the target Mac, then:

```bash
tar xf rag-docker-offline.tar
cd rag-docker
bash install-offline.sh
```

`install-offline.sh` loads the images, restores the model weights into the
project's volume, and runs `docker compose up -d --no-build`. Nothing is pulled
and nothing is compiled. The target needs only Docker Desktop, running with Engine 28.0.0 or newer.

**Requirements on the target:** Apple Silicon, Docker Desktop with Engine 28.0.0+, about 15 GB of Docker
disk used (allow 20 GB) plus the size of your document corpus, ~16 GB of free space on the host filesystem for the archive plus its
extraction, and port 8080 free. No Python, Node, compiler or network needed.

The bundle deliberately omits the Weaviate index and uploaded files — those are
created empty on first start. Only the model weights, which are expensive to
fetch, are carried across.

#### Verifying an offline install

```bash
docker compose exec ollama ollama list          # both models, no download
docker compose logs ollama | grep 'already present'
curl http://localhost:8080/api/health
```

The Ollama log should read `llama3.1:8b already present, skipping pull` — that
confirms the weights came from the bundle rather than the network.

## Troubleshooting

**UI shows "no collections" after ingest** — The collection must exist before ingesting. AI Engineers can create one on the Collections page; Developers can use the **+ New** button on the Import page. The list shows only the collections your account may use, so one that another account created can be missing: an AI Engineer grants access with **Access** on the Collections page ([Who may use each collection](#accounts-and-roles)).

**`docker compose up -d` hangs on "Pulling" with no progress** — Docker's image pull has no built-in timeout; a dropped or stalled TCP connection sits silently with only a timer incrementing and no download bars. This is a Docker-level pull that happens before any application code runs, so the retry logic in `entrypoint.sh` cannot help here.

The fix is to pull each base image individually first, which shows real layer-by-layer download progress and can be safely interrupted and resumed:

```bash
docker compose down
docker pull semitechnologies/weaviate:1.40.2
docker pull nginx:1.29-alpine
docker pull ollama/ollama:0.3.14
```

Pull one at a time. Each shows per-layer progress bars (`Downloading 45MB/312MB`). If a pull stalls, Ctrl+C and re-run the same command — Docker resumes from where it stopped. Once all three images are cached locally, `docker compose up -d` skips the pulls entirely and proceeds to build the `api` and `ui` images.

If `docker pull` itself hangs with no output at all (not even layer names), Docker cannot reach Docker Hub. Work through these steps in order:

**1. Confirm internet connectivity from the terminal:**
```bash
curl -I https://registry-1.docker.io
```
If this hangs, the network issue is upstream of Docker — check your connection before proceeding.

**2. Restart the Docker daemon:**
```bash
osascript -e 'quit app "Docker"'
sleep 5
open -a Docker
```
Wait for Docker Desktop to fully restart (the whale icon in the menu bar stops animating), then retry the pull.

**3. Test Docker's internal DNS:**
```bash
docker run --rm alpine ping -c 1 registry-1.docker.io
```
If this fails after Docker restarts, Docker's internal networking is broken — quit and reopen Docker Desktop again.

**4. Disconnect any active VPN** — VPNs frequently block Docker's connection to Docker Hub. Disconnect, retry the pull, then reconnect once all images are cached.

**Ollama health check is stuck after images are pulled** — The model download phase (`ollama pull llama3.1:8b` etc.) is in progress. Run `docker compose logs -f ollama` to watch. The health check gives the first download up to 30 minutes before it marks ollama unhealthy; if `docker compose up` stopped on that, run it again once the log reads `ollama: llama3.1:8b ready.` If the internet drops mid-download, the entrypoint script detects the stall via a 2-hour per-attempt timeout, kills the hung pull, and retries automatically up to 5 times. Ollama resumes partial downloads so retries pick up where they left off.

**LLM answers are garbage or time out** — Answers come back in mixed scripts or as fragments of unrelated instructions, run to thousands of characters, or time out, while `/api/health/details` still reports the LLM as ok. Ollama's model runner has degraded; it does not recover on its own. Restart it with `docker compose restart ollama`; with an [external Ollama](#external-ollama-native), restart it on the host (the app, `brew services restart ollama` or `sudo systemctl restart ollama`). `scripts/verify/all.sh` checks for this before its LLM suites and stops with the same advice.

**Port 8080 already in use** — The proxy publishes on host loopback port 8080 (`docker-compose.yml`, the `proxy` service: `"127.0.0.1:8080:80"`). Set any free port in `docker-compose.override.yml`, for example `"127.0.0.1:9090:80"`, as [Local settings](#local-settings) shows, then run `docker compose up -d` and access the UI at `http://localhost:9090`. Keep the `127.0.0.1` host address and container port 80. In LAN mode the port is 443 on every interface instead; set `RAG_LAN_PORT` to use another (see [Sharing with your office](#sharing-with-your-office)).

**Other computers can't reach the workbench** — By default it answers only on the Docker host (`127.0.0.1`). To share it on your network, use LAN mode: see [Sharing with your office](#sharing-with-your-office).

**LAN mode doesn't start** — `docker compose -f docker-compose.yml -f docker-compose.lan.yml logs api tls-init` says why in one line: no enabled AI Engineer yet (create one in the default mode first), `AUTH_COOKIE_SECURE` not `true`, `RAG_LAN_HOSTNAMES` empty or holding something that isn't a name or address, or a `proxy/certs` key that doesn't match its certificate.

**Upload fails with "larger than the 512 MB limit" or HTTP 413** — The upload is over the proxy's limit (see [Configuration](#configuration)). The limit covers the whole request, so split a large batch into several uploads, or raise the limit. Before issue #21 the proxy used nginx's 1 MB default, so a 413 on an ordinary PDF means the proxy is running an old configuration: run `docker compose up -d --force-recreate proxy`.

**Build fails with `ERROR: Could not install packages due to an OSError: [Errno 28] No space left on device`** — Docker's virtual disk is full, not your host disk — the two are reported separately, and `df -h` on the host will look fine. A virtual disk of 8 GB or so cannot hold about 9.5 GB of images plus build cache, so the build runs out of room partway through `pip install`. Check the real numbers with:

```bash
docker system df                  # what Docker is holding
docker run --rm alpine df -h /    # free space inside Docker's VM
```

If the host has plenty of free space but the VM does not, raise **Docker Desktop → Settings → Resources → Virtual disk limit** to at least 20 GB (32 GB recommended) and rebuild. See [Storage requirements](#storage-requirements). Running `docker system prune -a` first is a stopgap that buys a few GB, but the build will fail again on the next clean rebuild if the limit stays that small.

**`npm ci` fails during the UI build with `EUSAGE ... can only install with an existing package-lock.json`** — `ui/package-lock.json` is missing. `npm ci` requires a lockfile by design and will not fall back to resolving from `package.json`. Regenerate it without installing anything locally:

```bash
cd ui && npm install --package-lock-only
```

Commit the resulting lockfile — it is what makes UI builds reproducible.

**Weaviate exits immediately with `could not open cloud meta store: bootstrap: context deadline exceeded`** — Weaviate 1.25 and later (the pinned 1.40.2 too) store Raft cluster state in the `weaviate_data` volume keyed by node identity. If that identity changes between runs, bootstrap fails and the container exits 1, which in turn aborts `docker compose up` with "dependency failed to start". `docker-compose.yml` pins `CLUSTER_HOSTNAME: 'node1'` to prevent this. If you have a volume created *before* that setting existed, its recorded identity no longer matches and you must reset it.

Resetting deletes the vector index, so make a backup first with `scripts/backup.sh` ([Backing up and restoring](#backing-up-and-restoring)). Then find the volume's real name: it is the project name, then `_weaviate_data`. This prints the project name (and only that: the full output of `docker compose config` can show secrets from `.env`):

```bash
docker compose config | grep '^name:'
```

Put that name in place of `<name>`. If you start the stack with `-f` files (LAN mode, for example), give the same ones to each `docker compose` command here:

```bash
docker compose down
docker volume rm <name>_weaviate_data
docker compose up -d
```

This discards ingested documents; re-ingest after it comes back up. The `ollama_models` volume is untouched, so models are not re-downloaded.

**`docker compose up -d` fails with `dependency failed to start: container rag-docker-weaviate-1 is unhealthy`** — Weaviate's start-up grows with the collection deletes in its Raft log since its last snapshot: each one costs a short wait before `/v1/.well-known/ready` answers. `docker-compose.yml` has Weaviate snapshot that log often (`RAFT_SNAPSHOT_THRESHOLD`, `RAFT_SNAPSHOT_INTERVAL`), so starts are usually quick. The slow ones are the first start after upgrading a volume that has no snapshot yet, which can take over two and a half minutes, and a start right after many collections were deleted. The health check allows 180 seconds for that (`start_period` in `docker-compose.yml`) before failures count, so this should be rare. If `up` still gives up, the api, ui and proxy are left stopped, but Weaviate keeps starting. Wait until `docker compose ps` shows weaviate as healthy, then run `docker compose up -d` again; it starts the rest.

**A healthcheck never passes and the service sits in `health: starting` forever** — Check that the probe binary exists in that image. The `ollama` image ships only the `ollama` binary and the `weaviate` image has busybox `wget` but no `curl`, so `curl`-based healthchecks can never succeed there. Only the `api` image installs `curl`. Verify with:

```bash
docker compose exec <service> sh -c 'command -v curl wget'
```

**Queries time out, or `httpx.ReadTimeout` appears in the api log** — Almost always memory. llama3.1:8b is ~6 GB resident, so on a Docker allocation below the recommended 12 GB the model can be evicted and reloaded between calls and generation never completes. Note the Ollama healthcheck cannot detect this: it runs `ollama list`, which succeeds while generation is wedged.

Check what Docker actually has, and what is loaded:

```bash
curl -s -b ~/.rag-session http://localhost:8080/api/health/details   # resources.memory (Developer or AI Engineer login)
docker compose exec ollama ollama ps          # "Stopping..." means thrashing
```

With an [external Ollama](#external-ollama-native) the LLM isn't in Docker: run `ollama ps` on the host, and see `resources.ollama_loaded` for what else is loaded.

Raise it in **Docker Desktop → Settings → Resources → Memory**, then restart Docker. If the daemon does not come back, quit Docker fully (check no `com.docker.backend` process survives) before relaunching — a stale backend can leave the VM unreachable.

**API returns 404 for a collection** — Weaviate **capitalises the first letter** of a collection name and leaves the rest untouched, so the name you create is not always the name you read back. Everything after the first character is case-sensitive. Measured against Weaviate 1.39.4, an earlier version than the pinned 1.40.2:

| You send | Result |
|---|---|
| create `myDocs` | stored and listed as **`MyDocs`**; the API answers `MyDocs` |
| reference `myDocs` | accepted — the first letter is normalised for you |
| reference `MyDocs` | accepted — the stored name |
| reference `mydocs` | **404 `COLLECTION_NOT_FOUND`** — interior case must match |
| reference `MYDOCS` | **404 `COLLECTION_NOT_FOUND`** |

So a lowercase first letter is fine, but `mydocs` will not find `MyDocs`. The API applies the same rule to every collection name it receives, so the collection's settings, retained originals, gold-standard sessions and query metrics are all kept under `MyDocs` whichever of the two spellings you use (#372). State saved under a lowercase-first spelling before that change is not migrated: re-ingest the documents and save the settings again to put them under the stored name. If you get a 404 for a collection you are sure exists, run `curl -b ~/.rag-session http://localhost:8080/api/collections` (logged in as in "Calling the API from the command line") and copy the name exactly as listed.

A collection your account may not use answers the same **404 `COLLECTION_NOT_FOUND`** and isn't in that list. An AI Engineer grants access with **Access** on the Collections page ([Who may use each collection](#accounts-and-roles)).

To check the behaviour yourself without waiting on the LLM, use the ingest endpoint — it validates the collection name and returns immediately:

```bash
curl -s -b ~/.rag-session -H 'Origin: http://localhost:8080' -X POST http://localhost:8080/api/collections \
  -H 'Content-Type: application/json' -d '{"name":"myDocs"}'
curl -s -b ~/.rag-session http://localhost:8080/api/collections      # -> "MyDocs"
curl -s -b ~/.rag-session -H 'Origin: http://localhost:8080' -o /dev/null -w '%{http_code}\n' -X POST http://localhost:8080/api/ingest/upload \
  -F 'collection=mydocs' -F 'files=@/dev/null;type=text/plain'   # -> 404
```

Overlap uses exact character windows, including internal whitespace-only windows, so boundaries can split words. Per-file limits are 10,000 chunks and 10 million parsed characters; overlap also caps duplicated output at 10 million characters. At default 1000/200 sizing, more than 8,000,200 characters exceeds the window limit. A file over these limits is not refused: it is stored as parts `<name> (part 1)`, `<name> (part 2)` and so on, each inside them (JSON and JSON Lines between records, text between paragraphs, a CSV between rows with its header in every part, the header counted in every part's size; a CSV whose header is over half a part fails instead of being split). A split file may store at most ten times its own size in chunk text, overlap and repeated headers included; over that it fails whole, the job lists it under `split`, and uploading the name again replaces every part (#621). One JSON or JSON Lines record over 10 million characters, or over 10,000 chunks on its own, still fails, because a record is never split. These limits bound the work per part independently of the upload byte limit.

## Optional backend telemetry

The API includes a private OpenTelemetry SDK lifecycle (#282), disabled by
default. Request and worker tracing (#283), operational metrics and correlated
logs (#284) and an optional local Collector (#285) are described below.
Existing application logs are not bridged to OTLP: they retain their existing
content and behavior, and the policy below applies only to OTLP.

To enable it, set these variables in the **API container**: with the overlay
`docker-compose.telemetry.yml`, which also adds a local Collector
([Optional local Collector and offline acceptance
(#285)](#optional-local-collector-and-offline-acceptance-285)), or with your own
Compose override or deployment environment. Compose does not automatically pass
host variables through. This repository supplies no external destination or
secret.

| Variable | Default / accepted values |
|---|---|
| `RAG_OTEL_ENABLED` | `false`; exact `true` or `false` |
| `RAG_OTEL_ENDPOINT` | Required when enabled; HTTP(S) origin, e.g. `http://collector:4318`; no userinfo, path, query or fragment |
| `RAG_OTEL_PROTOCOL` | `http/protobuf` only; gRPC is rejected |
| `RAG_OTEL_HEADERS_FILE` | Optional mounted UTF-8 JSON regular file containing `Authorization` and/or `X-Api-Key`; max 8 KiB, max 2 KiB per value |
| `RAG_OTEL_CA_FILE` | Optional mounted PEM CA bundle (a regular file) for an HTTPS endpoint; max 1 MiB; replaces the bundled roots |
| `RAG_OTEL_SERVICE_NAME` | `rag-api` |
| `RAG_OTEL_SERVICE_VERSION` | `1.5.2` |
| `RAG_OTEL_ENVIRONMENT` | `development` |
| `RAG_OTEL_TRACES`, `RAG_OTEL_LOGS`, `RAG_OTEL_METRICS` | Each `true`; exact booleans |
| `RAG_OTEL_SAMPLE_RATIO` | `1.0`; finite 0–1, root-independent ratio sampling |
| `RAG_OTEL_QUEUE_SIZE` | `256`; integer 1–4096 per trace/log queue |
| `RAG_OTEL_BATCH_SIZE` | `64`; integer 1–512, no larger than queue |
| `RAG_OTEL_TIMEOUT_MS` | `1000`; integer 100–10000 per transport attempt |
| `RAG_OTEL_INTERVAL_MS` | `5000`; integer 1000–60000 for batching/metric export |
| `RAG_OTEL_SHUTDOWN_MS` | `3000`; integer 100–30000 per lifecycle call |

Service metadata is explicitly operator-selected public telemetry data: use
non-sensitive identifiers (1–64 ASCII letters, digits, dots, underscores or
hyphens, starting with a letter/digit). Do not put customer names or secrets in
these fields. Headers belong in an uncommitted mounted secret file, never in
service metadata. Credential headers require HTTPS, including loopback destinations;
HTTP is accepted only without credentials. Header names are case-insensitive and
duplicate names (including repeated JSON keys) are rejected. Exporter transport ignores ambient proxies/netrc and uses TLS
verification; redirects are refused. TLS verification trusts the bundled roots,
or, when `RAG_OTEL_CA_FILE` is set, only the certificates in that file, for a
collector behind a private CA; to trust both, put both in the file. The file is
checked once at startup (it must exist, be a regular file, be readable, be at
most 1 MiB and load as a CA bundle) and requests re-reads it on new connections. It requires an
HTTPS endpoint. An enabled runtime rejects a process-level
`OTEL_SDK_DISABLED` value that the SDK recognizes as true (case-insensitive,
ignoring surrounding whitespace), before reading secrets or creating exporters.
Remove that setting or set it to false to enable RAG telemetry. Explicit bootstrap
configuration mappings cannot override this process-level conflict. Disabled RAG
telemetry remains a no-op regardless of that setting. The runtime never mutates
the process environment. Other `OTEL_*` variables are not a supported
configuration interface for this private runtime.

Disabled mode creates no providers, workers or exporters and does not read the
secret or CA file. Invalid enabled configuration fails API startup with field-only
errors. No global OTel provider or root logging handler is installed. Manual
request, worker and dependency instrumentation uses `app.state.telemetry.tracer`,
`.logger` and `.meter`, with `force_flush()` and `shutdown()` for lifecycle.
Raw SDK providers are internal implementation details and are not part of the
supported runtime API. This encapsulation is not a security boundary against
Python private-state access.

Before trace/log queueing and again at the final protobuf transport boundary,
the runtime drops arbitrary text and rebuilds queued scope/resource metadata,
context and log limits without retaining exception objects. The runtime logger
copies supplied plain records and both wrapper layers before SDK normalization
or exception expansion, preserving caller-owned inputs. Keyword emission is
also supported. Approved string attributes are snapshotted before SDK delegation;
forbidden mutable values are discarded rather than recursively copied. Callers
must not mutate mappings during snapshot construction. Non-mapping attributes
become empty. Every form receives fixed limits before SDK processing (16
attributes, 128 characters); ambient log or general attribute limits cannot
truncate approved values or cause emission errors. Wire resources contain
only the three explicit
service fields; scope is `rag.telemetry`. Request names use the fixed registered
HTTP method and route template, with `rag.request` for unmatched routes. Dynamic
path values and query strings are never recorded. Other names are finite
`rag.*` operation/stage names and `ollama.*` / `weaviate.*` dependency names
listed in `api/services/telemetry.py`; unknown names become `rag.operation`.
Attributes are finite operation, outcome (ok/error/cancelled/partial), error type
(timeout/connection/validation/internal), registered method-and-route,
HTTP status class (1xx–5xx or unknown), method, dependency and tuning operation values. Raw exception messages,
job/session identifiers, model names, customer names and content are excluded.
All other attributes, span events, trace state, status descriptions, log severity
text and arbitrary log bodies are removed. Only the fixed completion bodies
documented below survive; other bodies become `rag.operation`.
At most one link survives, containing only fixed-size nonzero trace/span IDs and
a sampled flag. Trace/span IDs remain correlation fields, never authentication.
The operational metric allowlist and finite dimensions are documented below.
The private meter validates values before SDK aggregation; instrument-specific
views and the final export boundary enforce its schema. An explicit always-off
exemplar filter prevents original measurement attributes from entering SDK
exemplar reservoirs, even with ambient `OTEL_METRICS_EXEMPLAR_FILTER=always_on`.
Export removes arbitrary
descriptions and exemplars and preserves only fixed declared units. The original
dimensionless `rag.telemetry.check` remains a one-point synthetic schema probe.
All points in a metric are validated before admitting the record. Histograms
require at most 31 finite, strictly increasing boundaries, consistent bucket
totals and finite optional sum/min/max with min no greater than max. Invalid
records cannot reserve a name or consume valid metric capacity.
Do not pass content into instrumentation even though the exporter excludes it:
active SDK spans may retain inputs until completion.

The pinned SDK and OTLP HTTP exporter are version 1.45.2. Bounded batch queues
drop oldest pending records under load. Each export makes one HTTP attempt;
HTTP failures, redirects and network exceptions become fixed diagnostics with
no endpoint, headers or response body. No retries occur. Application work never
waits for export. Flush/shutdown wait at most the configured lifecycle deadline
and return whether processing completed, **not** proof of collector delivery.
A single daemon lifecycle worker per runtime continues cleanup after a timeout;
repeated calls reuse it. Requests timeouts cannot cancel OS DNS resolution or
force-stop a stalled system call, so a timed-out export may finish later. There
are no additional workers per record or per repeated lifecycle call. API cleanup
runs on both startup failure and normal shutdown. Collector provisioning and
end-to-end acceptance are in [Optional local Collector and offline acceptance
(#285)](#optional-local-collector-and-offline-acceptance-285).


### Request and worker tracing (#283)

Each request starts a locally sampled trace. One strictly valid version-00 W3C
`traceparent` can supply a correlation link; duplicated, malformed, oversized,
zero-ID and unsupported-version headers are ignored. Caller sampled flags do
not control local sampling. Valid flag bytes span 00–ff; only the sampled bit
is retained on the link. `tracestate` and `baggage` are ignored. Headers never
change application identity, permissions, service metadata or response headers.

Query spans cover reformulation, retrieval and synthesis. Ingest covers parsing,
chunking, storage and source retention. Export/import, tuning and gold-standard
generation/regeneration have operation spans and narrower stages. Explicit
Ollama and Weaviate spans surround application-owned calls, iterator consumption
and batch flushes. Weaviate-managed embedding remains part of its dependency
latency; the API cannot report an internal model span for that work.

At each job admission, the runtime and local parent span context are captured.
The worker starts its child span during actual execution, including raw executor
threads and async task/thread handoffs. This child may outlive its already-ended
request parent; it retains the same trace ID after the 202 response. Concurrent
jobs keep separate contexts, and thread context is restored after execution.
Application job/session IDs are not exported. Caught and partial failures mark
safe outcomes without changing existing responses or durable job accounting.

For HTTP requests, `http.status_class` uses only an observed response start. A
4xx still records `rag.outcome=error` but leaves the server span status unset;
a 5xx records the error outcome and sets the server span status to `ERROR`.

Tracing preserves existing shutdown and cancellation behavior. Cancelling a
waiter does not stop a running thread; that thread's span ends when its actual
work exits. Async cancellation and existing timeouts close their spans. The API
does not gain a worker drain, new retry or new deadline. Forced process death or
workers surviving telemetry shutdown can lose their final spans; traces are not
a durable execution ledger. Collector provisioning and end-to-end acceptance
are in [Optional local Collector and offline acceptance
(#285)](#optional-local-collector-and-offline-acceptance-285).


### Operational metrics and correlated logs (#284)

The private meter records executions independently of trace sampling or the
traces flag. No automatic HTTP/client instrumentation is installed. Request,
job and dependency measurements have separate denominators; nested stage spans
do not increment these counts. Every completed execution, including failure or
cancellation, contributes one count and one monotonic duration in seconds.

| Instrument | Type / unit | Finite dimensions |
| --- | --- | --- |
| `rag.api.requests` | Counter / `{request}` | `http.route`, `http.method`, `http.status_class`, `rag.outcome` |
| `rag.api.duration` | Histogram / `s` | Same as API requests |
| `rag.api.active` | UpDownCounter / `{request}` | `http.method` |
| `rag.dependency.calls` | Counter / `{call}` | `rag.dependency`, `rag.outcome` |
| `rag.dependency.duration` | Histogram / `s` | Same as dependency calls |
| `rag.dependency.errors` | Counter / `{error}` | `rag.dependency`, `error.type` |
| `rag.job.completed` | Counter / `{job}` | `rag.operation`, `rag.outcome` |
| `rag.job.duration` | Histogram / `s` | Same as job completions |
| `rag.job.active` | UpDownCounter / `{job}` | `rag.operation` |

Routes are the finite METHOD plus route-template strings in `ROUTES` in
`api/services/telemetry.py`, or `unmatched`. Raw paths are never dimensions.
Methods are GET, POST, PUT, PATCH, DELETE, HEAD, OPTIONS, TRACE, CONNECT or
`unknown`. Status classes are 1xx–5xx or `unknown` when no response start was
observed. Outcomes are `ok`, `error` or `cancelled`; partial job results count as
`error` and remain `partial` in logs and durable job status. HTTP 4xx/5xx count
as errors. Dependency errors exclude cancellation; their error type is
`timeout`, `connection`, `validation` or `internal`. Jobs cover ingest, export,
import, tuning and evaluation generation. Dependency operations are the finite
`ollama.*` and `weaviate.*` names in the same source registry. Iterator duration
for `weaviate.iterate` is the sum of time spent inside the underlying `next()`
pulls; it excludes caller processing between yields. One iterator contributes
one call count, while its `weaviate.iterate` trace span may cover the entire
consumption lifetime. Premature close is cancellation. Iterator construction
captures the originating runtime, parent span and job token; factory execution
and pulls remain lazy and rebind that context without leaking it across yields.
An unconsumed iterator emits
nothing. Model token usage is not available and is not invented.

Request status classes reflect only an observed `http.response.start`. An
exception before response start leaves the status class `unknown` while the
outcome is `error`; an exception after a 2xx response start retains that observed
2xx class and records the error outcome. A 4xx error leaves server-span status
unset, while a 5xx response sets it to `ERROR`; exceptions are not inferred to
be 5xx responses.

Histograms use explicit boundaries in seconds: 0.005, 0.01, 0.025, 0.05, 0.1,
0.25, 0.5, 1, 2.5, 5, 10, 30, 60, 300 (plus the implicit overflow bucket).
All valid finite series survive export regardless of the trace/log batch size.
Malformed, duplicate or excess points reject their entire metric record before
admission; later valid records remain eligible, including the same metric name.
Compatible same-name records merge their distinct approved series across scopes
and resources; repeated identities keep the first snapshot without summing.
Later records with incompatible kinds, temporality or monotonicity are rejected.
No valid disjoint series is truncated. SDK aggregation cannot
allocate a series for arbitrary values under permitted keys. Job IDs, user IDs,
collection names, filenames, prompts, raw exceptions and trace exemplars never
become metric dimensions.

Active instruments report process-local concurrency as the sum of increments
and decrements. They start at actual scope entry and settle at scope exit.
Cancelling a thread's waiter does not finish its running worker. A task cancelled
before execution has no started/completed measurement. Process death resets
active state and cannot synthesize historical completions. Existing job status
and `/metrics/latency` contracts are unchanged.

If an active-instrument SDK factory or update fails, its mutation state is
unknown. That entire active instrument is suppressed for the runtime lifetime,
including subsequent measurements and later wire exports. There is no retry or
invented reset; other instruments and completion logs continue. This sacrifices
active-instrument availability until restart, and does not reconstruct correct
concurrency or remove previously exported backend history or in-flight exports.
Local validation rejection does not suppress a healthy instrument.

The private `SafeMeter` is a restricted finite-schema interface. It supports
only the counter, histogram and up/down factories listed above. Unknown names
and wrong factory/name combinations return inert instruments; gauge and
observable factories are unsupported. It does not promise general SDK Meter
compatibility or arbitrary custom metrics.

Explicit structured completion logs use `rag.api.completed`,
`rag.dependency.completed` or `rag.job.completed` bodies, INFO for successful
work and WARN otherwise. Finite attributes carry outcomes and categories;
trace/span IDs correlate with the owning scope. Each job execution generates a
32-character random hexadecimal `rag.job_token`, inherited by its dependency
logs and restored after execution. This token is never a durable/application
job or session ID, metric dimension, authorization value or durable lookup key.
Concurrent jobs receive separate tokens. With tracing disabled, operation logs
still emit, with absent trace/span IDs. Logs can be disabled independently.
Existing application log messages are not forwarded to OTLP: exception text,
credentials, document content and arbitrary bodies remain excluded. Telemetry
measurement or logger failures do not change application results.

### Optional local Collector and offline acceptance (#285)

[Collector setup](telemetry/README.md) provides the explicit Compose overlay and
profile, private HTTP/protobuf receiver, bounded local diagnostics, optional OTLP
destination with runtime secret injection, and optional offline image packaging.
The default five-service stack still disables application telemetry. Collector
health is independent of API health. Run the full disposable suite both normally
and with `--telemetry` to exercise actual query/job exports, content exclusions,
concurrency, restart and receiver outages with measured overhead.
