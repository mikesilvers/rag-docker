"""Anonymous questions to one collection (#1109).

With docker-compose.anonymous-qa.yml on, an AI Engineer opens one collection
that every account may use (PUT /anonymous-qa/settings), and anyone who can
reach the instance asks it questions without signing in
(POST /anonymous-qa/query), within per-address, per-minute, daily and running
limits. Nothing records the question, the answer or the client's address.
SPECIFICATIONS.md "Anonymous questions (one collection)".

Runs with the API's dependencies, in the built API image with no network
(`17_auth.sh`):

    docker run --rm --network none -v "$PWD:/repo:ro" -w /repo -e RAG_TEST_API_DIR=/repo/api \\
      "$(docker compose images -q api)" python scripts/tests/test_anonymous_qa.py

or on the host with them installed. Every test has its own account store,
upload folder and audit folder. Requests go through `main.app` with FastAPI's
TestClient, without the lifespan, with real sessions and keys. Weaviate is a
fake set of collection names and the pipeline a mock; nothing reaches a
backend. Time is `anonymous_qa._now`, patched, so no test sleeps. On the code
before #1109 every route case fails.
"""
import asyncio
import io
import json
import logging
import os
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

API_DIR = os.environ.get("RAG_TEST_API_DIR") or str(Path(__file__).resolve().parents[2] / "api")
sys.path.insert(0, API_DIR)
ROOT = Path(API_DIR).parent

from fastapi.testclient import TestClient
from pydantic import ValidationError

import config
from config import settings
from main import app
from auth import passwords, policy, store
from services import anonymous_qa, audit, metrics, rag_pipeline, retrieval_config
from services import weaviate_client as wc
from services.answer_config import InvalidAnswerSettings
from services.anthropic_client import AnswerModelError
from services.reference_source import InvalidReferenceSource

ORIGIN = "http://testserver"
OPEN, OTHER, SECRET = "Open1", "Other2", "Secret"
STAGING = OPEN + "__tuning_" + "0" * 32
QUESTION = "What does the zebra clause say?"
SAVED = {"retrieval_mode": "bm25", "top_k": 7, "alpha": 0.25}
RESULT = {"answer": "Seven days.", "reference_text": None,
          "citations": [{"source_file": "lease.pdf", "chunk_index": 3, "score": 0.9, "excerpt": "seven days"}],
          "retrieval_latency_ms": 11, "llm_latency_ms": 22, "chunks_retrieved": 1}
# 2027-03-10 23:59:00 UTC: a minute before a new UTC day.
NOW = datetime(2027, 3, 10, 23, 59, 0, tzinfo=timezone.utc).timestamp()
LIMITS = {"anonymous_qa_per_address_per_minute": 5, "anonymous_qa_per_minute": 20, "anonymous_qa_per_day": 500,
          "anonymous_qa_max_running": 2, "anonymous_qa_max_question_chars": 1000}
ENV_NAMES = ("RAG_ANONYMOUS_QA", "ANONYMOUS_QA_PER_ADDRESS_PER_MINUTE", "ANONYMOUS_QA_PER_MINUTE",
             "ANONYMOUS_QA_PER_DAY", "ANONYMOUS_QA_MAX_RUNNING", "ANONYMOUS_QA_MAX_QUESTION_CHARS",
             "ANSWER_LLM_PROVIDER", "ANTHROPIC_MODEL", "ANTHROPIC_API_KEY", "ANTHROPIC_API_KEY_FILE")


def _no_weaviate():
    raise ConnectionError("test_anonymous_qa.py runs without a network: there is no Weaviate")


def load(**env):
    """config.Settings() with only these anonymous Q&A and answer-model settings set."""
    with patch.dict(os.environ, env):
        for name in ENV_NAMES:
            if name not in env:
                os.environ.pop(name, None)
        return config.Settings(_env_file=None)


def refused(**env):
    try:
        load(**env)
    except ValidationError as exc:
        return config.refusal_lines(exc)
    return []


# ── settings, overlay, defaults: no API ──────────────────────────────────────

