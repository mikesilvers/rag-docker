# Security Policy

## Reporting a vulnerability

Please **do not** report security vulnerabilities in public issues, pull
requests, or discussions.

Report them privately through GitHub instead:

1. Go to the repository's **Security** tab.
2. Click **Report a vulnerability**.
3. Describe the issue, how to reproduce it, and the impact you expect.

You'll get a reply in the private advisory. Once a fix is ready, we'll publish
the advisory and credit you unless you'd rather stay anonymous.

## Supported versions

Releases are tagged with semantic versions (`v1.0.0` onward). Only the latest tagged
release receives security fixes; see the [latest release](https://github.com/mikesilvers/rag-docker/releases/latest). A reported vulnerability is
fixed privately in its advisory, and the fix is published with a release
alongside the advisory.

## Scope

This platform is built to run locally. Its API requires an account for every
request but `/health` and the login (#25) and, only when you turn it on,
anonymous questions to one collection (#1109).

- **Hosted answers send data out, only if you turn them on.** With
  `docker-compose.anthropic.yml` (#1105), each question, the passages
  retrieved for it (with their source file names, in the engineer format),
  the collection's answer instructions (#1106) and the names of the exact
  references shown (#1107, never their text) are sent to the Anthropic API
  over HTTPS, always to `api.anthropic.com`, and are then under Anthropic's
  terms. They go through a proxy only when the api container's environment
  names one (`HTTPS_PROXY` or `ALL_PROXY`; `NO_PROXY` applies), and the TLS
  connection still ends at `api.anthropic.com`. The API key is read from a
  file at start, kept in memory, and never written to a log, the audit log,
  telemetry, a backup, a package or a response. Anyone who can run Docker
  commands on the host, or read the key file, can read the key. It is off by
  default.
- **Anonymous questions reach one collection, only if you turn them on.**
  With `docker-compose.anonymous-qa.yml` (#1109) and an AI Engineer's
  confirmed choice of one collection that every account may use,
  `POST /api/anonymous-qa/query` answers anyone who can reach the instance,
  with no account, from everything in that collection. Nothing else opens: the
  caller can't name another collection or change the retrieval or the format,
  and restricting or deleting the collection closes it. Questions are limited
  per client address and per minute, per UTC day (counted on disk; required
  with the hosted model, which bills each call) and by how many run at once,
  and a browser request from another site is refused. Questions, answers and
  addresses aren't written to the audit log, the proxy's access log or disk.
  It is for an office network only: don't expose such an instance to the
  internet. It is off by default.
- **Accounts and roles.** Each person has their own account with one role
  (End User, Developer, AI Engineer), and the API enforces the role on every
  request. The first AI Engineer is created with the operator command
  `python -m auth` inside the api container, which also recovers lockouts;
  after that AI Engineers manage accounts on the Users page. Accounts are
  disabled, never deleted. There is no self-registration, email recovery or
  SSO. Passwords are stored as scrypt hashes, generated
  passwords must be changed at first login, and failed logins are throttled.
- **Two-step verification (#607).** Users can turn on TOTP codes from an
  authenticator app (no SMS or outside service), with 10 one-time recovery
  codes; an AI Engineer can require it for everyone and reset a user's set-up,
  and the operator command's `reset-mfa` is the last-resort recovery. Codes
  are accepted one step either side and never twice, and count against the
  login throttle. TOTP secrets are stored sealed with AES-256-GCM under a key
  in the `auth_data` volume (`mfa.key`), so a copy of `auth.db` alone reveals
  none, though a copy of the whole volume does; recovery codes are stored
  only as SHA-256. Service keys have no second factor.
  See README "Accounts and roles".
- **Sessions.** The browser holds an HttpOnly, `SameSite=Strict` cookie; the
  server keeps only a hash of it, ends it after 12 hours idle or 7 days, and
  ends it at once on logout, disable or password reset. A cookie-authenticated
  change must come from the same origin. The API has no CORS, so a page from
  another origin can't read its answers.
- **Loopback HTTP profile.** The proxy is published on host loopback,
  `127.0.0.1:8080`, so other machines can't reach it. That holds on Docker
  Engine 28.0.0 or newer: Docker documents that older engines still let hosts
  on the same network reach localhost-published ports. Engine 28.0.0 or newer
  is a prerequisite. This assumes Docker's standard bridge/NAT networking;
  custom direct-routing setups are outside this local configuration. Over plain
  HTTP the session cookie is not marked `Secure` (`AUTH_COOKIE_SECURE=false`);
  set it to `true` only when the stack is served over TLS, as LAN mode does.
- **LAN mode (opt-in, #26).** `docker-compose.lan.yml` publishes the proxy on
  every host interface, TLS only (TLS 1.2 and 1.3, Mozilla's intermediate
  ciphers), on port 443 by default, with no plain-HTTP port or redirect; the
  host firewall decides which networks reach it. It marks the session cookie
  `Secure`, and the API refuses to start in LAN mode unless the cookie is
  `Secure` and an enabled AI Engineer exists; then the proxy doesn't start
  either, so nothing is published. The certificate is your own (from
  `proxy/certs/`, ignored by git) or one self-signed on first start for the
  names in `RAG_LAN_HOSTNAMES` plus `localhost`, kept in the `lan_certs`
  volume with its key readable only by its owner; its SHA-256 fingerprint is
  logged so users can check what their browser shows. No HSTS header is sent,
  so a certificate change can't lock browsers out. On Docker Desktop nginx
  doesn't see clients' own addresses (measured: `192.168.65.1` for a request
  through the host's LAN address), so the per-username-and-address login
  throttle works per username there: anyone on the network can lock a username
  for 15 minutes with 5 wrong passwords, and the proxy's login rate limit (10
  a minute per client address, a burst of 5) is one limit for everyone there.
  See README "Sharing with your office".
- **Service API keys.** Programs authenticate with keys issued by AI Engineers
  to service principals, accounts that can't log in to the browser; keys are
  never issued to people. A key is 256 random bits, shown once at issuance;
  only its SHA-256 is stored. It is accepted only as `Authorization: Bearer`,
  never from a URL, cookie or other header, and is never logged. A key has its
  principal's role at each request, can't manage accounts or keys, expires
  (at most 365 days, 90 by default) and can be revoked; disabling the principal
  stops all its keys. Key requests carry no cookie, so they skip the origin
  check. See README "Service keys".
- **Audit log (#29).** Logins and failed logins, queries, imports, exports,
  deletions, tuning, settings saves, account, principal and key
  administration, the operator command and reads of the log itself are
  appended to `audit/audit.jsonl` in the `ingest_uploads` volume (mode 0600,
  rotated by size, nothing edits or deletes a record), with the server-side
  actor, role, key id, client address and result. It never records a
  password, session cookie, API key, passphrase, export key, answer or
  document text, and
  records a query's question text only when the operator sets
  `AUDIT_LOG_QUESTIONS=true`, with email addresses, phone numbers, street
  addresses and ID numbers replaced by a pattern scrubber. Guardrail events
  (#1115) go to day files kept `GUARDRAIL_LOG_RETENTION_DAYS` (30), with the
  question scrubbed the same way; an anonymous question's event names no
  person, address or question. Only AI Engineers' browser sessions can read it;
  API keys can't. A record that can't be written doesn't stop the action; it
  is logged and counted. The proxy limits logins to 10 a minute per client
  address (a burst of 5), and repeated failed logins for one username from
  one address within a minute are one record plus one with their count, so
  failed logins can't quickly rotate the history away (#577). On Docker
  Desktop the client address doesn't tell
  clients apart (see LAN mode above). It guards against mistakes and
  after-the-fact questions, not against someone with access to the Docker
  host, who can edit the files. See README "Audit log".
- **Export encryption (#676).** An export package is encrypted by default
  with age, to a new X25519 key made for that package alone, or with a
  passphrase instead. An unencrypted package is written only when it is asked
  for, and LAN mode refuses that (`ENCRYPTION_REQUIRED`). The key goes only to
  the key file `<package>.key`, written beside the package with mode 0600; it
  is never logged, audited or put in a job record. A full download of the key
  file deletes it, as a full download of the package deletes the package.
- **Accepted hosts (#664).** The proxy answers only for `localhost` and
  `127.0.0.1`, at any port, plus, in LAN mode, the names in its certificate.
  Any other Host gets `421 Misdirected Request` from nginx before the UI or
  the API sees the request, so a web page on a DNS-rebinding domain can't
  reach the workbench through a user's browser.
- **Login request size (#663).** The login route (`/api/auth/login`) is the
  only route that reads a request body before authentication, so the proxy
  accepts a body of at most 16k there; nginx refuses a larger one with `413`
  before the API reads it.
- **Health (#750).** `GET /health` stays open, for container healthchecks,
  and answers only `ok` or `degraded`. Which service is down, the model
  names, latencies and the host's memory are at `GET /health/details`, for
  Developers and AI Engineers (a session or a key).
- **Not covered yet.** The MCP server's use of keys is #39.

Exposing the workbench to an untrusted network is outside the supported
configuration, but reports of issues that make that riskier than expected are
still welcome.
