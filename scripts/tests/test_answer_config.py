"""Per-collection answer settings (#1106): rules, scope, set replies, hand-off
topics and temperature, for the answers of one collection only.

Runs with the API's dependencies, in the built API image with no network
(`07_settings.sh`):

    docker run --rm --network none -v "$PWD:/repo:ro" -w /repo -e RAG_TEST_API_DIR=/repo/api \\
      "$(docker compose images -q api)" python scripts/tests/test_answer_config.py

or on the host with them installed. Every test has its own folders and account
store. Requests go through `main.app` with real sessions, without the lifespan.
Weaviate is the in-memory fake of test_batch_recovery.py, and Ollama an HTTP
client that records each request body. The delete, create, export, import and
re-index code is the real one.
"""
import asyncio
import json
import os
import sys
import tarfile
import tempfile
import unittest
from contextlib import ExitStack, contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

API_DIR = os.environ.get("RAG_TEST_API_DIR") or str(Path(__file__).resolve().parents[2] / "api")
sys.path.insert(0, API_DIR)

from fastapi.testclient import TestClient
from pydantic import ValidationError

import test_batch_recovery as fakes  # the script's own directory
from auth import passwords, store
from config import settings
from main import app
from models.schemas import SaveAnswerConfigBody
from routers import collections as collections_router
from services import answer_config, audit, batch_write, collection_recovery, collection_writes
from services import exporter, importer, metrics, ollama_client, packager, rag_pipeline, reference_source
from services import anonymous_qa, input_filter, retrieval_gate, settings_store, tuning
from services import weaviate_client as wc

ORIGIN = "http://testserver"
MARK = "Zebra-text-that-must-not-leak"
FULL = {
    "rules": "Be brief.\nMention the opening hours.",
    "scope": "Our opening hours and services",
    "out_of_scope_reply": "I can only help with our services.",
    "no_answer_reply": "Please call the front desk.",
    "handoff_topics": ["billing", "complaints"],
    "handoff_reply": "Please write to the office.",
    "temperature": 0.1,
    "reference_source": "notes",
    "min_retrieval_score": 0.5,  # below the test passages' 0.9: the answer call still runs (#1111)
    "question_gate": False,      # off: test_question_gate.py covers it (#1113)
    "crisis_reply": None,
    "rule_change_reply": None,
}
EMPTY = {"rules": None, "scope": None, "out_of_scope_reply": None, "no_answer_reply": None,
         "handoff_topics": [], "handoff_reply": None, "temperature": None, "reference_source": None,
         "min_retrieval_score": None, "question_gate": False, "crisis_reply": None, "rule_change_reply": None}
# The passage tag of every question in these tests (#1111): run_query draws a new one each time.
TAG = "0123456789abcdef"
QUESTION = "When are you open?"
BASES = {"end_user": rag_pipeline.SYNTHESIS_END_USER_SYSTEM,
         "engineer": rag_pipeline.SYNTHESIS_ENGINEER_SYSTEM}