class SettingTests(unittest.TestCase):
    def test_off_by_default_and_exactly_true_or_false(self):
        self.assertIs(config.Settings.model_fields["rag_anonymous_qa"].default, False)
        self.assertIs(load().rag_anonymous_qa, False)
        self.assertIs(load(RAG_ANONYMOUS_QA="true").rag_anonymous_qa, True)
        for value in ("yes", "1", "TRUE", "on", ""):
            with self.subTest(value=value):
                self.assertEqual(refused(RAG_ANONYMOUS_QA=value),
                                 ["Settings refused: RAG_ANONYMOUS_QA must be exactly true or false"])

    def test_the_defaults(self):
        found = load()
        for name, value in LIMITS.items():
            with self.subTest(name=name):
                self.assertEqual(getattr(found, name), value)

    def test_limits_outside_their_range_are_refused(self):
        for env, low, high in (("ANONYMOUS_QA_PER_ADDRESS_PER_MINUTE", 1, 1000),
                               ("ANONYMOUS_QA_PER_MINUTE", 1, 10000), ("ANONYMOUS_QA_PER_DAY", 0, 1000000),
                               ("ANONYMOUS_QA_MAX_RUNNING", 1, 32), ("ANONYMOUS_QA_MAX_QUESTION_CHARS", 1, 4000)):
            for value in (low, high):
                with self.subTest(env=env, value=value):
                    self.assertEqual(getattr(load(**{env: str(value)}), env.lower()), value)
            for value in (low - 1, high + 1):
                with self.subTest(env=env, value=value):
                    self.assertEqual(refused(**{env: str(value)}), [f"Settings refused: {env} must be {low} to {high}"])

    def test_the_hosted_model_needs_a_daily_cap(self):
        hosted = {"ANSWER_LLM_PROVIDER": "anthropic", "ANTHROPIC_API_KEY": "made-up-key-0123456789"}
        self.assertEqual(refused(RAG_ANONYMOUS_QA="true", ANONYMOUS_QA_PER_DAY="0", **hosted),
                         ["Settings refused: RAG_ANONYMOUS_QA=true with ANSWER_LLM_PROVIDER=anthropic needs "
                          "ANONYMOUS_QA_PER_DAY above 0, a daily cap on paid questions"])
        self.assertEqual(load(RAG_ANONYMOUS_QA="true", ANONYMOUS_QA_PER_DAY="50", **hosted).anonymous_qa_per_day, 50)
        self.assertEqual(load(RAG_ANONYMOUS_QA="true", ANONYMOUS_QA_PER_DAY="0").anonymous_qa_per_day, 0)
        self.assertEqual(load(RAG_ANONYMOUS_QA="false", ANONYMOUS_QA_PER_DAY="0", **hosted).anonymous_qa_per_day, 0)


class ComposeTests(unittest.TestCase):
    def test_the_base_file_sets_it_off_once(self):
        base = (ROOT / "docker-compose.yml").read_text()
        self.assertEqual(base.count("RAG_ANONYMOUS_QA"), 1)
        self.assertIn('      RAG_ANONYMOUS_QA: "false"\n', base)

    def test_the_overlay_sets_only_the_api_environment(self):
        text = (ROOT / "docker-compose.anonymous-qa.yml").read_text()
        body = [line for line in text.splitlines() if line.strip() and not line.lstrip().startswith("#")]
        self.assertEqual(body, [
            "services:", "  api:", "    environment:", '      RAG_ANONYMOUS_QA: "true"',
            '      ANONYMOUS_QA_PER_ADDRESS_PER_MINUTE: "${ANONYMOUS_QA_PER_ADDRESS_PER_MINUTE:-5}"',
            '      ANONYMOUS_QA_PER_MINUTE: "${ANONYMOUS_QA_PER_MINUTE:-20}"',
            '      ANONYMOUS_QA_PER_DAY: "${ANONYMOUS_QA_PER_DAY:-500}"',
            '      ANONYMOUS_QA_MAX_RUNNING: "${ANONYMOUS_QA_MAX_RUNNING:-2}"',
            '      ANONYMOUS_QA_MAX_QUESTION_CHARS: "${ANONYMOUS_QA_MAX_QUESTION_CHARS:-1000}"'])
        self.assertIn("OFFICE NETWORK ONLY", text)
        self.assertIn('"docker-compose.anonymous-qa.yml"', (ROOT / "scripts/verify/anthropic_config.py").read_text())


class ProxyTests(unittest.TestCase):
    def test_the_location_logs_nothing_and_limits_the_body(self):
        text = (ROOT / "proxy/locations.conf").read_text()
        start = text.index("location = /api/anonymous-qa/query {")
        block = text[start:text.index("\n}", start)]
        self.assertLess(start, text.index("location /api/ {"))
        for line in ("access_log off;", "client_max_body_size 64k;", "proxy_pass http://api/anonymous-qa/query;",
                     "proxy_set_header X-Real-IP $remote_addr;", "proxy_read_timeout 300s;"):
            with self.subTest(line=line):
                self.assertIn("    " + line + "\n", block + "\n")


class NotCarriedTests(unittest.TestCase):
    def test_copies_and_packages_never_name_the_folder(self):
        for name in ("packager.py", "importer.py", "collection_recovery.py", "tuning.py"):
            with self.subTest(name=name):
                self.assertNotIn("anonymous_qa", (Path(API_DIR) / "services" / name).read_text())


