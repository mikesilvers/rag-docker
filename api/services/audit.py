"""The audit log (#29): who did what, to which data, with what result.

Append-only JSON Lines in `settings.audit_dir` (`/app/uploads/audit/` on the
ingest_uploads volume): `audit.jsonl`, rotated by size to `audit.jsonl.1`
(newest) ... `audit.jsonl.<keep>` (oldest), the oldest beyond that deleted.
Nothing edits or deletes a record otherwise (guardrail
day files, below, expire by age). SPECIFICATIONS.md §3.1.9.

**What writes a record.** `AuditMiddleware` records each request to a route in
ACTIONS once its answer has been sent: the actor from the server-side
principal (never the client), the address nginx saw (X-Real-IP), the result
from the status and the error envelope's code. Handlers add what only they
know with `note()` (a collection named in a body, file names, a typed
username). A refusal by the auth middleware is recorded only when it is a 403
for an identified principal; 401s and 503s write nothing. Jobs get one record
when they are stored (`job_started`, called by the job store) and one when they
end (`job_ended`). The operator commands (`python -m auth`, `python -m loader`,
#670) and the API's start write their own,
and so does the deletion of an export package (`package_deleted`, #677).

**What never does.** No password, session token, API key, passphrase, answer
or document text reaches a record: handlers note named parameters only, and a
query's question text only when AUDIT_LOG_QUESTIONS is true.

**Writing never blocks an action.** A record that can't be written is one
ERROR line on the `audit` logger and one more in `failed_writes()`; the action
answers as it would have. The API (threads) and the operator command (another
process in the same container) append under a thread lock and an flock on
`.lock`, so each record is one whole line and rotation never races an append.
`id` and `time` are assigned under that lock, above both the clock and the
last id already in the log, so the files' line order is the order of ids
across processes, restarts and a clock that steps back, which is what makes
`before` a stable cursor and lets `from` stop at the first older record.

**Repeated failed logins are counted, not each written (#577).** A failed or
throttled login (no actor, 401 or 429) is written at once and opens a
60-second window for its key: the typed username lowercased, the client
address and the status. Further failures with that key inside the window are
counted; when it closes, one more record carries `details.count` (how many)
and `details.last_attempt` (the last one's time). The API's background task
writes closed windows and its shutdown writes open ones; a kill loses the
open counts. At most LOGIN_WINDOWS_MAX windows are open; past that, failures
are written one by one. nginx also limits logins per address (locations.conf).

**A second factor is never counted, always written (#607).** POST
/auth/login/mfa is public like the login; its handler names the challenge's
user, so each attempt, accepted or failed, is its own record with that user as
the actor and `details.method` (`totp` or `recovery`). A request with no live
challenge names nobody and writes nothing. The login throttle and nginx's
per-address limit bound how many can be written.

**Guardrail events (#1115).** Each pass or block decision of an answer
guardrail gate (`GATES`) is one line written by `guardrail()` to its own day
file, `guardrail-YYYY-MM-DD.jsonl` (the UTC date of its time) in the same
folder, under the same locks and with ids from the same sequence as
`audit.jsonl`. The question it carries is PII-scrubbed (`pii_patterns.scrub`)
and cut to GUARDRAIL_QUESTION_MAX; an event of the anonymous Q&A route keeps
only its gate, decision, reason and collection (#1109). A day file grows to
at most GUARDRAIL_LOG_MAX_BYTES_PER_DAY (#1110): past it, events are counted in
memory but not written, with one WARNING a day, and `guardrail_block_counts`
still counts their blocks. Day files are deleted
once older than GUARDRAIL_LOG_RETENTION_DAYS (`sweep_guardrail_files`, every
hour), which writes one `guardrail.expire` record; `audit.jsonl` keeps no time
limit. `GET /audit` never lists them; `guardrail_block_counts` counts blocks
per day and gate for `GET /audit/guardrail-blocks`.
"""
from __future__ import annotations

import asyncio
import contextvars
import csv
import fcntl
import io
import json
import logging
import os
import re
import secrets
import threading
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from config import settings
from services import pii_patterns

_log = logging.getLogger("audit")

