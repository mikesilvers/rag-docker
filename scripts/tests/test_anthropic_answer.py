"""The optional hosted answer model (#1105): its settings, the request sent to
the Anthropic API, every failure, where the key must not appear, a collection's
answer settings with each provider, the health and model checks, and the overlay.

The Anthropic API is mocked at the HTTP transport, under the real SDK: no
network, no key. Runs with the API's dependencies: in the built API image with
no network, as `07_settings.sh` does,

    docker run --rm --network none -v "$PWD:/repo:ro" -w /repo -e RAG_TEST_API_DIR=/repo/api \\
      "$(docker compose images -q api)" python scripts/tests/test_anthropic_answer.py

or on the host with them installed.
"""
import asyncio
import io
import json
import logging
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

API_DIR = os.environ.get("RAG_TEST_API_DIR") or str(Path(__file__).resolve().parents[2] / "api")
sys.path.insert(0, API_DIR)
ROOT = Path(API_DIR).parent

import httpx
import httpx2
from pydantic import SecretStr, ValidationError

import test_answer_config as rules  # the script's own directory: collections with answer settings (#1106)
import config
from config import settings
from models.schemas import QueryRequest
from routers import query
from services import anthropic_client, importer, ollama_client, rag_pipeline, telemetry
from services.anthropic_client import AnswerModelError

KEY = "made-up-key-0123456789"
QUESTION = "What does the zebra clause say?"
PASSAGE = "The zebra clause says seven days."
NAMES = ("ANSWER_LLM_PROVIDER", "ANTHROPIC_MODEL", "ANTHROPIC_API_KEY", "ANTHROPIC_API_KEY_FILE")


def load(**env):
    """config.Settings() with only these four settings set."""
    with patch.dict(os.environ, env):
        for name in NAMES:
            if name not in env:
                os.environ.pop(name, None)
        return config.Settings(_env_file=None)


def message(*content, stop="end_turn"):
    content = content or ({"type": "thinking", "thinking": "private thoughts", "signature": "s"},
                          {"type": "text", "text": "Seven "}, {"type": "text", "text": "days."})
    return {"id": "msg_1", "type": "message", "role": "assistant", "model": "claude-opus-5-5",
            "content": list(content), "stop_reason": stop, "stop_sequence": None,
            "usage": {"input_tokens": 1, "output_tokens": 1}}


def reply(status=200, body=None, **headers):
    return lambda request: httpx2.Response(
        status, json=message() if body is None else body,
        headers={"request-id": "req_test1", **{k.replace("_", "-"): v for k, v in headers.items()}})


def error(status, **headers):
    """An error whose body repeats the question, as a real one may."""
    return reply(status, {"type": "error", "error": {"type": "x", "message": f"bad: {QUESTION}"}}, **headers)


@contextmanager
def hosted(handler=None, key=KEY, model="claude-opus-5-5"):
    """The hosted mode, with the requests that reach `handler` collected. The
    SDK's waits between retries are recorded, not waited."""
    requests, waits = [], []
    handler = handler or reply()

    async def transport(request):
        requests.append(request)
        result = handler(request)
        return await result if asyncio.iscoroutine(result) else result

    async def no_wait(seconds):
        waits.append(seconds)

    def client(sdk):
        return sdk.DefaultAsyncHttpxClient(follow_redirects=False,
                                           transport=httpx2.MockTransport(transport))

    with patch.object(settings, "answer_llm_provider", "anthropic"), \
            patch.object(settings, "anthropic_model", model), \
            patch.object(settings, "anthropic_api_key", SecretStr(key)), \
            patch.object(anthropic_client, "_http_client", client), \
            patch("anyio.sleep", no_wait):
        yield SimpleNamespace(requests=requests, waits=waits)


@contextmanager
def all_logs():
    """Everything logged at DEBUG by any logger, as text."""
    out, root = io.StringIO(), logging.getLogger()
    handler, level = logging.StreamHandler(out), root.level
    root.addHandler(handler)
    root.setLevel(logging.DEBUG)
    try:
        yield out
    finally:
        root.removeHandler(handler)
        root.setLevel(level)


def ask(system="System text", user=QUESTION):
    return asyncio.run(anthropic_client.chat(system, user))


# ── Start-up ─────────────────────────────────────────────────────────────────