class PolicyTests(unittest.TestCase):
    def test_the_routes(self):
        public = {route for route, level in policy.ACCESS.items() if level == policy.PUBLIC}
        # The question is the only public route #1109 adds.
        self.assertEqual(public, {("GET", "/health"), ("GET", "/auth/status"), ("POST", "/auth/login"),
                                  ("POST", "/auth/login/mfa"), ("POST", "/anonymous-qa/query")})
        self.assertEqual(policy.ACCESS[("GET", "/anonymous-qa/settings")], policy.ENGINEER)
        self.assertEqual(policy.ACCESS[("PUT", "/anonymous-qa/settings")], policy.ENGINEER)
        self.assertIn("/anonymous-qa/settings", policy.HUMAN_ONLY)
        self.assertNotIn("/anonymous-qa/query", policy.HUMAN_ONLY)
        self.assertIn(("PUT", "/anonymous-qa/settings"), policy.QUERY_ONLY_KEPT)
        self.assertNotIn(("POST", "/anonymous-qa/query"), policy.QUERY_ONLY_REFUSED)
        self.assertEqual(audit.ACTIONS[("PUT", "/anonymous-qa/settings")], "anonymous-qa.settings")
        self.assertNotIn(("POST", "/anonymous-qa/query"), audit.ACTIONS)
        self.assertIn("'anonymous-qa.settings'", (ROOT / "ui/src/pages/AuditPage.tsx").read_text())


# ── the routes ───────────────────────────────────────────────────────────────