FILE = "audit.jsonl"
# Every request route that is audited, by policy template, and its action name.
ACTIONS: dict[tuple[str, str], str] = {
    ("POST", "/auth/login"): "auth.login",
    ("POST", "/auth/logout"): "auth.logout",
    ("POST", "/auth/password"): "auth.password",
    ("POST", "/auth/login/mfa"): "auth.mfa",
    ("POST", "/auth/mfa/enroll/confirm"): "auth.mfa.enroll",
    ("POST", "/auth/mfa/recovery-codes"): "auth.mfa.recovery-codes",
    ("POST", "/auth/mfa/disable"): "auth.mfa.disable",
    ("POST", "/query"): "query",
    ("POST", "/collections"): "collection.create",
    ("DELETE", "/collections/{name}"): "collection.delete",
    ("PUT", "/collections/{name}/access"): "collection.access",       # #606
    ("POST", "/ingest/upload"): "ingest",
    ("POST", "/ingest/config"): "ingest.config",
    ("POST", "/ingest/held/{collection}/{passage_id}/release"): "ingest.held.release",   # #1118
    ("POST", "/ingest/held/{collection}/{passage_id}/discard"): "ingest.held.discard",
    ("POST", "/retrieval/config"): "retrieval.config",
    ("POST", "/answer/config"): "answer.config",                      # #1106
    ("PUT", "/anonymous-qa/settings"): "anonymous-qa.settings",       # #1109
    ("POST", "/export"): "export",
    ("POST", "/import"): "import",
    ("POST", "/tune/rechunk"): "tune.rechunk",
    ("POST", "/tune/reembed"): "tune.reembed",
    ("POST", "/tune/reindex"): "tune.reindex",
    ("POST", "/goldstandard/save"): "goldstandard.save",
    ("GET", "/goldstandard/download/{filename}"): "goldstandard.download",
    ("GET", "/packages/{filename}"): "package.download",                # #677
    ("POST", "/prepare/upload"): "prepare.upload",
    ("POST", "/prepare/jobs"): "prepare.start",
    ("POST", "/prepare/job/{job_id}/cancel"): "prepare.cancel",
    ("POST", "/prepare/import"): "prepare.import",
    ("GET", "/prepare/documents/{document_id}/raw"): "prepare.download",
    ("GET", "/prepare/documents/{document_id}/prepared"): "prepare.download",
    ("DELETE", "/prepare/documents/{document_id}"): "prepare.delete",
    ("DELETE", "/prepare/documents/{document_id}/prepared"): "prepare.delete",
    ("POST", "/auth/users"): "admin.user.create",
    ("POST", "/auth/users/{username}/reset-password"): "admin.user.reset-password",
    ("POST", "/auth/users/{username}/role"): "admin.user.set-role",
    ("POST", "/auth/users/{username}/disable"): "admin.user.disable",
    ("POST", "/auth/users/{username}/enable"): "admin.user.enable",
    ("POST", "/auth/users/{username}/reset-mfa"): "admin.user.reset-mfa",
    ("POST", "/auth/mfa/policy"): "admin.mfa.policy",
    ("POST", "/auth/service-principals"): "admin.principal.create",
    ("POST", "/auth/service-principals/{name}/role"): "admin.principal.set-role",
    ("POST", "/auth/service-principals/{name}/disable"): "admin.principal.disable",
    ("POST", "/auth/service-principals/{name}/enable"): "admin.principal.enable",
    ("POST", "/auth/service-principals/{name}/keys"): "admin.key.issue",
    ("POST", "/auth/service-principals/{name}/keys/{key_id}/revoke"): "admin.key.revoke",
    ("POST", "/auth/groups"): "admin.group.create",                        # #784
    ("POST", "/auth/groups/{name}/rename"): "admin.group.rename",
    ("PUT", "/auth/groups/{name}/members"): "admin.group.members",
    ("POST", "/auth/groups/{name}/delete"): "admin.group.delete",
    ("GET", "/audit"): "audit.view",
    ("GET", "/audit.csv"): "audit.download",
    ("GET", "/audit/guardrail-blocks"): "audit.blocks",                    # #1115
}
# A refused use of a restricted collection on a route that has no action of its
# own (#606); on an audited route the refusal is that route's record.
ACCESS_REFUSED = "collection.access.refused"
# An export package deleted after its download or when it expired (#677).
PACKAGE_DELETE = "package.delete"
# Guardrail day files deleted after GUARDRAIL_LOG_RETENTION_DAYS (#1115).
GUARDRAIL_EXPIRE = "guardrail.expire"
# The operator commands: python -m auth's (#25), and python -m loader's load (#670).
OPERATOR_ACTIONS = ("bootstrap", "create-user", "reset-password", "set-role", "disable", "enable", "reset-mfa",
                    "load")
# Every action name, for the API's filter and the UI's list.
ALL_ACTIONS = tuple(sorted(set(ACTIONS.values()) | {"operator." + a for a in OPERATOR_ACTIONS}
                          | {"system.start", ACCESS_REFUSED, PACKAGE_DELETE, GUARDRAIL_EXPIRE}))
RESULTS = ("success", "refused", "error", "accepted", "succeeded", "failed", "interrupted")
# A job's final status and the result its end record carries.
JOB_RESULT = {"completed": "succeeded", "failed": "failed", "partial": "failed", "cancelled": "failed"}
KEYS = ("id", "time", "actor", "actor_kind", "role", "key_id", "client_ip", "action", "collection", "target",
        "result", "status_code", "job_id", "details")