class StartupTests(unittest.TestCase):
    SCRIPT = """
import asyncio, logging, sys
from unittest.mock import AsyncMock, patch
logging.basicConfig(level=logging.WARNING, stream=sys.stderr)
sys.path.insert(0, sys.argv[1])
from main import app, lifespan
from services import importer, packager, weaviate_client as wc
async def run():
    with patch.object(wc, 'sweep_staging', new=AsyncMock(return_value=[])), \\
         patch.object(importer, 'sweep_interrupted_imports', return_value=[]), \\
         patch.object(importer, 'sweep_stale_workdirs', return_value=[]), \\
         patch.object(packager, 'sweep_build_leftovers', return_value=[]), \\
         patch.object(wc, 'close_client'):
        async with lifespan(app):
            print('SERVING')
asyncio.run(run())
"""

    def start(self, **extra):
        """What the API logs while it starts, in a process of its own."""
        with tempfile.TemporaryDirectory() as folder:
            env = {k: v for k, v in os.environ.items() if k not in NAMES}
            env.update(UPLOAD_DIR=folder, EXPORTS_DIR=f"{folder}/exports", SOURCES_DIR=f"{folder}/sources",
                       AUDIT_DIR=f"{folder}/audit", PREPARATION_DIR=f"{folder}/preparation",
                       OLLAMA_MODELS_DIR=f"{folder}/ollama-models", AUTH_DIR=f"{folder}/auth", **extra)
            result = subprocess.run([sys.executable, "-c", self.SCRIPT, API_DIR], capture_output=True,
                                    text=True, timeout=120, cwd=API_DIR, env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("SERVING", result.stdout, result.stderr)
        return result.stdout + result.stderr

    def test_the_hosted_mode_warns_that_questions_leave_the_host(self):
        logged = self.start(ANSWER_LLM_PROVIDER="anthropic", ANTHROPIC_API_KEY=KEY)
        self.assertEqual(logged.count("Questions are answered by the Anthropic API (claude-opus-5-5)"), 1, logged)
        self.assertIn("leave this host", logged)
        self.assertIn("(with their source file names, in the engineer format)", logged)  # #1167
        self.assertNotIn(KEY, logged)

    def test_the_local_mode_says_nothing_about_it(self):
        self.assertNotIn("Anthropic", self.start())


# ── Settings ─────────────────────────────────────────────────────────────────

class SettingsTests(unittest.TestCase):
    def refused(self, **env):
        with self.assertRaises(ValidationError) as caught:
            load(**env)
        lines = config.refusal_lines(caught.exception)
        self.assertEqual(len(lines), 1)
        self.assertTrue(lines[0].startswith("Settings refused: "), lines)
        for text in (lines[0], str(caught.exception)):
            self.assertNotIn("made-up-key", text)
        return lines[0]

    def test_the_default_is_the_local_model(self):
        for env in ({}, {"ANSWER_LLM_PROVIDER": ""}, {"ANSWER_LLM_PROVIDER": "ollama"}):
            with self.subTest(env=env):
                self.assertFalse(load(**env).hosted_answers)

    def test_with_ollama_the_other_three_cannot_stop_the_api(self):
        found = load(ANTHROPIC_MODEL="not a model!", ANTHROPIC_API_KEY="made-up-key x",
                     ANTHROPIC_API_KEY_FILE="/nonexistent/key")
        self.assertFalse(found.hosted_answers)

    def test_key_from_the_variable(self):
        found = load(ANSWER_LLM_PROVIDER="anthropic", ANTHROPIC_API_KEY=f" {KEY}\n", ANTHROPIC_API_KEY_FILE="",
                     ANTHROPIC_MODEL="")
        self.assertTrue(found.hosted_answers)
        self.assertEqual(found.anthropic_model, "claude-opus-5-5")
        self.assertEqual(found.anthropic_api_key.get_secret_value(), KEY)
        self.assertNotIn(KEY, repr(found) + str(found) + found.model_dump_json())

    def test_key_from_the_file(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "key"
            path.write_text(KEY + "\n")
            found = load(ANSWER_LLM_PROVIDER="anthropic", ANTHROPIC_API_KEY_FILE=str(path),
                         ANTHROPIC_MODEL="claude-haiku-5-5")
        self.assertEqual(found.anthropic_model, "claude-haiku-5-5")
        self.assertEqual(found.anthropic_api_key.get_secret_value(), KEY)
        self.assertNotIn(KEY, repr(found))

    def test_unknown_provider(self):
        for value in ("Anthropic", "claude", "openai", " ollama"):
            with self.subTest(value=value):
                self.assertEqual(self.refused(ANSWER_LLM_PROVIDER=value),
                                 "Settings refused: ANSWER_LLM_PROVIDER must be exactly ollama or anthropic")

    def test_exactly_one_key_setting(self):
        self.assertIn("neither is set", self.refused(ANSWER_LLM_PROVIDER="anthropic"))
        self.assertIn("both are set", self.refused(ANSWER_LLM_PROVIDER="anthropic", ANTHROPIC_API_KEY=KEY,
                                                   ANTHROPIC_API_KEY_FILE="/nonexistent/key"))

    def test_malformed_keys(self):
        for value in ("made-up-key with-space", "made-up-key\nsecond", "made-up-key-\u00e9", "made-up-key" * 100):
            with self.subTest(value=value[:30]):
                self.assertIn("ANTHROPIC_API_KEY doesn't hold a key",
                              self.refused(ANSWER_LLM_PROVIDER="anthropic", ANTHROPIC_API_KEY=value))
        self.assertIn("ANTHROPIC_API_KEY holds no key",
                      self.refused(ANSWER_LLM_PROVIDER="anthropic", ANTHROPIC_API_KEY="  "))

    def test_bad_key_files(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "key"
            cases = ((b"", "holds no key"), (b"\n \n", "holds no key"), (b"made-up-key\nmade-up-key", "doesn't hold"),
                     (b"made-up-key\xff", "doesn't hold"), (b"made-up-key" * 5000, "doesn't hold"))
            for content, problem in cases:
                with self.subTest(content=content[:20]):
                    path.write_bytes(content)
                    line = self.refused(ANSWER_LLM_PROVIDER="anthropic", ANTHROPIC_API_KEY_FILE=str(path))
                    self.assertIn(f"ANTHROPIC_API_KEY_FILE {problem}", line)
            for missing, kind in ((str(path) + "2", "FileNotFoundError"), (folder, "IsADirectoryError")):
                line = self.refused(ANSWER_LLM_PROVIDER="anthropic", ANTHROPIC_API_KEY_FILE=missing)
                self.assertTrue(line.endswith(f"ANTHROPIC_API_KEY_FILE can't be read ({kind})"), line)

    def test_bad_model_ids(self):
        for value in ("claude opus", "claude/opus", "x" * 101, "claude\n"):
            with self.subTest(value=value[:20]):
                self.assertIn("ANTHROPIC_MODEL must be", self.refused(
                    ANSWER_LLM_PROVIDER="anthropic", ANTHROPIC_API_KEY=KEY, ANTHROPIC_MODEL=value))

    def test_the_api_stops_with_one_line(self):
        env = {k: v for k, v in os.environ.items() if k not in NAMES}
        env.update(ANSWER_LLM_PROVIDER="anthropic", ANTHROPIC_API_KEY="made-up-key second")
        run = subprocess.run([sys.executable, "-c", "import config"], cwd=API_DIR, env=env,
                             capture_output=True, text=True)
        self.assertEqual(run.returncode, 1)
        self.assertEqual(len(run.stderr.splitlines()), 1, run.stderr)
        self.assertNotIn("made-up-key", run.stdout + run.stderr)


# ── The request ──────────────────────────────────────────────────────────────

class RequestTests(unittest.TestCase):
    def test_what_is_sent_and_returned(self):
        with hosted(model="claude-sonnet-5-5") as calls:
            self.assertEqual(ask(), "Seven days.")        # the text blocks, without the thinking
        (request,) = calls.requests
        self.assertEqual((request.method, str(request.url)), ("POST", "https://api.anthropic.com/v1/messages"))
        self.assertEqual(request.headers["authorization"], f"Bearer {KEY}")     # how this SDK sends the key
        self.assertNotIn(KEY, str(request.url) + request.content.decode())
        self.assertNotIn("traceparent", request.headers)
        # The whole body: no temperature, no streaming, no metadata about the caller.
        self.assertEqual(json.loads(request.content), {
            "model": "claude-sonnet-5-5", "max_tokens": 16000, "system": "System text",
            "messages": [{"role": "user", "content": QUESTION}]})

    def test_the_environment_cannot_redirect_it(self):
        with hosted() as plain:
            ask()
        planted = "authorization: Bearer other\nanthropic-version: 1999-01-01\nx-planted: yes"
        with patch.dict(os.environ, {"ANTHROPIC_BASE_URL": "http://elsewhere.test", "ANTHROPIC_API_KEY": "other",
                                     "ANTHROPIC_AUTH_TOKEN": "other", "ANTHROPIC_CUSTOM_HEADERS": planted}), \
                hosted() as calls:
            ask()
        (request,) = calls.requests
        self.assertEqual(request.url.host, "api.anthropic.com")
        self.assertEqual(request.headers["authorization"], f"Bearer {KEY}")
        self.assertEqual(request.headers["anthropic-version"], plain.requests[0].headers["anthropic-version"])
        self.assertNotIn("x-planted", request.headers)

    def test_a_redirect_is_not_followed(self):
        with hosted(reply(307, {}, location="http://elsewhere.test/")) as calls:
            with self.assertRaises(AnswerModelError) as caught:
                ask()
        self.assertEqual(caught.exception.reason, "request_refused")
        self.assertEqual({r.url.host for r in calls.requests}, {"api.anthropic.com"})

    def test_the_real_client_does_not_follow_redirects(self):
        self.assertFalse(anthropic_client._http_client(anthropic_client._sdk()).follow_redirects)

    def test_with_ollama_the_sdk_is_not_imported(self):
        env = {k: v for k, v in os.environ.items() if k not in NAMES}
        code = "import sys; import routers.query; sys.exit('anthropic' in sys.modules)"
        run = subprocess.run([sys.executable, "-c", code], cwd=API_DIR, env=env, capture_output=True, text=True)
        self.assertEqual(run.returncode, 0, run.stderr[-500:])


# ── Failures ─────────────────────────────────────────────────────────────────

class FailureTests(unittest.TestCase):
    def fails(self, handler, reason, requests=1):
        with hosted(handler) as calls, all_logs() as logs:
            with self.assertRaises(AnswerModelError) as caught:
                ask()
        exc = caught.exception
        self.assertEqual((exc.reason, str(exc)), (reason, reason))
        self.assertEqual(len(calls.requests), requests)
        ours = [line for line in logs.getvalue().splitlines() if "gave no answer" in line]
        self.assertEqual(len(ours), 1, logs.getvalue())
        for text in (KEY, QUESTION, "zebra", "private thoughts"):
            self.assertNotIn(text, logs.getvalue())
        # Nothing of the SDK's exception, whose text holds the response body.
        self.assertIsNone(exc.__context__)
        self.assertEqual(str(exc.__cause__ or ""), "")
        return exc, ours[0]

    def test_by_status(self):
        cases = {400: "request_refused", 401: "key_refused", 402: "billing", 403: "key_refused",
                 404: "model_not_found", 413: "request_refused", 418: "request_refused", 422: "request_refused"}
        for status, reason in cases.items():
            with self.subTest(status=status):
                _, line = self.fails(error(status), reason)
                self.assertIn(f"HTTP status {status}, request ID req_test1", line)

    def test_retried_statuses(self):
        cases = {408: "unavailable", 409: "unavailable", 429: "rate_limited", 500: "unavailable",
                 503: "unavailable", 529: "unavailable"}
        for status, reason in cases.items():
            with self.subTest(status=status):
                self.fails(error(status), reason, requests=3)

    def test_a_retry_can_answer(self):
        replies = [error(529), error(429, retry_after="7"), reply()]
        with hosted(lambda request: replies.pop(0)(request)) as calls:
            self.assertEqual(ask(), "Seven days.")
        self.assertEqual(len(calls.waits), 2)
        self.assertEqual(calls.waits[1], 7)

    def test_connection_and_timeout(self):
        def raising(exc):
            def handler(request):
                raise exc
            return handler
        exc, _ = self.fails(raising(httpx2.ConnectError("zebra")), "unavailable", requests=3)
        self.assertEqual(telemetry.error_type(exc), "connection")
        exc, _ = self.fails(raising(httpx2.ReadTimeout("zebra")), "unavailable", requests=3)
        self.assertEqual(telemetry.error_type(exc), "timeout")

    def test_the_overall_limit(self):
        async def slow(request):
            await asyncio.Event().wait()
        with patch.object(anthropic_client, "CALL_SECONDS", 0.05):
            exc, _ = self.fails(slow, "unavailable")
        self.assertEqual(telemetry.error_type(exc), "timeout")
        # A question's two calls fit in the proxy's 300 s.
        self.assertLess(2 * anthropic_client.CALL_SECONDS, 300)

    def test_a_long_retry_after_ends_at_the_overall_limit(self):
        async def forever(seconds):
            await asyncio.Event().wait()
        with patch.object(anthropic_client, "CALL_SECONDS", 0.2), hosted(error(429, retry_after="50")) as calls, \
                patch("anyio.sleep", forever), self.assertRaises(AnswerModelError) as caught:
            ask()
        self.assertEqual((caught.exception.reason, len(calls.requests)), ("unavailable", 1))

    def test_unreadable_replies(self):
        for name, response in (
                ("text", httpx2.Response(200, text="zebra", headers={"content-type": "text/plain"})),
                ("broken JSON", httpx2.Response(200, text="{zebra", headers={"content-type": "application/json"})),
                ("another object", httpx2.Response(200, json={"zebra": 1})),
                ("a list", httpx2.Response(200, json=["zebra"]))):
            with self.subTest(name):
                self.fails(lambda request, response=response: response, "unavailable")

    def test_unusable_answers(self):
        text = {"type": "text", "text": "Half an answ"}
        self.fails(reply(body=message(text, stop="refusal")), "declined")
        for stop in ("max_tokens", "pause_turn", "model_context_window_exceeded", "zebra"):
            with self.subTest(stop=stop):
                self.fails(reply(body=message(text, stop=stop)), "incomplete")
        self.fails(reply(body=message({"type": "thinking", "thinking": "private thoughts", "signature": "s"})),
                   "incomplete")
        self.fails(reply(body=message({"type": "text", "text": " \n"})), "incomplete")

    def test_a_strange_request_id_is_not_logged(self):
        _, line = self.fails(error(400, request_id="zebra zebra"), "request_refused")
        self.assertIn("request ID none", line)

    def test_cancellation_passes_through(self):
        async def slow(request):
            await asyncio.Event().wait()

        async def run():
            task = asyncio.create_task(anthropic_client.chat("s", "u"))
            await asyncio.sleep(0.05)
            task.cancel()
            await task
        # asyncio's own sleep here: hosted() replaces only anyio's.
        with hosted(slow), self.assertRaises(asyncio.CancelledError):
            asyncio.run(run())


class SecrecyTests(unittest.TestCase):
    def test_nothing_private_is_logged_after_a_success(self):
        # A subprocess, so that the SDK is imported with its debug logging asked for.
        code = (
            "import asyncio, logging, sys\n"
            "logging.basicConfig(level=logging.DEBUG)\n"
            "sys.path.insert(0, sys.argv[1])\n"
            "import test_anthropic_answer as t\n"
            "with t.hosted():\n"
            "    assert t.ask() == 'Seven days.'\n")
        env = {**os.environ, "ANTHROPIC_LOG": "debug", "RAG_TEST_API_DIR": API_DIR}
        run = subprocess.run([sys.executable, "-c", code, str(Path(__file__).resolve().parent)],
                             cwd=API_DIR, env=env, capture_output=True, text=True)
        self.assertEqual(run.returncode, 0, run.stderr[-1000:])
        self.assertIn("DEBUG", run.stderr)         # debug logging was on
        for text in (KEY, "zebra", "System text", "Seven", "private thoughts"):
            self.assertNotIn(text, run.stdout + run.stderr)

    def test_telemetry_gets_only_the_name(self):
        self.assertIn("anthropic.chat", telemetry.SPAN_NAMES)
        self.assertIn("anthropic.chat", telemetry.DEPENDENCIES)
        seen = []
        real = telemetry.span

        def span(name, *args, **kwargs):
            seen.append((name, args, kwargs))
            return real(name, *args, **kwargs)
        with patch.object(telemetry, "span", span), hosted():
            ask()
        self.assertEqual(seen, [("anthropic.chat", (), {})])


# ── A question, with each provider ───────────────────────────────────────────

class QueryTests(unittest.TestCase):
    def ask(self, response_format="end_user", chat=None):
        chunks = [{"content": PASSAGE, "source_file": "a.txt", "chunk_index": 0, "score": 0.9}]
        self.embed = AsyncMock(return_value=[0.1])
        self.chat = chat or AsyncMock(side_effect=["Rewritten", "Local answer"])
        body = QueryRequest(question=QUESTION, collection="Docs", retrieval_mode="hnsw",
                            response_format=response_format)
        with patch.object(ollama_client, "chat", self.chat), patch.object(ollama_client, "embed", self.embed), \
                patch.object(rag_pipeline.wc, "near_vector_query", AsyncMock(return_value=chunks)), \
                patch.object(query.access, "check", AsyncMock(return_value=True)), \
                patch.object(query.wc, "collection_exists", AsyncMock(return_value=True)), \
                patch.object(query.metrics, "record", AsyncMock()):
            return asyncio.run(query.run_query(body))

    def test_ollama_answers_by_default(self):
        with patch.object(anthropic_client, "chat", AsyncMock()) as claude:
            result = self.ask()
        self.assertEqual(result.answer, "Local answer")
        self.assertEqual(self.chat.await_count, 2)
        self.embed.assert_awaited_once_with("Rewritten")
        claude.assert_not_called()

    def test_claude_rewrites_and_answers(self):
        for response_format in ("end_user", "engineer"):
            with self.subTest(response_format), hosted() as calls:
                result = self.ask(response_format)
                self.assertEqual(len(calls.requests), 2)
                self.chat.assert_not_called()           # no local answer
                self.embed.assert_awaited_once()        # the embedding stays local
                rewrite, answer = (json.loads(r.content) for r in calls.requests)
                self.assertEqual(rewrite["system"], rag_pipeline.REFORMULATE_SYSTEM)
                self.assertNotIn(PASSAGE, json.dumps(rewrite))
                self.assertIn(PASSAGE, answer["messages"][0]["content"])
                self.assertIn("Seven days.", result.model_dump_json())
                self.assertNotIn("private thoughts", result.model_dump_json())

    def test_a_temperature_is_not_sent(self):
        with hosted() as calls:
            asyncio.run(rag_pipeline._answer_llm("s", "u", temperature=0.2))
        self.assertNotIn("temperature", json.loads(calls.requests[0].content))
        chat = AsyncMock(return_value="x")
        with patch.object(ollama_client, "chat", chat):
            asyncio.run(rag_pipeline._answer_llm("s", "u", temperature=0.2))
        chat.assert_called_once_with("s", "u", temperature=0.2)

    def test_the_error_answers(self):
        cases = ((error(401), 502, "ANSWER_MODEL_ERROR", "key_refused"),
                 (error(402), 502, "ANSWER_MODEL_ERROR", "billing"),
                 (error(404), 502, "ANSWER_MODEL_ERROR", "model_not_found"),
                 (error(400), 502, "ANSWER_MODEL_ERROR", "request_refused"),
                 (error(429), 503, "ANSWER_MODEL_ERROR", "rate_limited"),
                 (error(529), 503, "SERVICE_UNAVAILABLE", None),
                 (reply(body=message(stop="refusal")), 502, "ANSWER_MODEL_ERROR", "declined"),
                 (reply(body=message(stop="max_tokens")), 502, "ANSWER_MODEL_ERROR", "incomplete"))
        for handler, status, code, reason in cases:
            with self.subTest(reason=reason), hosted(handler):
                response = self.ask()
                body = json.loads(response.body)["error"]
                self.assertEqual((response.status_code, body["code"]), (status, code))
                self.assertEqual(body["detail"], {"collection": "Docs", **({"reason": reason} if reason else {})})
                self.assertNotIn("zebra", response.body.decode())
                self.assertNotIn(KEY, response.body.decode())
                self.chat.assert_not_called()           # never falls back to the local model
                if reason is None:
                    self.assertIn("the Anthropic API could not be reached", body["message"])

    def test_every_reason_has_an_answer(self):
        reasons = {*anthropic_client._REASONS.values(), "request_refused", "declined", "incomplete"}
        self.assertEqual(set(query._HOSTED_FAILURES), reasons)

    def test_a_local_failure_still_names_the_local_model(self):
        response = self.ask(chat=AsyncMock(side_effect=httpx.ConnectError("x")))
        self.assertEqual(response.status_code, 503)
        self.assertIn("Ollama", json.loads(response.body)["error"]["message"])


# ── A collection's answer settings (#1106), with each provider ───────────────

class CollectionRulesTests(rules.RouteCase):
    """The same settings give both providers the same prompt; `test_answer_config.py`
    has what that prompt must be."""

    def claude(self, collection="Corpus", response_format="end_user"):
        """The (rewrite, answer) requests Claude gets for one question."""
        rules.Ollama.bodies = []
        with hosted() as calls:
            asyncio.run(self.query(collection, response_format))
        self.assertEqual(rules.Ollama.bodies, [])       # none went to the local model
        self.assertEqual(len(calls.requests), 2)
        return [json.loads(request.content) for request in calls.requests]

    def test_every_setting_reaches_both_providers_alike(self):
        cases = (None, {}, {"temperature": 0}, {"temperature": 0.2}, {"rules": "R1"}, {"scope": "S1"},
                 {"scope": "S1", "out_of_scope_reply": "O1"}, {"no_answer_reply": "N1"},
                 {"handoff_topics": ["T1"], "handoff_reply": "H1"}, rules.FULL)
        for fields in cases:
            if fields is not None:
                self.put("Corpus", **fields)
            # Code uses these; no model gets the source's name (#1107), the minimum score (#1111)
            # or the question gate's settings (#1113).
            texts = [text for name, value in (fields or {}).items()
                     if name not in ("temperature", "reference_source", "min_retrieval_score",
                                     "question_gate", "crisis_reply", "rule_change_reply")
                     for text in (value if isinstance(value, list) else [value])]
            for response_format, base in rules.BASES.items():
                with self.subTest(fields=fields, response_format=response_format):
                    local = self.ask(response_format=response_format)
                    claude = self.claude(response_format=response_format)
                    for ours, theirs in zip(local, claude):
                        system, user = (m["content"] for m in ours["messages"])
                        # The whole request, so no temperature or other option is in it.
                        self.assertEqual(theirs, {"model": "claude-opus-5-5", "max_tokens": 16000, "system": system,
                                                  "messages": [{"role": "user", "content": user}]})
                    self.assertEqual(claude[0]["system"], rag_pipeline.REFORMULATE_SYSTEM)
                    if texts:
                        self.assertTrue(claude[1]["system"].startswith(base + "\n\n"))
                        self.assertTrue(claude[1]["system"].endswith("\n\n" + rag_pipeline.ANSWER_SETTINGS_END))
                        for text in texts:
                            self.assertIn(text, claude[1]["system"])
                        if "reference_source" in fields:
                            self.assertNotIn(fields["reference_source"], json.dumps(claude))
                        if "min_retrieval_score" in fields:
                            self.assertNotIn("min_retrieval_score", json.dumps(claude))
                            self.assertNotIn("minimum", claude[1]["system"].lower())
                    else:
                        self.assertEqual(claude[1]["system"], self.system(base))
                    # The local model still gets the temperature, with the answer only.
                    self.assertNotIn("temperature", local[0]["options"])
                    self.assertEqual(local[1]["options"].get("temperature"), (fields or {}).get("temperature"))

    def test_claude_gets_only_the_named_collections_settings(self):
        self.cols.create("Plain")
        self.put("Corpus", rules="corpus-rule", temperature=0)
        self.put("Other", rules="other-rule")
        names = ("Corpus", "Other", "Plain")

        async def slow(request):
            await asyncio.sleep(0)                      # lets questions asked together interleave
            return reply()(request)

        async def together():
            await asyncio.gather(*(self.query(name) for name in names * 5))
        with hosted(slow) as calls:
            asyncio.run(together())
        bodies = [json.loads(request.content) for request in calls.requests]
        answers = [body for body in bodies if "a passage of " in body["messages"][0]["content"]]
        self.assertEqual((len(bodies), len(answers)), (30, 15))
        answers += [self.claude(name)[1] for name in names]     # and one after the other
        for body in answers:
            name = next(n for n in names if f"a passage of {n}" in body["messages"][0]["content"])
            for owner, text in (("Corpus", "corpus-rule"), ("Other", "other-rule")):
                self.assertEqual(text in body["system"], name == owner, (name, body["system"]))
            if name == "Plain":
                self.assertEqual(body["system"], self.system(rag_pipeline.SYNTHESIS_END_USER_SYSTEM))

    def test_damaged_settings_send_nothing_to_claude(self):
        self.put("Corpus", rules="Be brief.")
        self.path("Corpus").write_text("{")
        with hosted() as calls, self.assertLogs("services.answer_config", "WARNING"):
            self.code(self.question(), 409, "ANSWER_SETTINGS_INVALID")
            self.assertEqual(calls.requests, [])
            self.assertEqual(self.save(rules="repaired").status_code, 201)
            self.assertEqual(self.question().status_code, 200)
            self.assertIn("repaired", json.loads(calls.requests[1].content)["system"])
        self.assertEqual(rules.Ollama.bodies, [])

    def test_a_failed_call_does_not_repeat_the_settings(self):
        self.put("Corpus", rules=rules.MARK)
        refused = reply(400, {"type": "error", "error": {"type": "x", "message": rules.MARK}})

        def handler(request):
            return (refused if rules.MARK in request.content.decode() else reply())(request)
        with hosted(handler) as calls, all_logs() as logs:
            answer = self.question()
        self.assertEqual(len(calls.requests), 2)        # the answer's call carried them, and failed
        self.code(answer, 502, "ANSWER_MODEL_ERROR")
        self.assertNotIn("Zebra", answer.text + logs.getvalue())


# ── Health and model checks ──────────────────────────────────────────────────

class ModelCheckTests(unittest.TestCase):
    MODELS = {"embed_model": "embed:1", "answer_llm_model": "answer:1", "build_llm_model": "build:1"}

    def setUp(self):
        for name, value in self.MODELS.items():
            patcher = patch.object(settings, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def health(self, up=True):
        def tags(request):
            if not up:
                raise httpx.ConnectError("down")
            return httpx.Response(200, json={"models": [{"name": "embed:1"}, {"name": "build:1"}]})
        real = httpx.AsyncClient
        with patch.object(ollama_client.httpx, "AsyncClient",
                          lambda **kw: real(**{**kw, "transport": httpx.MockTransport(tags)})):
            return asyncio.run(ollama_client.check_health())

    def test_required_models(self):
        self.assertEqual(ollama_client.required_models(), ["embed:1", "answer:1", "build:1"])
        with hosted():
            self.assertEqual(ollama_client.required_models(), ["embed:1", "build:1"])
            with patch.object(settings, "build_llm_model", "answer:1"):
                self.assertEqual(ollama_client.required_models(), ["embed:1", "answer:1"])

    def test_health(self):
        entry = {"status": "ok", "latency_ms": None, "model": "claude-opus-5-5", "provider": "anthropic"}
        for up in (True, False):
            with self.subTest(up=up), hosted() as calls:
                found = self.health(up)
                self.assertEqual(found["llm"], entry)
                self.assertFalse(found["same_model"])
                self.assertEqual(found["build_llm"]["status"], "ok" if up else "error")
                self.assertEqual(calls.requests, [])            # never calls Anthropic
        self.assertNotIn("provider", self.health()["llm"])
        self.assertNotEqual(self.health()["llm"]["status"], "ok")   # answer:1 is missing, as today

    def test_the_import_note(self):
        def notes(asked):
            with tempfile.TemporaryDirectory() as folder, \
                    patch.object(importer.model_bundle, "bundled_models", return_value=[]), \
                    patch.object(importer, "_ollama_reports", lambda model: asked.append(model) or model == "embed:1"):
                return importer._ensure_models_external(Path(folder), {})
        asked = []
        self.assertIn("ollama pull answer:1", notes(asked)[-1])
        self.assertEqual(asked, ["embed:1", "answer:1"])
        asked = []
        with hosted():
            self.assertEqual(notes(asked), [
                "model 'embed:1' reported by the external Ollama",
                "the Anthropic API (claude-opus-5-5) answers questions here, so no local answer model was checked"])
        self.assertEqual(asked, ["embed:1"])


# ── The overlay and the files around it ──────────────────────────────────────

class OverlayTests(unittest.TestCase):
    def test_it_changes_only_the_api(self):
        text = (ROOT / "docker-compose.anthropic.yml").read_text()
        body = [line for line in text.splitlines() if line.strip() and not line.lstrip().startswith("#")]
        self.assertEqual(body, [
            "services:", "  api:", "    environment:",
            "      ANSWER_LLM_PROVIDER: anthropic",
            '      ANTHROPIC_MODEL: "${ANTHROPIC_MODEL:-}"',
            "      ANTHROPIC_API_KEY_FILE: /run/secrets/anthropic_api_key",
            '      DAILY_SPEND_CAP_USD: "${DAILY_SPEND_CAP_USD:-0}"',              # #1110
            '      ANTHROPIC_INPUT_USD_PER_MTOK: "${ANTHROPIC_INPUT_USD_PER_MTOK:-0}"',
            '      ANTHROPIC_OUTPUT_USD_PER_MTOK: "${ANTHROPIC_OUTPUT_USD_PER_MTOK:-0}"',
            "    secrets:", "      - anthropic_api_key",
            "secrets:", "  anthropic_api_key:",
            '    file: "${ANTHROPIC_API_KEY_FILE:?set it to the path of the file that holds your Anthropic API key}"'])
        self.assertIn("DATA LEAVES THIS HOST", text)

    def test_the_base_file_says_nothing_about_it(self):
        base = (ROOT / "docker-compose.yml").read_text()
        self.assertNotIn("ANTHROPIC", base)
        self.assertNotIn("ANSWER_LLM_PROVIDER", base)

    def test_the_implementation_copies_match(self):
        # IMPLEMENTATION.md's copies of the hosted-answer files (#1167); api/main.py and
        # api/config.py are checked by test_auth.py.
        document = (ROOT / "IMPLEMENTATION.md").read_text()
        for name in ("api/services/anthropic_client.py", "scripts/verify/anthropic_config.py",
                     "scripts/tests/test_anthropic_answer.py"):
            with self.subTest(name=name):
                header = "### " + name + "\n\n```"
                start = document.index("\n", document.index(header) + len(header)) + 1
                end = document.index("\n```\n", start)
                self.assertEqual(document[start:end], (ROOT / name).read_text().rstrip("\n"))


if __name__ == "__main__":
    unittest.main()