class RouteTestCase(unittest.TestCase):
    """A fresh store, upload and audit folder; an Engineer, a Developer and an
    End User and a Developer service principal; Weaviate holding OPEN, OTHER,
    SECRET (restricted to `dev`) and a staging copy of OPEN; the feature on
    with the default limits, a fresh limiter and a patched clock."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        values = {"audit_dir": str(self.root / "audit"), "auth_dir": str(self.root / "auth"),
                  "upload_dir": str(self.root / "uploads"), "sources_dir": str(self.root / "sources"),
                  "exports_dir": str(self.root / "exports"), "rag_anonymous_qa": True, **LIMITS}
        for name, value in values.items():
            self.start(patch.object(settings, name, value))
        (self.root / "uploads").mkdir()
        self.collections = {OPEN, OTHER, SECRET, STAGING}
        self.exists_error = None

        async def exists(name):
            if self.exists_error:
                raise self.exists_error
            return name[:1].upper() + name[1:] in self.collections

        self.start(patch.object(wc, "get_client", _no_weaviate))
        self.start(patch.object(wc, "collection_exists", exists))
        self.start(patch.object(wc, "_collection_exists_sync", lambda n: n[:1].upper() + n[1:] in self.collections))
        self.now = NOW
        self.start(patch.object(anonymous_qa, "_now", lambda: self.now))
        self.start(patch.object(anonymous_qa, "limiter", anonymous_qa.Limiter()))
        self.start(patch.object(anonymous_qa, "_logged_damage", None))
        self.pipeline = self.start(patch.object(rag_pipeline, "run_query", AsyncMock(return_value=dict(RESULT))))
        self.resolve = self.start(patch.object(retrieval_config, "resolve", return_value=(dict(SAVED), False)))
        self.metrics = self.start(patch.object(metrics, "record", AsyncMock()))
        for username, role in (("eng", "engineer"), ("dev", "developer"), ("user", "end_user")):
            store.create_user(username, role, passwords.generate_password(), bootstrap=not store.is_set_up(),
                              must_change_password=False)
        store.create_principal("svc", "developer")
        self.key = store.issue_key("svc")[1]
        self.client = TestClient(app, raise_server_exceptions=False)
        self.addCleanup(self.client.close)
        answer = self.client.put(f"/collections/{SECRET}/access", headers=self.as_("eng"),
                                 json={"restricted": True, "users": ["dev"], "service_principals": []})
        self.assertEqual(answer.status_code, 200, answer.text)

    def start(self, target):
        found = target.start()
        self.addCleanup(target.stop)
        return found

    def as_(self, who):
        if who == "svc":
            return {"Authorization": "Bearer " + self.key}
        token = store.create_session(store.get_user(who).id)
        return {"Cookie": f"{store.COOKIE}={token}", "Origin": ORIGIN}

    def open_(self, name=OPEN, show_sources=False, confirm=True, who="eng"):
        body = {"collection": name, "show_sources": show_sources, "confirm_public": confirm}
        return self.client.put("/anonymous-qa/settings", json=body, headers=self.as_(who))

    def close_(self):
        return self.client.put("/anonymous-qa/settings", json={"collection": None}, headers=self.as_("eng"))

    def get(self):
        answer = self.client.get("/anonymous-qa/settings", headers=self.as_("eng"))
        self.assertEqual(answer.status_code, 200, answer.text)
        return answer.json()

    def ask(self, question=QUESTION, headers=None, address="198.51.100.7", **extra):
        sent = {"X-Real-IP": address} if address else {}
        return self.client.post("/anonymous-qa/query", json={"question": question, **extra},
                                headers={**sent, **(headers or {})})

    def code(self, answer, status, code):
        self.assertEqual((answer.status_code, answer.json()["error"]["code"]), (status, code), answer.text)

    def opened(self, name=OPEN, show_sources=False):
        answer = self.open_(name, show_sources)
        self.assertEqual(answer.status_code, 200, answer.text)

    def records(self, action=None):
        return [r for r in reversed(list(audit.newest_first())) if action is None or r["action"] == action]

    def usage(self):
        path = anonymous_qa.usage_path()
        return json.loads(path.read_text()) if path.exists() else None


class DefaultOffTests(RouteTestCase):
    def test_off_nothing_is_answered_and_nothing_opens(self):
        self.opened()
        with patch.object(settings, "rag_anonymous_qa", False):
            self.code(self.ask(), 404, "NOT_FOUND")
            self.code(self.open_(OTHER), 409, "ANONYMOUS_QA_OFF")
            found = self.get()
            self.assertEqual((found["enabled"], found["collection"], found["state"]), (False, OPEN, "unavailable"))
        self.pipeline.assert_not_called()
        self.assertIsNone(self.usage())

    def test_nothing_saved_is_not_found(self):
        self.code(self.ask(), 404, "NOT_FOUND")
        self.assertEqual(self.ask().json()["error"]["message"], "Anonymous questions aren't available here.")
        self.assertEqual(self.get()["state"], "closed")


class AccessTests(RouteTestCase):
    def test_signing_in_is_still_needed_everywhere_else(self):
        for method, path in (("GET", "/anonymous-qa/settings"), ("PUT", "/anonymous-qa/settings"),
                             ("POST", "/query"), ("GET", "/collections")):
            with self.subTest(route=f"{method} {path}"):
                answer = self.client.request(method, path, json={} if method != "GET" else None)
                self.code(answer, 401, "AUTH_REQUIRED")

    def test_only_an_engineer_in_a_browser_changes_it(self):
        answer = self.client.put("/anonymous-qa/settings", headers=self.as_("svc"),
                                 json={"collection": OPEN, "confirm_public": True})
        self.code(answer, 403, "KEY_NOT_ALLOWED")
        for who in ("dev", "user"):
            with self.subTest(who=who):
                self.assertEqual(self.open_(who=who).status_code, 403)
                self.assertEqual(self.client.get("/anonymous-qa/settings", headers=self.as_(who)).status_code, 403)
        foreign = {**self.as_("eng"), "Origin": "http://elsewhere.example"}
        answer = self.client.put("/anonymous-qa/settings", headers=foreign,
                                 json={"collection": OPEN, "confirm_public": True})
        self.code(answer, 403, "CROSS_ORIGIN_REFUSED")
        self.assertFalse(anonymous_qa.settings_path().exists())


class OpeningTests(RouteTestCase):
    def test_each_refusal_in_order(self):
        with patch.object(settings, "rag_anonymous_qa", False):
            self.code(self.open_(STAGING, confirm=False), 409, "ANONYMOUS_QA_OFF")
        answer = self.open_(STAGING, confirm=False)
        self.code(answer, 400, "CONFIRMATION_REQUIRED")
        self.assertIn("without signing in", answer.json()["error"]["message"])
        self.exists_error = ConnectionError("down")
        self.code(self.open_(STAGING), 409, "COLLECTION_NOT_OPENABLE")
        answer = self.open_(OPEN)
        self.code(answer, 503, "SERVICE_UNAVAILABLE")
        self.assertIn("Nothing was changed", answer.json()["error"]["message"])
        self.exists_error = None
        self.code(self.open_("Missing"), 404, "COLLECTION_NOT_FOUND")
        self.code(self.open_(SECRET), 409, "COLLECTION_RESTRICTED")
        self.assertFalse(anonymous_qa.settings_path().exists())
        self.pipeline.assert_not_called()

    def test_opening_saves_the_canonical_name_and_a_second_replaces_the_first(self):
        answer = self.open_("open1", show_sources=True)
        self.assertEqual(answer.status_code, 200, answer.text)
        found = answer.json()
        self.assertEqual((found["enabled"], found["collection"], found["show_sources"], found["state"]),
                         (True, OPEN, True, "open"))
        self.assertEqual(found["limits"], {"per_address_per_minute": 5, "per_minute": 20, "per_day": 500,
                                           "max_running": 2, "max_question_chars": 1000})
        self.assertEqual(found["today"], {"day": "2027-03-10", "questions": 0})
        self.assertEqual(json.loads(anonymous_qa.settings_path().read_text()),
                         {"collection": OPEN, "show_sources": True})
        self.opened(OTHER)
        self.assertEqual(self.get()["collection"], OTHER)
        records = self.records("anonymous-qa.settings")
        self.assertEqual([(r["collection"], r["details"]) for r in records],
                         [(OPEN, {"opened": True, "show_sources": True, "previous": None}),
                          (OTHER, {"opened": True, "show_sources": False, "previous": OPEN})])

    def test_closing_works_with_the_feature_off(self):
        self.opened()
        with patch.object(settings, "rag_anonymous_qa", False):
            answer = self.close_()
        self.assertEqual(answer.status_code, 200, answer.text)
        self.assertEqual((answer.json()["collection"], answer.json()["state"]), (None, "closed"))
        self.assertFalse(anonymous_qa.settings_path().exists())
        last = self.records("anonymous-qa.settings")[-1]
        self.assertEqual((last["collection"], last["details"]["opened"], last["details"]["previous"]),
                         (OPEN, False, OPEN))
        self.assertEqual(self.close_().status_code, 200)        # closing what is closed
        self.code(self.ask(), 404, "NOT_FOUND")

    def test_unknown_fields_are_refused(self):
        answer = self.client.put("/anonymous-qa/settings", headers=self.as_("eng"),
                                 json={"collection": OPEN, "confirm_public": True, "public": True})
        self.assertEqual(answer.status_code, 422)
        self.assertFalse(anonymous_qa.settings_path().exists())


class ScopeTests(RouteTestCase):
    def test_the_caller_cant_name_another_collection(self):
        self.opened()
        for extra in ({"collection": OTHER}, {"top_k": 50}, {"response_format": "developer"},
                      {"include_citations": True}):
            with self.subTest(extra=extra):
                self.assertEqual(self.ask(**extra).status_code, 422)
        self.pipeline.assert_not_called()
        self.assertEqual(self.ask().status_code, 200)
        self.assertEqual(self.pipeline.await_args.kwargs["collection"], OPEN)

    def test_a_restricted_collection_answers_not_found_even_if_forget_failed(self):
        self.opened()
        with patch.object(anonymous_qa, "forget", return_value=False):
            answer = self.client.put(f"/collections/{OPEN}/access", headers=self.as_("eng"),
                                     json={"restricted": True, "users": ["dev"], "service_principals": []})
        self.assertEqual(answer.status_code, 200, answer.text)
        self.assertTrue(anonymous_qa.settings_path().exists())
        self.code(self.ask(), 404, "NOT_FOUND")
        self.assertEqual(self.get()["state"], "unavailable")
        self.assertIsNone(self.usage())         # refused before counting

    def test_a_restricted_source_copy_answers_not_found(self):
        anonymous_qa.save_settings(STAGING, False)
        store.copy_collection_access(SECRET, STAGING)
        self.code(self.ask(), 404, "NOT_FOUND")

    def test_restricting_it_closes_it(self):
        self.opened()
        answer = self.client.put(f"/collections/{OPEN}/access", headers=self.as_("eng"),
                                 json={"restricted": True, "users": ["dev"], "service_principals": []})
        self.assertEqual(answer.status_code, 200, answer.text)
        self.assertFalse(anonymous_qa.settings_path().exists())
        self.assertTrue(self.records("collection.access")[-1]["details"].get("anonymous_qa_closed"))
        # Restricting another collection leaves it open.
        self.opened(OTHER)
        self.client.put(f"/collections/{OPEN}/access", headers=self.as_("eng"),
                        json={"restricted": False, "users": [], "service_principals": []})
        self.client.put(f"/collections/{OPEN}/access", headers=self.as_("eng"),
                        json={"restricted": True, "users": ["dev"], "service_principals": []})
        self.assertEqual(self.get()["collection"], OTHER)
        self.assertNotIn("anonymous_qa_closed", self.records("collection.access")[-1]["details"])

    def fake_client(self):
        def get(name):
            return SimpleNamespace(config=SimpleNamespace(get=lambda: SimpleNamespace(name=name[:1].upper() + name[1:])),
                                   aggregate=SimpleNamespace(over_all=lambda **kw: SimpleNamespace(total_count=1)))
        return SimpleNamespace(collections=SimpleNamespace(get=get, delete=lambda n: self.collections.discard(n),
                                                           exists=lambda n: n in self.collections,
                                                           list_all=lambda **kw: {}))

    def test_deleting_it_closes_it(self):
        self.opened()
        with patch.object(wc, "get_client", self.fake_client):
            wc._delete_collection_sync(OTHER)
            self.assertEqual(self.get()["collection"], OPEN)
            wc._delete_collection_sync("open1")
        self.assertFalse(anonymous_qa.settings_path().exists())
        self.code(self.ask(), 404, "NOT_FOUND")

    def test_a_setting_that_outlives_its_collection_reopens_the_name(self):
        # SPECIFICATIONS.md §2.9: the delete goes on and logs it; the setting stays.
        self.opened()
        with patch.object(wc, "get_client", self.fake_client), \
                patch.object(anonymous_qa, "forget", side_effect=OSError("disk full")), \
                self.assertLogs(wc.log.name, "ERROR") as logged:
            wc._delete_collection_sync(OPEN)
        self.assertIn("Could not remove the anonymous Q&A setting of deleted collection", logged.output[-1])
        self.assertNotIn(OPEN, self.collections)
        self.assertEqual(self.get()["collection"], OPEN)
        self.code(self.ask(), 404, "NOT_FOUND")
        # A later collection of the name, open to every account, is answered without a new confirmation.
        self.collections.add(OPEN)
        self.assertEqual(self.ask().status_code, 200)
        self.assertEqual(self.close_().status_code, 200)
        self.code(self.ask(), 404, "NOT_FOUND")

    def test_a_damaged_settings_file_opens_nothing_and_is_logged_once(self):
        path = anonymous_qa.settings_path()
        path.parent.mkdir(parents=True)
        for text in ("{", "[]", '{"collection": "Open1"}', '{"collection": "", "show_sources": false}',
                     '{"collection": "Open1", "show_sources": "yes"}',
                     '{"collection": "Open1", "show_sources": false, "extra": 1}'):
            with self.subTest(text=text):
                path.write_text(text)
                with self.assertLogs("services.anonymous_qa", "WARNING") as logged:
                    self.code(self.ask(), 404, "NOT_FOUND")
                    self.code(self.ask(), 404, "NOT_FOUND")
                    found = self.get()
                self.assertEqual(len(logged.records), 1, logged.output)
                self.assertEqual((found["collection"], found["state"]), (None, "unavailable"))
        self.pipeline.assert_not_called()
        self.opened()                       # PUT overwrites it
        self.assertEqual(self.ask().status_code, 200)


class PipelineTests(RouteTestCase):
    def test_the_saved_settings_end_user_format_and_no_sources(self):
        self.opened()
        answer = self.ask("  " + QUESTION + "\n")
        self.assertEqual(answer.status_code, 200, answer.text)
        self.assertEqual(answer.json(), {"answer": "Seven days.", "reference_text": None, "citations": None})
        self.resolve.assert_called_once_with(OPEN)
        self.assertEqual(self.pipeline.await_args.kwargs,
                         {"question": QUESTION, "collection": OPEN, **SAVED, "include_citations": False,
                          "response_format": "end_user"})
        self.metrics.assert_awaited_once_with(collection=OPEN, retrieval_mode="bm25", retrieval_ms=11, llm_ms=22,
                                              chunks_retrieved=1)

    def test_sources_when_shown(self):
        self.opened(show_sources=True)
        answer = self.ask()
        self.assertEqual(answer.json()["citations"], RESULT["citations"])
        self.assertIs(self.pipeline.await_args.kwargs["include_citations"], True)

    def test_sources_leave_out_where_they_come_from(self):
        # Visitors see file, chunk, score and excerpt only, never #1108's origin fields.
        self.opened(show_sources=True)
        origin = {"source_date": "2024-05-01", "added_at": "2024-05-02T00:00:00Z", "page": 4,
                  "start_seconds": 1.5, "end_seconds": 9.0, "link": "https://example.com/lease.pdf#page=4",
                  "transcript": True}
        self.pipeline.return_value = {**RESULT, "citations": [{**RESULT["citations"][0], **origin}]}
        citations = self.ask().json()["citations"]
        self.assertEqual(citations, RESULT["citations"])
        self.assertEqual(set(citations[0]), {"source_file", "chunk_index", "score", "excerpt"})

    def test_a_reference_reply_is_not_counted_in_the_metrics(self):
        self.opened()
        self.pipeline.return_value = {**RESULT, "answer": "Ref.", "reference_text": "Ref."}
        self.assertEqual(self.ask().json()["reference_text"], "Ref.")
        self.metrics.assert_not_awaited()

    def test_failures_are_a_503_naming_nothing(self):
        self.opened()
        for error in (rag_pipeline.ServiceUnavailable("weaviate"), rag_pipeline.ServiceUnavailable("weaviate", "ollama"),
                      AnswerModelError("overloaded"), InvalidAnswerSettings(OPEN, "bad temperature"),
                      InvalidReferenceSource("ref.txt", "missing")):
            with self.subTest(error=repr(error)):
                self.pipeline.side_effect = error
                with self.assertLogs("routers.anonymous_qa", "DEBUG") if isinstance(
                        error, rag_pipeline.ServiceUnavailable) else _nothing():
                    answer = self.ask()
                self.code(answer, 503, "SERVICE_UNAVAILABLE")
                self.assertEqual(answer.json()["error"]["message"], "Anonymous questions can't be answered right now.")
                for word in (OPEN, "weaviate", "ollama", "temperature", "ref.txt"):
                    self.assertNotIn(word, answer.text)
        self.assertEqual(anonymous_qa.limiter.running, 0)
        self.assertEqual(self.usage()["questions"], 5)      # admitted, then failed: each counts

    def test_a_missing_collection_is_not_found(self):
        self.opened()
        self.collections.discard(OPEN)
        self.code(self.ask(), 404, "NOT_FOUND")
        self.collections.add(OPEN)
        self.exists_error = ConnectionError("down")
        self.code(self.ask(), 404, "NOT_FOUND")
        self.pipeline.assert_not_called()
        self.assertEqual(anonymous_qa.limiter.running, 0)

    def test_the_question_length(self):
        self.opened()
        for question in ("", "   \n"):
            self.code(self.ask(question), 422, "QUESTION_EMPTY")
        answer = self.ask("x" * 1001)
        self.code(answer, 422, "QUESTION_TOO_LONG")
        self.assertEqual(answer.json()["error"]["detail"], {"max_chars": 1000})
        self.assertEqual(self.ask(" " + "x" * 1000 + " ").status_code, 200)
        self.assertEqual(self.usage()["questions"], 1)


class _nothing:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class LimitTests(RouteTestCase):
    def setUp(self):
        super().setUp()
        self.opened()

    def test_per_address(self):
        self.now -= 3600                                    # all within one UTC day
        for _ in range(5):
            self.assertEqual(self.ask().status_code, 200)
        answer = self.ask()
        self.code(answer, 429, "ADDRESS_RATE_LIMITED")
        self.assertEqual(answer.headers["Retry-After"], "60")
        self.now += 25
        self.assertEqual(self.ask().headers["Retry-After"], "35")
        self.assertEqual(self.ask(address="198.51.100.8").status_code, 200)
        self.now += 35
        self.assertEqual(self.ask().status_code, 200)
        self.assertEqual(self.usage()["questions"], 7)      # refusals count toward nothing

    def test_all_addresses(self):
        with patch.object(settings, "anonymous_qa_per_minute", 3):
            for n in range(3):
                self.assertEqual(self.ask(address=f"198.51.100.{n}").status_code, 200)
                self.now += 10
            answer = self.ask(address="198.51.100.99")
            self.code(answer, 429, "RATE_LIMITED")
            self.assertEqual(answer.headers["Retry-After"], "30")
            self.now += 30
            self.assertEqual(self.ask(address="198.51.100.99").status_code, 200)

    def test_per_day_survives_a_restart_and_ends_at_midnight(self):
        with patch.object(settings, "anonymous_qa_per_day", 2):
            self.assertEqual(self.ask(address="a").status_code, 200)
            self.assertEqual(self.ask(address="b").status_code, 200)
            answer = self.ask(address="c")
            self.code(answer, 429, "DAILY_LIMIT_REACHED")
            self.assertEqual(answer.headers["Retry-After"], "60")       # to the next UTC midnight
            self.assertEqual(self.usage(), {"day": "2027-03-10", "questions": 2})
            with patch.object(anonymous_qa, "limiter", anonymous_qa.Limiter()):      # a restart
                self.code(self.ask(address="d"), 429, "DAILY_LIMIT_REACHED")
                self.now += 60
                self.assertEqual(self.ask(address="d").status_code, 200)
            self.assertEqual(self.usage(), {"day": "2027-03-11", "questions": 1})
            self.assertEqual(self.get()["today"], {"day": "2027-03-11", "questions": 1})

    def test_no_daily_cap_still_counts(self):
        with patch.object(settings, "anonymous_qa_per_day", 0):
            for n in range(3):
                self.assertEqual(self.ask(address=str(n)).status_code, 200)
        self.assertEqual(self.usage()["questions"], 3)

    def test_the_count_is_written_before_the_model_is_asked(self):
        seen = []

        async def run_query(**kwargs):
            seen.append(self.usage())
            return dict(RESULT)

        self.pipeline.side_effect = run_query
        self.ask()
        self.assertEqual(seen, [{"day": "2027-03-10", "questions": 1}])

    def test_the_running_limit_refuses_at_once(self):
        refusals = []

        async def run_query(**kwargs):
            refusals.append(await anonymous_qa.limiter.admit("other"))
            return dict(RESULT)

        self.pipeline.side_effect = run_query
        with patch.object(settings, "anonymous_qa_max_running", 1):
            self.assertEqual(self.ask().status_code, 200)
        self.assertEqual((refusals[0].code, refusals[0].retry_after), ("TOO_MANY_RUNNING", 5))
        self.assertEqual(anonymous_qa.limiter.running, 0)

    def test_the_running_limit_on_the_route(self):
        async def fill():
            await anonymous_qa.limiter.admit("x")
            await anonymous_qa.limiter.admit("y")

        asyncio.run(fill())
        answer = self.ask()
        self.code(answer, 429, "TOO_MANY_RUNNING")
        self.assertEqual(answer.headers["Retry-After"], "5")
        self.assertEqual(self.usage()["questions"], 2)
        asyncio.run(anonymous_qa.limiter.release())
        self.assertEqual(self.ask().status_code, 200)

    def test_a_damaged_usage_file_refuses_every_question(self):
        for text in ("{", '{"day": "2027-03-10"}', '{"day": "2027-03-10", "questions": -1}',
                     '{"day": "2027-03-10", "questions": 1.5}', '{"day": 1, "questions": 1}'):
            with self.subTest(text=text):
                anonymous_qa.usage_path().write_text(text)
                with self.assertLogs("routers.anonymous_qa", "ERROR") as logged:
                    answer = self.ask()
                self.code(answer, 503, "SERVICE_UNAVAILABLE")
                self.assertIn(str(anonymous_qa.usage_path()), logged.output[0])
                self.assertEqual(self.get()["state"], "unavailable")
        self.pipeline.assert_not_called()
        anonymous_qa.usage_path().unlink()                  # the operator removes it
        self.assertEqual(self.ask().status_code, 200)

    def test_an_address_is_forgotten_after_its_minute(self):
        self.ask(address="203.0.113.1")
        self.assertIn("203.0.113.1", anonymous_qa.limiter.per_address)
        self.now += 61
        self.ask(address="203.0.113.2")
        self.assertEqual(list(anonymous_qa.limiter.per_address), ["203.0.113.2"])

    def test_without_x_real_ip_the_client_host_counts(self):
        for _ in range(5):
            self.assertEqual(self.ask(address=None, headers={"X-Forwarded-For": "1.2.3.4"}).status_code, 200)
        self.code(self.ask(address=None, headers={"X-Forwarded-For": "5.6.7.8"}), 429, "ADDRESS_RATE_LIMITED")


class CrossSiteTests(RouteTestCase):
    def test_another_site_is_refused_and_counts_nothing(self):
        self.opened()
        for headers in ({"Origin": "http://elsewhere.example"}, {"Origin": "null"},
                        {"Sec-Fetch-Site": "cross-site"}, {"Sec-Fetch-Site": "same-site"}):
            with self.subTest(headers=headers):
                self.code(self.ask(headers=headers), 403, "CROSS_ORIGIN_REFUSED")
        self.assertIsNone(self.usage())
        for headers in ({}, {"Origin": ORIGIN}, {"Sec-Fetch-Site": "same-origin"}, {"Sec-Fetch-Site": "none"}):
            with self.subTest(headers=headers):
                self.assertEqual(self.ask(headers=headers).status_code, 200)


class NoPersonalDataTests(RouteTestCase):
    def test_no_question_answer_or_address_is_kept(self):
        self.opened(show_sources=True)
        question, address = "Zebra-marker question 4417?", "203.0.113.219"
        self.pipeline.return_value = {**RESULT, "answer": "Answer-marker 9921."}
        stream = io.StringIO()
        handler = logging.StreamHandler(stream)
        handler.setLevel(logging.DEBUG)
        root = logging.getLogger()
        level = root.level
        root.addHandler(handler)
        root.setLevel(logging.DEBUG)
        try:
            with patch.object(settings, "audit_log_questions", True):
                before = len(self.records())
                self.assertEqual(self.ask(question, address=address).status_code, 200)
                self.pipeline.side_effect = rag_pipeline.ServiceUnavailable("ollama")
                self.assertEqual(self.ask(question, address=address).status_code, 503)
                self.pipeline.side_effect = None
                for _ in range(5):
                    self.ask(question, address=address)              # the last is refused
                self.assertEqual(len(self.records()), before)
        finally:
            root.removeHandler(handler)
            root.setLevel(level)
        logged = stream.getvalue()
        for marker in ("Zebra-marker", "Answer-marker", address):
            with self.subTest(marker=marker):
                self.assertNotIn(marker, logged)
                for folder in (self.root / "uploads", self.root / "audit"):
                    for path in folder.rglob("*"):
                        if path.is_file():
                            self.assertNotIn(marker.encode(), path.read_bytes(), path)


if __name__ == "__main__":
    unittest.main(verbosity=2)