CSV_COLUMNS = KEYS[1:]
ID = re.compile(r"\d{19}-[0-9a-f]{6}")
# Guardrail events (#1115): the gates that decide pass or block, the record's
# keys in order, and the day files' names.
GATES = ("ingest_scan", "input_filter", "question_gate", "retrieval_gate", "output_filter", "grounding_check")
DECISIONS = ("pass", "block")
GUARDRAIL_KEYS = ("id", "time", "gate", "decision", "reason", "collection", "target", "actor", "actor_kind", "role",
                  "key_id", "client_ip", "anonymous", "question", "question_truncated")
GUARDRAIL_QUESTION_MAX = 2000
GUARDRAIL_TARGET_MAX = 256
GUARDRAIL_FILE = re.compile(r"guardrail-(\d{4}-\d{2}-\d{2})\.jsonl")
GUARDRAIL_SWEEP_INTERVAL_S = 3600
# A reason is a short code, never free text (so it can't carry a question).
_REASON = re.compile(r"[a-z0-9][a-z0-9_.:-]{0,63}")
# The anonymous Q&A route (#1109): not audited, so its gates' events are
# recognised by the request's own method and path.
ANONYMOUS_ROUTE = ("POST", "/anonymous-qa/query")
# Enough of an error answer to read its envelope's code.
_BODY_LIMIT = 64 * 1024

_current: contextvars.ContextVar[dict | None] = contextvars.ContextVar("audit_request", default=None)
_lock = threading.Lock()
_last_ns = 0
_failed = 0
# Guardrail events not written past GUARDRAIL_LOG_MAX_BYTES_PER_DAY (#1110):
# (day, gate, decision) -> count, and the days whose WARNING was logged. Under _lock.
_dropped: dict[tuple[str, str, str], int] = {}
_dropped_warned: set[str] = set()
# A record line starts with its id: `id` is the first key.
_LINE_ID = re.compile(rb'\{"id":"(\d{19})-')

# Failed-login windows (#577): key -> the first record's fields, when the
# window opened, how many attempts it counted since and the last one's time.
# _logins_lock is taken before _lock, never after it.
LOGIN_WINDOW_S = 60
LOGIN_WINDOWS_MAX = 1000
_logins: dict[tuple, dict] = {}
_logins_lock = threading.Lock()
_clock = time.monotonic


# ── handlers' notes ──────────────────────────────────────────────────────────

def note(collection: str | None = None, target: str | None = None, **details) -> None:
    """Add what only the handler knows to the current request's record. Does
    nothing outside an audited request. Never pass a secret."""
    ctx = _current.get()
    if ctx is None:
        return
    if collection is not None:
        ctx["collection"] = collection
    if target is not None:
        ctx["target"] = target
    ctx["details"].update(details)


def access_refused(request, collection: str, code: str = "COLLECTION_NOT_FOUND") -> None:
    """A caller refused a restricted collection (#606). Inside an audited
    request its own record names the collection and the reason (the middleware
    adds the error code sent); otherwise one record of its own, with `code`, the
    not-found code the route answers with. Never raises."""
    ctx = _current.get()
    if ctx is not None:
        ctx["collection"] = collection
        ctx["details"]["reason"] = "collection_access"
        return
    try:
        scope = getattr(request, "scope", None) or {}
        route = getattr(scope.get("route"), "path", None)
        record(ACCESS_REFUSED, result="refused", status_code=404, collection=collection,
               **_scope_actor(scope),
               details={"route": f"{scope.get('method', '')} {route}" if route else scope.get("path"),
                        "reason": "collection_access", "code": code})
    except Exception:                                 # noqa: BLE001 - never breaks the answer
        _log.exception("Could not record a collection access refusal")


def _scope_actor(scope) -> dict:
    """The actor fields of a request's scope: its principal and client address."""
    principal = (scope.get("state") or {}).get("auth")
    client = scope.get("client")
    return {"actor": getattr(principal, "username", None),
            "actor_kind": ("service" if getattr(principal, "kind", None) == "service" else "user")
            if principal is not None else "anonymous",
            "role": getattr(principal, "role", None), "key_id": getattr(principal, "key_id", None),
            "client_ip": _header(scope, b"x-real-ip") or (client[0] if client else None)}


def package_deleted(filename: str, reason: str, scope=None) -> None:
    """One `package.delete` record (#677): `reason` is `downloaded`, with the
    downloading request's scope for its actor, or `expired`, by the system.
    Never raises."""
    try:
        actor = _scope_actor(scope) if scope is not None else {"actor": "system", "actor_kind": "system"}
        record(PACKAGE_DELETE, result="success", details={"file": filename, "reason": reason}, **actor)
    except Exception:                                 # noqa: BLE001 - never breaks the deletion
        _log.exception("Could not record the deletion of package %s", filename)


def add_details(values: dict) -> None:
    """Add `values` to the current record's details only (their names may be
    ones note() would put in a column, such as an audit filter's collection)."""
    ctx = _current.get()
    if ctx is not None:
        ctx["details"].update(values)