class Ollama:
    """Stands in for httpx.AsyncClient: records each /api/chat body and answers it."""
    bodies = []

    def __init__(self, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def post(self, url, json):
        await asyncio.sleep(0)                 # lets questions asked together interleave
        Ollama.bodies.append(json)
        return SimpleNamespace(raise_for_status=lambda: None,
                               json=lambda: {"message": {"content": "an answer"}})


class AnswerCase(unittest.TestCase):
    """Collections Corpus and Other, each with two chunks and no answer settings."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        for key in ("upload_dir", "sources_dir", "exports_dir", "audit_dir", "auth_dir"):
            folder = self.root / key
            folder.mkdir()
            self.mock(settings, key, str(folder))
        # FULL's reference source (#1107): a save checks it, and QUESTION names no reference in it.
        self.mock(settings, "references_dir", str(self.root / "references"))
        (self.root / "references").mkdir()
        (self.root / "references" / "notes.json").write_text(json.dumps({
            "version": 1, "label": "Notes", "format": "section", "names": {"Notes": []},
            "texts": {"Notes": {"1": "n"}}}))
        self.cols = fakes.Collections()
        for name in ("Corpus", "Other"):
            self.cols.create(name)
            batch_write.insert(self.cols.get(name), fakes.records())
        self.weaviate = SimpleNamespace(collections=self.cols)
        self.mock(wc, "get_client", lambda: self.weaviate)
        self.mock(wc, "_create_collection_sync",
                  lambda name, *args, **kwargs: self.cols.create(name, description=kwargs.get("description")))
        self.mock(wc, "_collection_config_sync", lambda name: {
            "index_type": "hnsw", "distance_metric": "cosine", "embedding_model": settings.embed_model})
        self.mock(wc, "_meta_sync", lambda: {})
        self.mock(wc.ingest_config, "_DIR", None)
        self.mock(wc.retrieval_config, "_DIR", None)
        self.mock(importer, "_log")
        self.mock(importer, "_check_embedding")
        self.mock(importer, "_ensure_models", lambda *args: [])
        for jobs in (importer._jobs, exporter._jobs, tuning._jobs):
            self.stack.enter_context(patch.dict(jobs, {}, clear=True))

        async def hybrid(collection, query, alpha, top_k):
            return [{"content": f"a passage of {collection}", "source_file": "doc.txt", "chunk_index": 0, "score": 0.9}]
        self.mock(wc, "hybrid_query", hybrid)
        Ollama.bodies = []
        self.mock(ollama_client.httpx, "AsyncClient", Ollama)
        self.mock(retrieval_gate, "new_tag", lambda: TAG)

    def mock(self, target, name, *value):
        return self.stack.enter_context(patch.object(target, name, *value))

    def put(self, name, **fields):
        config = answer_config.validate(fields, name)
        answer_config.save(config)
        return config

    def path(self, name):
        return Path(settings.upload_dir) / "answer_configs" / f"{name}.json"

    @contextmanager
    def failed_lookup(self, name):
        """The settings file of `name` can't be looked up, as on a disk or permission error."""
        real = os.lstat

        def lstat(path, *args, **kwargs):
            if os.fspath(path) == str(self.path(name)):
                raise PermissionError(13, "Permission denied", str(path))
            return real(path, *args, **kwargs)
        with patch.object(os, "lstat", lstat):
            yield

    def ask(self, collection="Corpus", response_format="end_user"):
        """The (reformulation, answer) request bodies of one question."""
        Ollama.bodies = []
        asyncio.run(self.query(collection, response_format))
        self.assertEqual(len(Ollama.bodies), 2)
        return Ollama.bodies

    @staticmethod
    def query(collection, response_format="end_user"):
        return rag_pipeline.run_query(QUESTION, collection, "hybrid", 3, 0.5, True, response_format)

    def today(self, system, user):
        """A request body as it was before #1106."""
        return {"model": settings.answer_model,
                "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
                "stream": False, "options": {"num_ctx": settings.ollama_num_ctx},
                "keep_alive": ollama_client.keep_alive()}

    @staticmethod
    def system(base):
        """The answer call's system prompt with no answer settings: the built-in prompt and the passage notice (#1111)."""
        return f"{base}\n\n{retrieval_gate.notice(TAG)}"

    def context(self, collection, response_format):
        where = "(source: doc.txt, chunk 0) " if response_format == "engineer" else ""
        return (f'Context:\n<passage-{TAG} id="1">\n{where}a passage of {collection}\n</passage-{TAG}>'
                f"\n\nQuestion: {QUESTION}")


class StorageTests(AnswerCase):
    def test_a_set_is_read_back_under_both_spellings(self):
        saved = self.put("corpus", **FULL)
        self.assertEqual(saved, {"collection": "Corpus", **FULL})
        for spelling in ("corpus", "Corpus"):
            self.assertEqual(answer_config.load(spelling), saved)
            self.assertEqual(answer_config.resolve(spelling), (saved, False))
        self.assertEqual([p.name for p in self.path("Corpus").parent.iterdir()], ["Corpus.json"])

    def test_a_save_is_published_atomically(self):
        before = self.put("Corpus", rules="first")
        with patch.object(settings_store.os, "replace", side_effect=OSError("disk full")), \
                self.assertRaises(OSError):
            self.put("Corpus", rules="second")
        self.assertEqual(answer_config.load("Corpus"), before)

    def test_interrupted_saves_are_removed_and_saved_sets_kept(self):
        self.put("Corpus", rules="kept")
        leftover = self.path("Corpus").parent / ".Corpus.json.k1x9_q2z.tmp"
        leftover.write_text('{"ru')
        answer_config.remove_interrupted_saves()
        self.assertFalse(leftover.exists())
        self.assertEqual(answer_config.load("Corpus")["rules"], "kept")

    def test_reading_and_deleting_nothing_create_nothing(self):
        self.assertIsNone(answer_config.load("Corpus"))
        self.assertEqual(answer_config.resolve("corpus"), ({"collection": "Corpus", **EMPTY}, True))
        self.assertFalse(answer_config.exists("Corpus"))
        answer_config.delete("Corpus")
        answer_config.remove_interrupted_saves()
        self.ask()
        self.assertFalse(self.path("Corpus").parent.exists())

    def test_a_failed_lookup_is_never_nothing_saved(self):
        saved, told = self.put("Corpus", rules=MARK), []
        for function in (answer_config.load, answer_config.resolve, answer_config.exists, answer_config.delete):
            with self.subTest(function=function.__name__), self.failed_lookup("Corpus"), \
                    self.assertLogs("services.answer_config", "WARNING") as logs, \
                    self.assertRaises(answer_config.InvalidAnswerSettings) as error:
                function("corpus")
            told.append((error, logs))
        for error, logs in told:
            self.assertEqual(error.exception.collection, "Corpus")
            for text in (str(error.exception), "".join(logs.output)):
                self.assertIn("PermissionError", text)
                self.assertNotIn("Zebra", text)
                self.assertNotIn(str(self.root), text)
        self.assertEqual(answer_config.load("Corpus"), saved)

    def test_a_name_too_long_for_a_file_has_nothing_saved(self):
        # 251 characters and ".json" pass the 255 a file name may have, so nothing
        # can be saved for it, and its questions must still be answered.
        name = "L" * 251
        self.put("Other", rules="other")
        self.assertIsNone(answer_config.load(name))
        self.assertFalse(answer_config.exists(name))
        answer_config.delete(name)


class ValidationTests(unittest.TestCase):
    def save(self, **fields):
        return SaveAnswerConfigBody(collection="Corpus", **fields).model_dump()

    def refused(self, **fields):
        with self.assertRaises(ValidationError, msg=repr(fields)[:80]) as error:
            self.save(**fields)
        return str(error.exception)

    def test_every_limit_at_and_past_its_edge(self):
        needs = {"out_of_scope_reply": {"scope": "s"}, "handoff_reply": {"handoff_topics": ["t"]}}
        for field, limit in (("rules", 2000), ("scope", 500), ("out_of_scope_reply", 500),
                             ("no_answer_reply", 500), ("handoff_reply", 500)):
            with self.subTest(field=field):
                extra = needs.get(field, {})
                self.assertEqual(self.save(**{field: "x" * limit, **extra})[field], "x" * limit)
                self.refused(**{field: "x" * (limit + 1), **extra})
                # Trimmed before the length is checked.
                self.assertEqual(self.save(**{field: " " + "x" * limit + "\r\n", **extra})[field], "x" * limit)
        self.assertEqual(len(self.save(handoff_topics=["t" * 100] * 10, handoff_reply="r")["handoff_topics"]), 10)
        self.refused(handoff_topics=["t"] * 11, handoff_reply="r")
        self.refused(handoff_topics=["t" * 101], handoff_reply="r")

    def test_temperature(self):
        for value in (0, 0.0, 0.1, 0.2, None):
            self.assertEqual(self.save(temperature=value)["temperature"], value)
        for value in (-0.01, 0.21, 1, True, False, float("nan"), float("inf")):
            self.refused(temperature=value)

    def test_text_is_cleaned(self):
        self.assertEqual(self.save(rules="  a\r\nb\rc\td \n")["rules"], "a\nb\nc\td")
        for blank in ("", "  \n", None):
            self.assertIsNone(self.save(rules=blank)["rules"])
        self.assertEqual(self.save(handoff_topics=[" billing "], handoff_reply="r")["handoff_topics"], ["billing"])

    def test_unsendable_text_is_refused_without_repeating_it(self):
        for bad in ("\x00", "\x1b", "\x7f", "\x85", "\ud800"):
            for fields in ({"rules": MARK + bad}, {"scope": MARK + bad},
                           {"handoff_topics": [MARK + bad], "handoff_reply": "r"}):
                self.assertNotIn("Zebra", self.refused(**fields))
        for topic in ("", "  ", "a\nb", "a\tb", 3):
            self.refused(handoff_topics=[topic], handoff_reply="r")
        self.refused(rules=3)

    def test_a_combination_that_would_do_nothing_is_refused(self):
        for fields in ({"out_of_scope_reply": MARK}, {"handoff_topics": [MARK]}, {"handoff_reply": MARK},
                       {"out_of_scope_reply": MARK, "scope": " "}, {"handoff_reply": MARK, "handoff_topics": []}):
            self.assertNotIn("Zebra", self.refused(**fields))


class PromptTests(AnswerCase):
    def test_without_settings_every_request_is_as_before(self):
        for saved in (None, {}):                       # no file, and a set with everything off
            if saved is not None:
                self.put("Corpus", **saved)
            for response_format, base in BASES.items():
                with self.subTest(saved=saved, response_format=response_format):
                    reformulate, answer = self.ask(response_format=response_format)
                    self.assertEqual(reformulate, self.today(rag_pipeline.REFORMULATE_SYSTEM,
                                                             f"Original question: {QUESTION}"))
                    self.assertEqual(answer, self.today(self.system(base), self.context("Corpus", response_format)))

    def test_a_temperature_alone_changes_only_the_answer_calls_options(self):
        for temperature in (0, 0.2):
            self.put("Corpus", temperature=temperature)
            for response_format, base in BASES.items():
                with self.subTest(temperature=temperature, response_format=response_format):
                    reformulate, answer = self.ask(response_format=response_format)
                    self.assertNotIn("temperature", reformulate["options"])
                    expected = self.today(self.system(base), self.context("Corpus", response_format))
                    expected["options"]["temperature"] = temperature
                    self.assertEqual(answer, expected)

    def test_every_text_setting_follows_the_built_in_prompt_in_order(self):
        self.put("Corpus", **FULL)
        for response_format, base in BASES.items():
            reformulate, answer = self.ask(response_format=response_format)
            self.assertEqual(reformulate["messages"][0]["content"], rag_pipeline.REFORMULATE_SYSTEM)
            system, user = (m["content"] for m in answer["messages"])
            self.assertTrue(system.startswith(self.system(base) + "\n\n"))
            self.assertTrue(system.endswith("\n\n" + rag_pipeline.ANSWER_SETTINGS_END))
            places = [system.index(text) for text in (
                "- billing\n- complaints", FULL["handoff_reply"], FULL["scope"], FULL["out_of_scope_reply"],
                FULL["no_answer_reply"], FULL["rules"])]
            self.assertEqual(places, sorted(places))
            self.assertEqual(user, self.context("Corpus", response_format))

    def test_each_text_setting_works_alone(self):
        for fields in ({"rules": "R1"}, {"scope": "S1"}, {"no_answer_reply": "N1"},
                       {"handoff_topics": ["T1"], "handoff_reply": "H1"}):
            with self.subTest(fields=fields):
                self.put("Corpus", **fields)
                system = self.ask()[1]["messages"][0]["content"]
                for text in ("R1", "S1", "N1", "- T1", "H1"):
                    self.assertEqual(text in system, text.lstrip("- ") in str(fields), (text, system))
                self.assertNotIn("None", system)
                self.assertNotIn("temperature", Ollama.bodies[1]["options"])
        self.put("Corpus", scope="S1")
        self.assertIn("Say that the question is outside what you can answer.",
                      self.ask()[1]["messages"][0]["content"])

    def test_the_engineer_prompt_asks_for_no_confidence_label(self):
        # #1132: the model made the label up from nothing but the prompt.
        for fields in ({}, FULL):
            with self.subTest(fields=fields):
                self.put("Corpus", **fields)
                system = self.ask(response_format="engineer")[1]["messages"][0]["content"]
                self.assertNotIn("confidence", system.lower())
                self.assertNotIn("high/medium/low", system)
                self.assertTrue(system.startswith(
                    "You are a precise technical assistant. Answer the user's question using only the provided "
                    "context. Include relevant technical details. If the context is insufficient, state this "
                    "explicitly."), system)

    def test_the_query_span_is_still_run_querys(self):
        # _answer_system sits beside run_query: the trace must stay on the query.
        self.assertTrue(hasattr(rag_pipeline.run_query, "__wrapped__"))
        self.assertFalse(hasattr(rag_pipeline._answer_system, "__wrapped__"))


class IsolationTests(AnswerCase):
    def setUp(self):
        super().setUp()
        self.cols.create("Plain")
        self.put("Corpus", rules="corpus-rule", temperature=0)
        self.put("Other", rules="other-rule", temperature=0.2)

    def check(self, body):
        system, user = (m["content"] for m in body["messages"])
        own = {"Corpus": ("corpus-rule", 0), "Other": ("other-rule", 0.2), "Plain": (None, None)}
        rule, temperature = own[user.split("a passage of ", 1)[1].split("\n", 1)[0]]
        for text in ("corpus-rule", "other-rule"):
            self.assertEqual(text in system, text == rule, system)
        self.assertEqual(body["options"].get("temperature"), temperature)
        if rule is None:
            self.assertEqual(system, self.system(BASES["end_user"]))

    def test_one_after_the_other(self):
        for name in ("Corpus", "Other", "Plain", "Other", "Corpus", "Plain"):
            self.check(self.ask(name)[1])

    def test_at_the_same_time(self):
        async def together():
            await asyncio.gather(*(self.query(name) for name in ("Corpus", "Other", "Plain") * 5))
        asyncio.run(together())
        answers = [b for b in Ollama.bodies if "a passage of " in b["messages"][1]["content"]]
        self.assertEqual(len(answers), 15)
        for body in answers:
            self.check(body)

    def test_a_file_under_the_wrong_name_is_never_used(self):
        self.path("Plain").write_bytes(self.path("Corpus").read_bytes())
        with self.assertRaisesRegex(answer_config.InvalidAnswerSettings, "belongs to another collection"):
            answer_config.load("Plain")
        Ollama.bodies = []
        with self.assertRaises(answer_config.InvalidAnswerSettings):
            asyncio.run(self.query("Plain"))
        self.assertEqual(Ollama.bodies, [])


class RouteCase(AnswerCase):
    def setUp(self):
        super().setUp()
        for username, role in (("eng", "engineer"), ("dev", "developer"), ("dev2", "developer"), ("user", "end_user")):
            store.create_user(username, role, passwords.generate_password(), bootstrap=not store.is_set_up(),
                              must_change_password=False)
        self.mock(metrics, "record", AsyncMock())
        # A fresh /query limiter (#1110): a module's questions would pass 30 a minute.
        self.mock(input_filter, "limiter", input_filter.QueryLimiter())
        self.client = TestClient(app, raise_server_exceptions=False)
        self.addCleanup(self.client.close)

    def call(self, method, path, who="dev", **kwargs):
        token = store.create_session(store.get_user(who).id)
        return self.client.request(method, path, headers={"Cookie": f"{store.COOKIE}={token}", "Origin": ORIGIN},
                                   **kwargs)

    def save(self, who="dev", collection="Corpus", **fields):
        return self.call("POST", "/answer/config", who, json={"collection": collection, **fields})

    def code(self, answer, status, code):
        self.assertEqual((answer.status_code, answer.json()["error"]["code"]), (status, code), answer.text)

    def question(self, who="user", collection="Corpus"):
        return self.call("POST", "/query", who, json={"question": QUESTION, "collection": collection,
                                                      "retrieval_mode": "hybrid"})


class RouteTests(RouteCase):
    def test_get_and_post(self):
        answer = self.call("GET", "/answer/config/corpus")
        self.assertEqual((answer.status_code, answer.json()),
                         (200, {"collection": "Corpus", **EMPTY, "is_default": True}))
        answer = self.save(collection="corpus", **FULL)
        expected = {"collection": "Corpus", **FULL, "is_default": False}
        self.assertEqual((answer.status_code, answer.json()), (201, expected))
        self.assertEqual(self.call("GET", "/answer/config/Corpus").json(), expected)
        # A POST replaces the whole set: what it leaves out is off.
        self.assertEqual(self.save(rules="Only this.").json(),
                         {"collection": "Corpus", **EMPTY, "rules": "Only this.", "is_default": False})
        self.assertEqual(self.save().json(), {"collection": "Corpus", **EMPTY, "is_default": False})

    def test_invalid_input_saves_nothing_and_is_not_repeated(self):
        for fields in ({"rules": MARK * 200}, {"handoff_topics": [MARK]}, {"rules": MARK + "\x00"},
                       {"temperature": 0.3, "rules": MARK}):
            answer = self.save(**fields)
            self.assertEqual(answer.status_code, 422, answer.text)
            self.assertNotIn("Zebra", answer.text)
        self.assertFalse(self.path("Corpus").exists())
        surrogate = '{"collection": "Corpus", "rules": "' + MARK + '\\ud800"}'
        answer = self.call("POST", "/answer/config", content=surrogate)
        self.assertEqual(answer.status_code, 422, answer.text)
        self.assertFalse(self.path("Corpus").exists())

    def test_only_a_developer_with_access_reads_or_writes_them(self):
        self.save(rules="kept")
        before = self.path("Corpus").read_bytes()
        self.code(self.call("GET", "/answer/config/Corpus", "user"), 403, "FORBIDDEN")
        self.code(self.save("user", rules="changed"), 403, "FORBIDDEN")
        self.assertEqual(self.call("PUT", "/collections/Corpus/access", "eng",
                                   json={"restricted": True, "users": ["dev"]}).status_code, 200)
        missing = self.call("GET", "/answer/config/Nowhere", "dev2")
        hidden = self.call("GET", "/answer/config/Corpus", "dev2")
        self.code(hidden, 404, "COLLECTION_NOT_FOUND")
        self.assertEqual(hidden.text, missing.text.replace("Nowhere", "Corpus"))
        self.code(self.save("dev2", rules="changed"), 404, "COLLECTION_NOT_FOUND")
        self.assertEqual(self.path("Corpus").read_bytes(), before)
        self.assertEqual(self.call("GET", "/answer/config/Corpus", "dev").status_code, 200)

    def test_query_only_mode_refuses_a_save_and_still_reads(self):
        with patch.object(settings, "rag_query_only", True):
            self.code(self.save("eng", rules="changed"), 403, "QUERY_ONLY")
            self.assertEqual(self.call("GET", "/answer/config/Corpus", "eng").status_code, 200)
        self.assertFalse(self.path("Corpus").exists())

    def test_a_save_is_audited_by_name_without_its_text(self):
        self.assertEqual(self.save(rules=MARK).status_code, 201)
        records = [r for r in audit.newest_first() if r["action"] == "answer.config"]
        self.assertEqual([r["collection"] for r in records], ["Corpus"])
        self.assertNotIn("Zebra", json.dumps(records))

    def test_a_query_cant_choose_the_settings(self):
        self.save(rules="own-rule")
        answer = self.call("POST", "/query", "user", json={
            "question": QUESTION, "collection": "Corpus", "retrieval_mode": "hybrid", "rules": "injected",
            "temperature": 0.2})
        self.assertIn(answer.status_code, (200, 422), answer.text)
        self.assertNotIn("injected", json.dumps(Ollama.bodies))
        answer = self.question()
        self.assertEqual(answer.status_code, 200, answer.text)
        self.assertIn("own-rule", Ollama.bodies[-1]["messages"][0]["content"])
        self.assertNotIn("temperature", Ollama.bodies[-1]["options"])


class DamagedFileTests(RouteCase):
    def damaged(self):
        good = {"collection": "Corpus", "rules": MARK}
        yield "not JSON", b'{"rules": "' + MARK.encode()
        yield "not UTF-8", b"\xff\xfe"
        yield "not an object", json.dumps([MARK]).encode()
        yield "another collection", json.dumps({**good, "collection": "Other"}).encode()
        yield "no collection", json.dumps({"rules": MARK}).encode()
        yield "a broken limit", json.dumps({**good, "temperature": 0.9}).encode()
        yield "a broken pair", json.dumps({**good, "handoff_reply": MARK}).encode()

    def test_nothing_is_answered_until_it_is_saved_again(self):
        self.path("Corpus").parent.mkdir()
        for what, data in self.damaged():
            with self.subTest(what=what):
                self.path("Corpus").write_bytes(data)
                Ollama.bodies = []
                with self.assertLogs("services.answer_config", "WARNING") as logs:
                    asked, read = self.question(), self.call("GET", "/answer/config/Corpus")
                for answer in (asked, read):
                    self.code(answer, 409, "ANSWER_SETTINGS_INVALID")
                    self.assertEqual(answer.json()["error"]["detail"], {"collection": "Corpus"})
                    self.assertNotIn("Zebra", answer.text)
                self.assertIn("not answered", asked.json()["error"]["message"])
                self.assertEqual(Ollama.bodies, [])
                self.assertNotIn("Zebra", "".join(logs.output))
                self.assertIn("Corpus", "".join(logs.output))
                self.assertEqual(self.question(collection="Other").status_code, 200)
                self.assertEqual(self.save(rules="repaired").status_code, 201)
                self.assertEqual(self.question().status_code, 200)

    def test_a_file_that_cant_be_read_is_not_nothing_saved(self):
        self.put("Corpus", rules=MARK)
        real = Path.read_text

        def read_text(path, *args, **kwargs):
            if path == self.path("Corpus"):
                raise PermissionError(13, "Permission denied")
            return real(path, *args, **kwargs)

        Ollama.bodies = []
        with patch.object(Path, "read_text", read_text), self.assertLogs("services.answer_config", "WARNING") as logs:
            self.code(self.question(), 409, "ANSWER_SETTINGS_INVALID")
            self.code(self.call("GET", "/answer/config/Corpus"), 409, "ANSWER_SETTINGS_INVALID")
        self.assertEqual(Ollama.bodies, [])
        self.assertIn("PermissionError", "".join(logs.output))
        self.assertEqual(self.question().status_code, 200)

    def test_a_file_that_cant_be_looked_up_is_not_nothing_saved(self):
        self.put("Corpus", rules=MARK)
        Ollama.bodies = []
        with self.failed_lookup("Corpus"):
            with self.assertLogs("services.answer_config", "WARNING") as logs:
                asked, read = self.question(), self.call("GET", "/answer/config/Corpus")
            for answer in (asked, read):
                self.code(answer, 409, "ANSWER_SETTINGS_INVALID")
                self.assertNotIn("Zebra", answer.text)
            self.assertEqual(Ollama.bodies, [])
            self.assertEqual(self.question(collection="Other").status_code, 200)
        self.assertIn("PermissionError", "".join(logs.output))
        self.assertNotIn("Zebra", "".join(logs.output))
        self.assertEqual(self.question().status_code, 200)
        self.assertIn(MARK, Ollama.bodies[-1]["messages"][0]["content"])

    def test_a_link_or_folder_is_refused_not_followed(self):
        self.path("Corpus").parent.mkdir()
        outside = self.root / "outside.json"
        outside.write_text(json.dumps({"collection": "Corpus", "rules": "outside"}))
        self.path("Corpus").symlink_to(outside)
        self.code(self.question(), 409, "ANSWER_SETTINGS_INVALID")
        self.path("Corpus").unlink()
        self.path("Corpus").mkdir()
        self.code(self.question(), 409, "ANSWER_SETTINGS_INVALID")


class DeleteAndCreateTests(RouteCase):
    def test_a_delete_removes_the_set_and_only_that_one(self):
        self.put("Corpus", rules="old")
        other = self.put("Other", rules="other")
        self.assertEqual(self.call("DELETE", "/collections/corpus?confirm=true", "eng").status_code, 200)
        self.assertFalse(answer_config.exists("Corpus"))
        self.assertEqual(answer_config.load("Other"), other)

    def test_a_delete_that_fails_keeps_the_set(self):
        saved = self.put("Corpus", rules="old")
        with patch.object(self.cols, "delete", side_effect=OSError("weaviate is gone")):
            self.assertNotEqual(self.call("DELETE", "/collections/Corpus?confirm=true", "eng").status_code, 200)
        self.assertEqual(answer_config.load("Corpus"), saved)

    def test_a_set_the_delete_couldnt_remove_never_reaches_the_next_collection(self):
        self.put("Corpus", rules="old")
        with patch.object(answer_config, "delete", side_effect=OSError("read-only")), patch.object(wc, "log"):
            self.assertEqual(self.call("DELETE", "/collections/Corpus?confirm=true", "eng").status_code, 200)
        self.assertFalse(self.cols.exists("Corpus"))
        self.assertTrue(answer_config.exists("Corpus"))
        self.assertEqual(self.call("POST", "/collections", json={"name": "corpus"}).status_code, 201)
        self.assertFalse(answer_config.exists("Corpus"))

    def test_a_leftover_that_cant_be_removed_stops_the_create(self):
        self.put("Fresh", rules="old")
        with patch.object(answer_config, "delete", side_effect=OSError("read-only")), \
                patch.object(collections_router, "_log"):
            self.code(self.call("POST", "/collections", json={"name": "Fresh"}), 500, "CREATE_FAILED")
        self.assertFalse(self.cols.exists("Fresh"))
        self.assertFalse(store.collection_access("Fresh").restricted)

    def test_a_failed_lookup_doesnt_stop_a_delete_half_way(self):
        self.put("Corpus", rules="old")
        source = Path(settings.sources_dir) / "Corpus" / "doc.txt"
        source.parent.mkdir()
        source.write_text("kept original")
        retrieval = Path(settings.upload_dir) / "retrieval_configs" / "Corpus.json"
        retrieval.parent.mkdir(exist_ok=True)
        retrieval.write_text("{}")
        with self.failed_lookup("Corpus"), patch.object(wc, "log") as log:
            self.assertEqual(self.call("DELETE", "/collections/Corpus?confirm=true", "eng").status_code, 200)
        log.exception.assert_called_once()
        self.assertFalse(self.cols.exists("Corpus"))
        self.assertFalse(source.exists())
        self.assertFalse(retrieval.exists())

    def test_a_leftover_that_cant_be_looked_up_stops_the_create(self):
        self.put("Fresh", rules="old")
        with self.failed_lookup("Fresh"), patch.object(collections_router, "_log"):
            self.code(self.call("POST", "/collections", json={"name": "Fresh"}), 500, "CREATE_FAILED")
        self.assertFalse(self.cols.exists("Fresh"))
        self.assertFalse(store.collection_access("Fresh").restricted)

    def test_a_create_of_an_existing_collection_leaves_its_set(self):
        saved = self.put("Corpus", rules="own")
        self.code(self.call("POST", "/collections", json={"name": "Corpus"}), 409, "COLLECTION_EXISTS")
        # One that appeared between the two checks is kept as well.
        self.assertFalse(collections_router._clear_leftover_answers("Corpus"))
        self.assertEqual(answer_config.load("Corpus"), saved)


class ExportTests(AnswerCase):
    def export(self):
        job = exporter._jobs["job"] = {"job_id": "job", "status": "queued", "collection": "Corpus",
                                       "chunks_written": 0, "warnings": [], "error": None}
        with patch.object(exporter, "_log"):
            exporter._run("job", "Corpus", False)
        return job

    def files(self, job):
        self.assertEqual(job["status"], "completed", job.get("error"))
        with tarfile.open(Path(settings.exports_dir) / job["filename"]) as tar:
            return {m.name.split("/", 1)[1]: tar.extractfile(m).read() for m in tar if m.isfile()}

    def test_the_set_is_in_the_package_only_when_saved(self):
        files = self.files(self.export())
        self.assertNotIn("answer_config.json", files)
        self.assertNotIn("answer_config.json", json.loads(files["manifest.json"])["files"])
        saved = self.put("Corpus", **FULL)
        self.put("Other", rules=MARK)
        files = self.files(self.export())
        self.assertEqual(json.loads(files["answer_config.json"]), saved)
        manifest = json.loads(files["manifest.json"])
        self.assertIn("answer_config.json", manifest["files"])
        self.assertEqual(manifest["package_format"], 1)
        self.assertFalse([name for name, data in files.items() if MARK.encode() in data])

    def test_a_set_that_cant_be_used_fails_the_export(self):
        self.put("Other", rules=MARK)
        self.path("Corpus").write_bytes(self.path("Other").read_bytes())
        job = self.export()
        self.assertEqual(job["status"], "failed")
        self.assertIn("Save this collection's answer settings again", job["error"])
        self.assertNotIn("Zebra", job["error"])
        self.assertEqual([p.name for p in Path(settings.exports_dir).glob("*.tar.gz")], [])


class ImportTests(AnswerCase):
    def package(self, answers=None, name="Corpus"):
        """A package folder; `answers` is the text of its answer_config.json."""
        pkg = Path(tempfile.mkdtemp(dir=self.root))
        rows = fakes.records()
        (pkg / "chunks.jsonl").write_text("".join(json.dumps(row) + "\n" for row in rows))
        (pkg / "collection.json").write_text("{}")
        if answers is not None:
            (pkg / "answer_config.json").write_text(answers if isinstance(answers, str) else json.dumps(answers))
        manifest = {"package_format": 1, "collection": {"name": name, "chunk_count": len(rows)},
                    "embedding": {"dimensions": 2, "model": settings.embed_model}}
        (pkg / "manifest.json").write_text(json.dumps(manifest))
        return pkg, manifest

    def run_import(self, package, on_conflict="abort"):
        job = importer._jobs["job"] = {"job_id": "job", "status": "queued", "chunks_written": 0}
        with patch.object(packager, "open_package", return_value=package), \
                patch.object(packager, "verify_digests"):
            importer._run("job", "fixture.tar.gz", on_conflict)
        return job

    def at_first_chunk(self):
        """Records each target's rules at the moment its first chunk goes in."""
        seen = {}
        real = importer._insert_chunks

        def insert(name, *args):
            seen[name] = (answer_config.load(name) or {}).get("rules")
            return real(name, *args)
        self.mock(importer, "_insert_chunks", insert)
        return seen

    def test_a_new_collection_has_the_packages_set_before_its_first_chunk(self):
        seen = self.at_first_chunk()
        # The package's file names the collection it came from.
        job = self.run_import(self.package({"collection": "Source", **FULL}, "Fresh"))
        self.assertEqual(job["status"], "completed", job.get("error"))
        self.assertEqual(seen, {"Fresh": FULL["rules"]})
        self.assertEqual(answer_config.load("Fresh"), {"collection": "Fresh", **FULL})

    def test_a_reference_source_is_taken_over_without_a_check(self):
        # Its file is the other host's. Until it is here too, a question is refused (#1107).
        self.assertEqual(self.run_import(self.package({"reference_source": "elsewhere"}, "Fresh"))["status"],
                         "completed")
        self.assertEqual(answer_config.load("Fresh")["reference_source"], "elsewhere")
        Ollama.bodies = []
        with self.assertRaisesRegex(reference_source.InvalidReferenceSource, "there is no elsewhere.json"):
            asyncio.run(self.query("Fresh"))
        self.assertEqual(Ollama.bodies, [])

    def test_a_leftover_set_is_gone_before_the_first_chunk(self):
        self.put("Fresh", rules="old")
        seen = self.at_first_chunk()
        self.assertEqual(self.run_import(self.package(name="Fresh"))["status"], "completed")
        self.assertEqual(seen, {"Fresh": None})
        self.assertFalse(answer_config.exists("Fresh"))

    def test_abort_leaves_the_existing_collections_set(self):
        saved = self.put("Corpus", rules="own")
        job = self.run_import(self.package({"rules": "package"}))
        self.assertEqual(job["error_code"], "COLLECTION_EXISTS")
        self.assertEqual(answer_config.load("Corpus"), saved)

    def test_rename_binds_the_set_to_the_new_name(self):
        saved = self.put("Corpus", rules="own")
        seen = self.at_first_chunk()
        job = self.run_import(self.package({"collection": "Corpus", "rules": "package"}), "rename")
        self.assertEqual(job["status"], "completed", job.get("error"))
        self.assertNotEqual(job["collection"], "Corpus")
        self.assertEqual(seen, {job["collection"]: "package"})
        self.assertEqual(answer_config.load(job["collection"])["collection"], job["collection"])
        self.assertEqual(answer_config.load("Corpus"), saved)

    def test_replace_takes_the_packages_set_or_none(self):
        seen = self.at_first_chunk()
        for answers, rules in (({"rules": "package"}, "package"), (None, None)):
            with self.subTest(answers=answers):
                self.put("Corpus", rules="own")
                seen.clear()
                job = self.run_import(self.package(answers), "replace")
                self.assertEqual(job["status"], "completed", job.get("error"))
                # The staging copy, which can be queried by name, then the target.
                self.assertEqual(len(seen), 2)
                self.assertEqual(set(seen.values()), {rules})
                self.assertEqual((answer_config.load("Corpus") or {}).get("rules"), rules)
                left = [p.name for p in self.path("Corpus").parent.iterdir()]
                self.assertEqual(left, ["Corpus.json"] if rules else [])

    def test_replace_closes_anonymous_questions_to_the_target(self):
        anonymous_qa.save_settings("Corpus", False)
        job = self.run_import(self.package(), "replace")
        self.assertEqual(job["status"], "completed", job.get("error"))
        self.assertFalse(anonymous_qa.settings_path().exists())

    def test_a_failed_replace_keeps_the_packages_set_on_the_recovery_copy(self):
        self.put("Corpus", rules="own")
        self.cols.create_failure = True
        job = self.run_import(self.package({"rules": "package"}), "replace")
        self.assertEqual(job["status"], "failed")
        copy = job["error_detail"]["recovered_as"]
        self.assertEqual(answer_config.load(copy), {"collection": copy, **EMPTY, "rules": "package"})
        self.assertFalse(answer_config.exists("Corpus"))
        snapshots = list(collection_recovery._root().glob("*/answer_config.json"))
        self.assertEqual(len(snapshots), 1)
        self.assertEqual(json.loads(snapshots[0].read_text())["rules"], "package")

    def test_a_target_that_cant_be_created_has_nothing_saved_or_removed(self):
        # As when something else made that name first: its set isn't this import's.
        for answers in ({"rules": "package"}, None):
            saved = self.put("Fresh", rules="someone else's")
            with patch.object(importer, "_create_from_package", side_effect=RuntimeError("already exists")):
                self.assertEqual(self.run_import(self.package(answers, "Fresh"))["status"], "failed")
            self.assertEqual(answer_config.load("Fresh"), saved)

    def test_a_failed_build_leaves_no_set(self):
        with patch.object(importer, "_insert_chunks", side_effect=RuntimeError("weaviate is gone")):
            self.assertEqual(self.run_import(self.package({"rules": "package"}, "Fresh"))["status"], "failed")
        self.assertFalse(self.cols.exists("Fresh"))
        self.assertFalse(answer_config.exists("Fresh"))

    def test_a_failed_cleanup_lookup_keeps_the_builds_own_error(self):
        with patch.object(importer, "_insert_chunks", side_effect=RuntimeError("weaviate is gone")), \
                self.failed_lookup("Fresh"):
            job = self.run_import(self.package({"rules": "package"}, "Fresh"))
        self.assertEqual((job["status"], job["error"]), ("failed", "RuntimeError: weaviate is gone"))
        self.assertFalse(self.cols.exists("Fresh"))

    def test_the_job_says_that_the_package_brought_settings_without_their_text(self):
        marked = {"rules": MARK, "scope": MARK, "no_answer_reply": MARK}
        for name, conflict in (("Fresh", "abort"), ("Corpus", "rename"), ("Corpus", "replace")):
            with self.subTest(conflict=conflict):
                job = self.run_import(self.package(marked, name), conflict)
                self.assertEqual(job["status"], "completed", job.get("error"))
                told = [note for note in job["notes"] if "answer settings" in note]
                self.assertEqual(len(told), 1, job["notes"])
                self.assertIn(f"'{job['collection']}'", told[0])
                self.assertIn(f"/api/answer/config/{job['collection']}", told[0])
                self.assertNotIn("Zebra", json.dumps(job))
        job = self.run_import(self.package(), "replace")
        self.assertEqual(job["status"], "completed", job.get("error"))
        self.assertFalse([note for note in job["notes"] if "answer settings" in note])

    def test_a_set_that_cant_be_saved_fails_the_build_before_any_chunk(self):
        seen = self.at_first_chunk()
        with patch.object(answer_config, "save", side_effect=OSError("disk full")):
            self.assertEqual(self.run_import(self.package({"rules": "package"}, "Fresh"))["status"], "failed")
        self.assertEqual(seen, {})
        self.assertFalse(self.cols.exists("Fresh"))

    def test_a_bad_file_is_refused_before_any_change(self):
        saved = self.put("Corpus", rules="own")
        rows = dict(self.cols.get("Corpus").rows)
        bad = ["{", "[]", "null", {"rules": MARK, "temperature": 2}, {"handoff_reply": MARK}, {"rules": MARK * 200}]
        for answers in bad:
            for conflict in ("abort", "rename", "replace"):
                with self.subTest(answers=str(answers)[:40], conflict=conflict):
                    job = self.run_import(self.package(answers), conflict)
                    self.assertEqual((job["status"], job["error_code"]), ("failed", "PACKAGE_CORRUPT"))
                    self.assertEqual(job["error_detail"], {"file": "answer_config.json"})
                    self.assertNotIn("Zebra", json.dumps(job))
        pkg, manifest = self.package()
        (pkg / "answer_config.json").symlink_to(self.path("Corpus"))
        self.assertEqual(self.run_import((pkg, manifest), "replace")["error_code"], "PACKAGE_CORRUPT")
        self.assertEqual(sorted(self.cols.items), ["Corpus", "Other"])
        self.assertEqual(self.cols.get("Corpus").rows, rows)
        self.assertEqual(answer_config.load("Corpus"), saved)


class RebuildTests(AnswerCase):
    def rebuild(self):
        rows = [row["properties"] for row in self.cols.get("Corpus").rows.values()]
        return tuning._rebuild("Corpus", rows, None, None, None)

    def test_a_rebuild_keeps_the_set_and_its_copy_has_it_from_the_start(self):
        for rules in ("own", None):
            with self.subTest(rules=rules):
                if rules:
                    self.put("Corpus", rules=rules)
                else:
                    answer_config.delete("Corpus")
                created = {}
                real = self.cols.create

                def create(name, *args, **kwargs):
                    created[name] = (answer_config.load(name) or {}).get("rules")
                    return real(name, *args, **kwargs)
                with patch.object(self.cols, "create", create):
                    self.assertEqual(self.rebuild(), 2)
                self.assertEqual(len(created), 2)                # the copy, then the collection
                self.assertEqual(set(created.values()), {rules})
                self.assertEqual((answer_config.load("Corpus") or {}).get("rules"), rules)
                self.assertFalse([p.name for p in self.path("Corpus").parent.iterdir() if "__tuning_" in p.name])

    def test_a_save_made_while_the_copy_is_built_isnt_lost(self):
        self.put("Corpus", rules="first")
        record = collection_recovery.begin("Corpus", "tune", self.weaviate)
        copy = record["staging"]
        self.assertEqual(answer_config.load(copy)["rules"], "first")
        self.put("Corpus", rules="second")
        self.cols.create(copy)
        collection_recovery.retain(record, source_collection="Corpus")
        self.assertEqual(answer_config.load(copy), {"collection": copy, **EMPTY, "rules": "second"})
        snapshot = collection_recovery._root() / record["operation_id"] / "answer_config.json"
        self.assertEqual(json.loads(snapshot.read_text())["rules"], "second")
        collection_recovery.discard(record, self.weaviate)
        self.assertFalse(answer_config.exists(copy))
        self.assertEqual(answer_config.load("Corpus")["rules"], "second")

    def test_a_copy_whose_settings_cant_be_looked_up_is_kept_for_the_next_sweep(self):
        # #1158: delete() raises on a failed lookup, so a cleanup stops before its
        # ownership record goes, and a later sweep finishes it.
        self.put("Corpus", rules="own")
        record = collection_recovery.begin("Corpus", "tune", self.weaviate)
        copy = record["staging"]
        self.cols.create(copy)
        with self.failed_lookup(copy), self.assertLogs("services.answer_config", "WARNING"):
            with self.assertRaises(answer_config.InvalidAnswerSettings):
                collection_recovery.discard(record, self.weaviate)
        self.assertTrue(answer_config.exists(copy))
        self.assertEqual(len(list(collection_recovery._root().glob("*.json"))), 1)
        self.assertEqual(collection_recovery.sweep(self.weaviate), [copy])
        self.assertFalse(answer_config.exists(copy))
        self.assertFalse(list(collection_recovery._root().glob("*.json")))
        self.assertEqual(answer_config.load("Corpus")["rules"], "own")

    def test_a_failed_rebuild_keeps_the_set_on_both(self):
        saved = self.put("Corpus", rules="own")
        self.cols.create_failure = True
        with self.assertRaises(importer.PackageError) as error:
            self.rebuild()
        copy = error.exception.detail["recovered_as"]
        self.assertEqual(answer_config.load(copy)["rules"], "own")
        self.assertEqual(answer_config.load("Corpus"), saved)

    def test_a_set_that_cant_be_used_stops_the_job_with_the_collection_unchanged(self):
        self.put("Other", rules=MARK)
        self.path("Corpus").write_bytes(self.path("Other").read_bytes())
        rows = dict(self.cols.get("Corpus").rows)
        tuning._jobs["job"] = {"job_id": "job", "status": "queued", "collection": "Corpus", "operation": "reembed",
                               "chunks_total": 0, "chunks_written": 0, "notes": [], "error": None,
                               "error_code": None, "error_detail": None}
        collection_writes.register_job("Corpus", "tune", "job")
        self.addCleanup(collection_writes.end_job, "tune", "job")
        with patch.object(tuning, "_log"):
            tuning._run("job", "Corpus", "reembed", {})
        job = tuning._jobs["job"]
        self.assertEqual((job["status"], job["error_code"]), ("failed", "TUNE_FAILED"), job)
        self.assertIn("Save this collection's answer settings again", job["error"])
        self.assertNotIn("Zebra", job["error"])
        self.assertEqual(sorted(self.cols.items), ["Corpus", "Other"])
        self.assertEqual(self.cols.get("Corpus").rows, rows)
        self.assertFalse(list(collection_recovery._root().glob("*.json")))


if __name__ == "__main__":
    unittest.main()