def identify(username: str, role: str) -> None:
    """The actor of a public route that identifies one (a successful login)."""
    ctx = _current.get()
    if ctx is not None:
        ctx.update(actor=username, actor_kind="user", role=role)


# ── writing ──────────────────────────────────────────────────────────────────

def failed_writes() -> int:
    """Records this process couldn't write since it started."""
    return _failed


def question_text_logged() -> bool:
    return settings.audit_log_questions


def _stamp(ns: int) -> str:
    """A record's `time`: UTC, ISO 8601 with milliseconds and Z."""
    stamp = datetime.fromtimestamp(ns / 1e9, timezone.utc)
    return stamp.strftime("%Y-%m-%dT%H:%M:%S.") + f"{stamp.microsecond // 1000:03d}Z"


def _last_logged_ns(folder: Path) -> int:
    """The nanoseconds of the last record id in the log (audit.jsonl, or
    audit.jsonl.1 just after a rotation), 0 when there is none. Reads back from
    the end, so it costs one small read when the last line is short."""
    for path in (folder / FILE, folder / f"{FILE}.1"):
        try:
            fd = os.open(path, os.O_RDONLY)
        except FileNotFoundError:
            continue
        try:
            size = os.fstat(fd).st_size
            chunk = 4096
            while size:
                start = max(0, size - chunk)
                lines = os.pread(fd, size - start, start).split(b"\n")
                for raw in reversed(lines[1:] if start else lines):   # the first may be cut
                    found = _LINE_ID.match(raw)
                    if found:
                        return int(found.group(1))
                if not start:
                    break
                chunk *= 4
        finally:
            os.close(fd)
    return 0


def _next_id(folder: Path) -> tuple[str, str]:
    """(id, time). Called under the locks, so ids follow the files' line order:
    bumped past this process's last id and the last one in the log (another
    process's, or one written before a restart), so a coarse clock or one that
    steps back can't repeat or reverse them."""
    global _last_ns
    now = max(time.time_ns(), _last_ns + 1, _last_logged_ns(folder) + 1)
    _last_ns = now
    return f"{now:019d}-{secrets.token_hex(3)}", _stamp(now)


def _rotate(folder: Path) -> None:
    keep = settings.audit_log_keep
    (folder / f"{FILE}.{keep}").unlink(missing_ok=True)
    for n in range(keep - 1, 0, -1):
        older = folder / f"{FILE}.{n}"
        if older.exists():
            os.replace(older, folder / f"{FILE}.{n + 1}")
    os.replace(folder / FILE, folder / f"{FILE}.1")


def _write_line(keys: tuple, fields: dict, file_name, rotate: bool, max_bytes: int | None = None) -> str | None:
    """Append one record of `keys` (in that order) under the locks, its id and
    time assigned there. `file_name(time)` names the file; `rotate` applies
    audit.jsonl's size rotation to it. With `max_bytes`, a line that would take
    the file past it isn't written, and the file's name is returned; otherwise
    None."""
    folder = Path(settings.audit_dir)
    with _lock:
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        lock_fd = os.open(folder / ".lock", os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
            record_id, stamp = _next_id(folder)
            record = {key: None for key in keys}
            record.update(fields, id=record_id, time=stamp)
            line = (json.dumps(record, ensure_ascii=False, allow_nan=False, separators=(",", ":")) + "\n").encode()
            fd = os.open(folder / file_name(stamp), os.O_RDWR | os.O_APPEND | os.O_CREAT, 0o600)
            try:
                end = os.fstat(fd).st_size
                if end and os.pread(fd, 1, end - 1) != b"\n":
                    line = b"\n" + line              # after a torn last line, start a new one
                if max_bytes is not None and end + len(line) > max_bytes:
                    return file_name(stamp)
                os.write(fd, line)
                size = os.fstat(fd).st_size
            finally:
                os.close(fd)
            if rotate and size >= settings.audit_log_max_bytes:
                _rotate(folder)
            return None
        finally:
            os.close(lock_fd)                        # releases the flock too


def _append(fields: dict) -> None:
    _write_line(KEYS, fields, lambda _stamp: FILE, rotate=True)


def record(action: str, *, result: str, actor: str | None = None, actor_kind: str = "anonymous",
           role: str | None = None, key_id: str | None = None, client_ip: str | None = None,
           collection: str | None = None, target: str | None = None, status_code: int | None = None,
           job_id: str | None = None, details: dict | None = None) -> bool:
    """Append one record. Never raises: a failure is logged and counted, and
    the caller's action goes on as if the record had been written."""
    global _failed
    try:
        _append({"action": action, "result": result, "actor": actor, "actor_kind": actor_kind, "role": role,
                 "key_id": key_id, "client_ip": client_ip, "collection": collection, "target": target,
                 "status_code": status_code, "job_id": job_id, "details": dict(details or {})})
        return True
    except Exception as exc:                          # noqa: BLE001 - logged and counted, never raised
        with _lock:
            _failed += 1
        _log.error("Could not write the audit record of %s: %s", action, type(exc).__name__)
        return False


def _identify(ctx: dict) -> bool:
    """Take the actor from the request's principal: the one the auth middleware
    let through, or the one it refused with a 403. True when there is one."""
    state = ctx["scope"].get("state") or {}
    principal = state.get("auth") or state.get("audit_refused")
    if principal is None:
        return False
    ctx.update(actor=principal.username, role=principal.role, key_id=principal.key_id,
               actor_kind="service" if principal.kind == "service" else "user")
    return True


def _actor(ctx: dict) -> dict:
    return {k: ctx.get(k) for k in ("actor", "actor_kind", "role", "key_id", "client_ip")}


def _result(status: int) -> str:
    return "success" if status < 400 else "refused" if status < 500 else "error"


# ── repeated failed logins (#577) ────────────────────────────────────────────

def _flush(due_only: bool) -> None:
    """Close the windows that have run LOGIN_WINDOW_S (every window when not
    due_only) and write one record for each that counted an attempt. Called
    under _logins_lock."""
    now = _clock()
    for key in [k for k, w in _logins.items() if not due_only or now - w["opened"] >= LOGIN_WINDOW_S]:
        window = _logins.pop(key)
        if window["count"]:
            fields = dict(window["fields"])
            fields["details"] = {**fields["details"], "count": window["count"], "last_attempt": window["last"]}
            record(**fields)


def flush_logins(due_only: bool = False) -> None:
    """Write the count records of closed failed-login windows (all open ones
    too unless due_only, as at shutdown). Never raises."""
    try:
        with _logins_lock:
            _flush(due_only)
    except Exception:                                 # noqa: BLE001 - never breaks the caller
        _log.exception("Could not write the failed-login counts")


def _login_failure(fields: dict) -> None:
    """A failed or throttled login: written at once and opening its key's
    window (only when that record was written: after a lost one, the next
    failure is written, not counted), or counted in the window already open."""
    try:
        with _logins_lock:
            _flush(True)                              # a key's earlier count goes before its new record
            key = (fields["target"].lower(), fields["client_ip"], fields["status_code"])
            window = _logins.get(key)
            if window is not None:
                window["count"] += 1
                window["last"] = _stamp(time.time_ns())
                return
            if record(**fields) and len(_logins) < LOGIN_WINDOWS_MAX:
                _logins[key] = {"fields": fields, "opened": _clock(), "count": 0, "last": None}
    except Exception:                                 # noqa: BLE001 - never breaks the login's answer
        _log.exception("Could not record a failed login")


async def login_flusher() -> None:
    """The API's background task: writes each closed window's count record
    within about a second of its end."""
    while True:
        await asyncio.sleep(1)
        if _logins:
            await asyncio.to_thread(flush_logins, True)


# ── guardrail events (#1115) ─────────────────────────────────────────────────

def _guardrail_file(stamp: str) -> str:
    return f"guardrail-{stamp[:10]}.jsonl"


def _cut(text: str, limit: int) -> tuple[str, bool]:
    return (text[:limit], True) if len(text) > limit else (text, False)


def guardrail(gate: str, decision: str, reason: str, *, question: str | None = None,
              collection: str | None = None, target: str | None = None, request=None,
              anonymous: bool = False) -> bool:
    """Write one guardrail decision to today's day file. A gate or decision not
    in GATES or DECISIONS raises ValueError; nothing else does: a failure is
    logged and counted and returns False, and the gate's decision stands.

    Past GUARDRAIL_LOG_MAX_BYTES_PER_DAY in today's file, the event is counted
    in memory, not written, and False is returned (#1110).

    `reason` is a short code (stored as `unrecognized` if it isn't one);
    `question` is stored PII-scrubbed and cut; `target` is a name (a file or
    source name), never content, scrubbed too. The actor comes from `request`
    when given, else from the audited request in progress. An anonymous event
    (`anonymous`, or a request to the anonymous Q&A route) keeps only the gate,
    decision, reason and collection."""
    global _failed
    if gate not in GATES:
        raise ValueError(f"unknown guardrail gate {gate!r}")
    if decision not in DECISIONS:
        raise ValueError(f"unknown guardrail decision {decision!r}")
    try:
        code = (reason or "").strip().lower() if isinstance(reason, str) else ""
        fields = {"gate": gate, "decision": decision,
                  "reason": code if _REASON.fullmatch(code) else "unrecognized",
                  "collection": collection, "anonymous": False}
        scope = getattr(request, "scope", None)
        if scope is None:
            ctx = _current.get()
            scope = ctx["scope"] if ctx is not None else None
        if anonymous or (scope is not None and (scope.get("method"), scope.get("path")) == ANONYMOUS_ROUTE):
            fields["anonymous"] = True
        else:
            if scope is not None:
                fields.update(_scope_actor(scope))
            if question is not None:
                text, cut = _cut(pii_patterns.scrub(str(question)), GUARDRAIL_QUESTION_MAX)
                fields.update(question=text, question_truncated=cut)
            if target is not None:
                fields["target"] = _cut(pii_patterns.scrub(str(target)), GUARDRAIL_TARGET_MAX)[0]
        limit = settings.guardrail_log_max_bytes_per_day
        full = _write_line(GUARDRAIL_KEYS, fields, _guardrail_file, rotate=False, max_bytes=limit)
        if full is None:
            return True
        day = GUARDRAIL_FILE.fullmatch(full).group(1)
        with _lock:
            key = (day, gate, decision)
            _dropped[key] = _dropped.get(key, 0) + 1
            warn = day not in _dropped_warned
            _dropped_warned.add(day)
        if warn:
            _log.warning("The guardrail log %s reached GUARDRAIL_LOG_MAX_BYTES_PER_DAY (%d bytes); that day's "
                         "further events are counted, not written", full, limit)
        return False
    except Exception as exc:                          # noqa: BLE001 - logged and counted, never raised
        with _lock:
            _failed += 1
        _log.error("Could not write the guardrail event of %s: %s", gate, type(exc).__name__)
        return False


def _guardrail_files(folder: Path) -> dict[date, Path]:
    """The day files in `folder` by date: only exact guardrail-YYYY-MM-DD.jsonl
    names that are real dates."""
    found = {}
    try:
        entries = list(folder.iterdir())
    except FileNotFoundError:
        return found
    for path in entries:
        name = GUARDRAIL_FILE.fullmatch(path.name)
        if name is None:
            continue
        try:
            found[date.fromisoformat(name.group(1))] = path
        except ValueError:
            continue
    return found


def _utc_today() -> date:
    return datetime.now(timezone.utc).date()


def sweep_guardrail_files(today: date | None = None) -> list[str]:
    """Delete the day files older than the last GUARDRAIL_LOG_RETENTION_DAYS UTC
    days (today included) and return their names, oldest first. Anything else in
    the folder, and a file named for a later date, is never touched. When any
    were deleted, one guardrail.expire record says which."""
    today = today or _utc_today()
    keep = settings.guardrail_log_retention_days
    oldest_kept = today - timedelta(days=keep - 1)
    folder = Path(settings.audit_dir)
    with _lock:                                      # the counts of events not written, for days no longer kept
        for key in [key for key in _dropped if key[0] < oldest_kept.isoformat()]:
            del _dropped[key]
        _dropped_warned.difference_update({day for day in _dropped_warned if day < oldest_kept.isoformat()})
    if not folder.is_dir():
        return []
    deleted = []
    with _lock:
        lock_fd = os.open(folder / ".lock", os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
            for day, path in sorted(_guardrail_files(folder).items()):
                if day < oldest_kept and path.is_file():
                    path.unlink(missing_ok=True)
                    deleted.append(path.name)
        finally:
            os.close(lock_fd)                        # releases the flock too
    if deleted:                                      # after the locks: record() takes _lock
        record(GUARDRAIL_EXPIRE, result="success", actor="system", actor_kind="system",
               details={"files": deleted, "retention_days": keep})
    return deleted


async def guardrail_sweeper() -> None:
    """The API's background task: a sweep at once, then every hour."""
    while True:
        try:
            deleted = await asyncio.to_thread(sweep_guardrail_files)
            if deleted:
                _log.warning("Deleted %d guardrail log file(s) older than %d days", len(deleted),
                             settings.guardrail_log_retention_days)
        except Exception:                             # noqa: BLE001 - the next run tries again
            _log.exception("The guardrail log retention sweep failed")
        await asyncio.sleep(GUARDRAIL_SWEEP_INTERVAL_S)


def guardrail_block_counts(days: int, today: date | None = None) -> list[dict]:
    """Blocks per UTC day and gate for the `days` days ending today, oldest
    first; a day with no file counts 0. Anonymous events count; passes don't.
    Read without the writers' lock: each append is one whole line, and a line
    that isn't a JSON object (a partial last one) is skipped."""
    today = today or _utc_today()
    folder = Path(settings.audit_dir)
    with _lock:
        dropped = dict(_dropped)
    counts = []
    for back in range(days - 1, -1, -1):
        day = today - timedelta(days=back)
        by_gate = dict.fromkeys(GATES, 0)
        try:
            with open(folder / f"guardrail-{day.isoformat()}.jsonl", "rb") as handle:
                for raw in handle:
                    try:
                        item = json.loads(raw)
                    except ValueError:
                        continue
                    if isinstance(item, dict) and item.get("decision") == "block" and item.get("gate") in by_gate:
                        by_gate[item["gate"]] += 1
        except FileNotFoundError:
            pass
        for gate in by_gate:                          # blocks counted but not written (#1110)
            by_gate[gate] += dropped.get((day.isoformat(), gate, "block"), 0)
        counts.append({"date": day.isoformat(), "blocks": sum(by_gate.values()), "by_gate": by_gate})
    return counts


# ── jobs ─────────────────────────────────────────────────────────────────────

def job_started(job_id: str) -> dict | None:
    """Called by the job store when a new job is stored. Inside an audited
    request, writes the `accepted` record, before the job can end, and returns
    what its end record needs; otherwise None."""
    ctx = _current.get()
    if ctx is None or not _identify(ctx):
        return None
    ctx["job_recorded"] = True
    snapshot = {**_actor(ctx), "action": ctx["action"], "collection": ctx.get("collection"),
                "target": ctx.get("target"), "details": dict(ctx["details"])}
    record(snapshot["action"], result="accepted", status_code=202, job_id=job_id,
           **{k: v for k, v in snapshot.items() if k != "action"})
    return snapshot


def job_ended(job: dict, interrupted: bool) -> None:
    """The end record of a job whose start was recorded (job["_audit"])."""
    snapshot = job.get("_audit") or {}
    status = job.get("status")
    details = {**snapshot.get("details", {}), "job_status": status}
    collection = snapshot.get("collection")
    if snapshot.get("action") == "export":
        details.update(package=job.get("filename"), fidelity=job.get("fidelity"))
    elif snapshot.get("action") == "import":
        collection = job.get("collection") or collection
    result = "interrupted" if interrupted else JOB_RESULT.get(status, "failed")
    if job.get("access_refused"):
        # An import of a package from a collection its owner can't use (#606).
        result, details["reason"] = "refused", "collection_access"
    record(snapshot.get("action", "unknown"), result=result,
           job_id=job.get("job_id") or getattr(job, "_id", None), collection=collection, target=snapshot.get("target"),
           details=details, **{k: snapshot.get(k) for k in ("actor", "actor_kind", "role", "key_id", "client_ip")})


# ── reading ──────────────────────────────────────────────────────────────────

def _files() -> list[Path]:
    """The log's files, newest first."""
    folder = Path(settings.audit_dir)
    names = [folder / FILE] + [folder / f"{FILE}.{n}" for n in range(1, settings.audit_log_keep + 1)]
    return [p for p in names if p.is_file()]


def _open_all() -> list:
    """Every file of the log, opened for reading, newest first: one consistent
    set. Opened under the writers' locks, so no rotation runs meanwhile; read
    after they are released, which is safe because a rename doesn't change
    what an open file holds. Without this a read that spans a rotation would
    read one file twice and miss another."""
    folder = Path(settings.audit_dir)
    if not folder.is_dir():
        return []
    handles = []
    with _lock:
        lock_fd = os.open(folder / ".lock", os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_SH)
            try:
                for path in _files():
                    handles.append(open(path, "rb"))
            except BaseException:
                for handle in handles:
                    handle.close()
                raise
        finally:
            os.close(lock_fd)                        # releases the flock too
    return handles


def newest_first():
    """Every record, newest first, from the files as they were when the read
    started (_open_all). A line that isn't a JSON object (a torn last line
    after a crash) is skipped."""
    handles = _open_all()
    try:
        for handle in handles:
            data = handle.read()
            handle.close()
            for raw in reversed(data.split(b"\n")):
                if not raw.strip():
                    continue
                try:
                    item = json.loads(raw)
                except ValueError:
                    continue
                if isinstance(item, dict) and isinstance(item.get("id"), str):
                    yield item
    finally:
        for handle in handles:
            handle.close()


def parse_time(value: str) -> datetime:
    """ISO 8601; without an offset it is UTC. ValueError when it isn't one."""
    parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00").replace("z", "+00:00"))
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _record_time(item: dict) -> datetime | None:
    try:
        return parse_time(item["time"])
    except (KeyError, TypeError, ValueError):
        return None


def matching(filters: dict, before: str | None = None):
    """Records matching `filters` (from, to, actor, action, collection, result),
    newest first, with ids below `before` if given."""
    start, end = filters.get("from"), filters.get("to")
    exact = {k: filters[k] for k in ("actor", "action", "collection", "result") if filters.get(k) is not None}
    for item in newest_first():
        if before is not None and item["id"] >= before:
            continue
        at = _record_time(item)
        if start is not None and (at is None or at < start):
            if at is not None:
                return                                # older from here on
            continue
        if end is not None and (at is None or at >= end):
            continue
        if all(item.get(k) == v for k, v in exact.items()):
            yield item


def page(filters: dict, limit: int, before: str | None) -> tuple[list[dict], str | None]:
    """Up to `limit` records and the cursor of the next page (None at the end)."""
    found = []
    for item in matching(filters, before):
        found.append({key: item.get(key) for key in KEYS})
        if len(found) > limit:
            break
    more = len(found) > limit
    found = found[:limit]
    return found, (found[-1]["id"] if more and found else None)


def _cell(value) -> str:
    if value is None:
        return ""
    text = json.dumps(value, ensure_ascii=False, separators=(",", ":")) if isinstance(value, dict) else str(value)
    # A spreadsheet runs a cell that starts with one of these as a formula.
    return "'" + text if text[:1] in ("=", "+", "-", "@", "\t", "\r") else text


def csv_lines(filters: dict):
    """The CSV: the header, then every matching record, newest first."""
    buffer = io.StringIO()
    writer = csv.writer(buffer)

    def line(row) -> str:
        buffer.seek(0)
        buffer.truncate()
        writer.writerow(row)
        return buffer.getvalue()

    yield line(CSV_COLUMNS)
    for item in matching(filters):
        yield line([_cell(item.get(key)) for key in CSV_COLUMNS])


# ── the request middleware ───────────────────────────────────────────────────

def _compile(template: str):
    pattern = re.sub(r"\\\{([a-z_]+)\\\}", r"(?P<\1>[^/]+)", re.escape(template))
    return re.compile(pattern + r"\Z")


_PATTERNS = {key: _compile(key[1]) for key in ACTIONS}


def _from_path(method: str, template: str, path: str, ctx: dict) -> None:
    found = _PATTERNS[(method, template)].match(path)
    params = found.groupdict() if found else {}
    if template.startswith("/collections/") and "name" in params:
        ctx["collection"] = params["name"]
    elif template.startswith("/auth/"):
        if "username" in params or "name" in params:
            ctx["target"] = params.get("username") or params.get("name")
        if "key_id" in params:
            ctx["details"]["key_id"] = params["key_id"]
    if "filename" in params:
        ctx["details"]["file"] = params["filename"]


def _header(scope, name: bytes) -> str | None:
    for key, value in scope.get("headers") or ():
        if key == name:
            return value.decode("latin-1")
    return None


def _error_code(body: bytes) -> str | None:
    try:
        code = json.loads(body)["error"]["code"]
    except (ValueError, KeyError, TypeError):
        return None
    return code if isinstance(code, str) else None


class AuditMiddleware:
    """Records each audited request once its answer is sent. Runs outside the
    auth middleware, so it sees that middleware's refusals too."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        from auth import policy
        method = "GET" if scope["method"] == "HEAD" else scope["method"]
        template = policy.match(scope["method"], scope["path"])
        action = ACTIONS.get((method, template)) if template else None
        if action is None:
            return await self.app(scope, receive, send)
        client = scope.get("client")
        ctx = {"scope": scope, "action": action, "actor": None, "actor_kind": "anonymous", "role": None, "key_id": None,
               "client_ip": _header(scope, b"x-real-ip") or (client[0] if client else None),
               "collection": None, "target": None, "details": {}, "job_recorded": False}
        _from_path(method, template, scope["path"], ctx)
        seen = {"status": None, "body": b""}

        async def watched(message):
            if message["type"] == "http.response.start":
                seen["status"] = message["status"]
            elif (message["type"] == "http.response.body" and (seen["status"] or 0) >= 400
                  and len(seen["body"]) < _BODY_LIMIT):
                seen["body"] += message.get("body", b"")[:_BODY_LIMIT - len(seen["body"])]
            await send(message)

        token = _current.set(ctx)
        try:
            await self.app(scope, receive, watched)
        except BaseException:
            if seen["status"] is None:
                seen["status"] = 500
            raise
        finally:
            _current.reset(token)
            try:
                await self._write(scope, ctx, seen)
            except Exception:                         # noqa: BLE001 - never breaks the answer
                _log.exception("Could not build the audit record of %s", action)

    @staticmethod
    async def _write(scope, ctx, seen):
        if not _identify(ctx):
            # Nobody identified: a 401 or 503 from the auth middleware writes
            # nothing (D4). Only a login, which is public, is recorded without
            # a principal: a success names its account, a failure the username
            # as typed.
            if ctx["action"] not in ("auth.login", "auth.mfa") or (ctx["actor"] is None and ctx["target"] is None):
                return
        status = seen["status"] or 500
        if ctx["job_recorded"] and status == 202:
            return                                    # job_started wrote the accepted record
        details = dict(ctx["details"])
        if status >= 400:
            code = _error_code(seen["body"])
            if code:
                details["code"] = code
        fields = {"action": ctx["action"], "result": _result(status), "status_code": status,
                  "collection": ctx["collection"], "target": ctx["target"], "details": details, **_actor(ctx)}
        if (ctx["action"] == "auth.login" and ctx["actor"] is None and status in (401, 429)
                and isinstance(ctx["target"], str)):
            await asyncio.to_thread(_login_failure, fields)
        else:
            await asyncio.to_thread(record, **fields)
