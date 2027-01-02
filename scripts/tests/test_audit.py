"""The audit log (#29): records, rotation, concurrent writers, the settings,
write failures, jobs, the request middleware, the API and CSV, and the operator
command.

Runs with the API's dependencies, in the built API image with no network
(`19_audit.sh`):

    docker run --rm --network none -v "$PWD:/repo:ro" -w /repo -e RAG_TEST_API_DIR=/repo/api \\
      "$(docker compose images -q api)" python scripts/tests/test_audit.py

Every test uses its own temporary audit folder, account store and upload
folder; requests go through `main.app` with FastAPI's TestClient, without the
lifespan, and nothing reaches a backend.
"""
import csv
import io
import json
import logging
import os
import re
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from datetime import date, datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

API_DIR = os.environ.get("RAG_TEST_API_DIR") or str(Path(__file__).resolve().parents[2] / "api")
sys.path.insert(0, API_DIR)

from fastapi.testclient import TestClient
from pydantic import ValidationError

import config
from config import settings
from main import app
from auth import mfa, passwords, policy, store
from services import audit, jobstore

ORIGIN = "http://testserver"
ID = re.compile(r"\d{19}-[0-9a-f]{6}\Z")
TIME = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z\Z")


class AuditTestCase(unittest.TestCase):
    """A fresh audit folder, account store and upload folder per test."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.audit_dir = self.root / "audit"
        for name, value in (("audit_dir", str(self.audit_dir)), ("auth_dir", str(self.root / "auth")),
                            ("upload_dir", str(self.root / "uploads"))):
            target = patch.object(settings, name, value)
            target.start()
            self.addCleanup(target.stop)
        (self.root / "auth").mkdir()
        # Failed-login windows (#577) are process-wide: none carries over.
        with audit._logins_lock:
            audit._logins.clear()
        self.addCleanup(audit._logins.clear)
        self.client = TestClient(app, raise_server_exceptions=False)
        self.addCleanup(self.client.close)

    def records(self):
        """Every record, oldest first."""
        return list(reversed(list(audit.newest_first())))

    def raw(self):
        return "".join(p.read_text() for p in sorted(self.audit_dir.glob("audit.jsonl*")))

    def make(self, username, role):
        password = passwords.generate_password()
        store.create_user(username, role, password, bootstrap=not store.is_set_up(), must_change_password=False)
        return password

    def setup_roles(self):
        self.passwords = {role: self.make(name, role) for role, name in
                          (("engineer", "eng"), ("developer", "dev"), ("end_user", "user"))}

    def session(self, username):
        token = store.create_session(store.get_user(username).id)
        return {"Cookie": f"{store.COOKIE}={token}", "Origin": ORIGIN}

    def last(self, action):
        found = [r for r in self.records() if r["action"] == action]
        self.assertTrue(found, f"no {action} record in {[r['action'] for r in self.records()]}")
        return found[-1]


class RecordTests(AuditTestCase):
    def test_shape(self):
        self.assertTrue(audit.record("query", result="success", actor="eng", actor_kind="user", role="engineer",
                                     client_ip="10.0.0.1", collection="Docs", status_code=200,
                                     details={"top_k": 5}))
        (item,) = self.records()
        self.assertEqual(list(item), list(audit.KEYS))
        self.assertRegex(item["id"], ID)
        self.assertRegex(item["time"], TIME)
        self.assertEqual((item["actor"], item["role"], item["collection"], item["details"], item["key_id"]),
                         ("eng", "engineer", "Docs", {"top_k": 5}, None))
        self.assertEqual(stat.S_IMODE(self.audit_dir.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE((self.audit_dir / "audit.jsonl").stat().st_mode), 0o600)

    def test_ids_follow_line_order(self):
        for n in range(50):
            audit.record("query", result="success", details={"n": n})
        ids = [r["id"] for r in self.records()]
        self.assertEqual(ids, sorted(ids))
        self.assertEqual(len(set(ids)), 50)
        self.assertEqual([r["details"]["n"] for r in self.records()], list(range(50)))

    def test_rotation_and_keep(self):
        with patch.object(settings, "audit_log_max_bytes", 4096), patch.object(settings, "audit_log_keep", 3):
            for n in range(400):
                audit.record("query", result="success", details={"n": n, "pad": "x" * 100})
            names = sorted(p.name for p in self.audit_dir.glob("audit.jsonl*"))
            self.assertEqual(names, ["audit.jsonl", "audit.jsonl.1", "audit.jsonl.2", "audit.jsonl.3"])
            for path in self.audit_dir.glob("audit.jsonl.*"):
                self.assertGreaterEqual(path.stat().st_size, 4096)
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            kept = [r["details"]["n"] for r in self.records()]
            # The newest records, contiguous, ending with the last one written.
            self.assertEqual(kept, list(range(kept[0], 400)))
            self.assertGreater(kept[0], 0)

    def test_torn_line_is_skipped(self):
        audit.record("query", result="success")
        with open(self.audit_dir / "audit.jsonl", "a") as handle:
            handle.write('{"id": "torn')
        audit.record("query", result="refused")
        self.assertEqual([r["result"] for r in self.records()], ["success", "refused"])

    def test_concurrent_threads_and_a_second_process(self):
        script = ("import sys; sys.path.insert(0, sys.argv[1]);"
                  "from services import audit\n"
                  "for n in range(200): audit.record('operator.enable', result='success', details={'n': n})")
        env = {**os.environ, "AUDIT_DIR": str(self.audit_dir), "AUTH_DIR": str(self.root / "auth")}
        child = subprocess.Popen([sys.executable, "-c", script, API_DIR], env=env, cwd=API_DIR)

        def write():
            for n in range(100):
                audit.record("query", result="success", details={"n": n, "pad": "y" * 300})

        threads = [threading.Thread(target=write) for _ in range(6)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(child.wait(timeout=120), 0)
        lines = (self.audit_dir / "audit.jsonl").read_text().splitlines()
        self.assertEqual(len(lines), 800)
        items = [json.loads(line) for line in lines]          # every line whole
        ids = [i["id"] for i in items]
        self.assertEqual(len(set(ids)), 800)
        self.assertEqual(ids, sorted(ids))
        self.assertEqual(sum(1 for i in items if i["action"] == "operator.enable"), 200)

    def test_write_failure_is_counted_and_logged_never_raised(self):
        blocker = self.root / "file"
        blocker.write_text("not a folder")
        before = audit.failed_writes()
        with patch.object(settings, "audit_dir", str(blocker / "audit")), \
                self.assertLogs("audit", level="ERROR") as logs:
            self.assertFalse(audit.record("query", result="success"))
        self.assertEqual(audit.failed_writes(), before + 1)
        self.assertIn("query", logs.output[0])

    def test_write_failure_leaves_the_answer_alone(self):
        self.setup_roles()
        blocker = self.root / "file"
        blocker.write_text("not a folder")
        with patch.object(settings, "audit_dir", str(blocker / "audit")), self.assertLogs("audit", level="ERROR"):
            answer = self.client.post("/auth/login", json={"username": "eng", "password": self.passwords["engineer"]})
        self.assertEqual(answer.status_code, 200)
        self.assertEqual(answer.json()["username"], "eng")


class SettingsTests(unittest.TestCase):
    def test_question_setting_is_an_exact_boolean(self):
        self.assertFalse(config.Settings().audit_log_questions)
        self.assertTrue(config.Settings(audit_log_questions="true").audit_log_questions)
        for value in ("yes", "1", "True", "on", ""):
            with self.subTest(value=value), self.assertRaises(ValidationError):
                config.Settings(audit_log_questions=value)

    def test_rotation_settings(self):
        defaults = config.Settings()
        self.assertEqual((defaults.audit_log_max_bytes, defaults.audit_log_keep, defaults.audit_dir),
                         (10 * 1024 * 1024, 10, "/app/uploads/audit"))
        for field, value in (("audit_log_max_bytes", 4095), ("audit_log_keep", 0), ("audit_log_keep", 1001)):
            with self.subTest(field=field, value=value), self.assertRaises(ValidationError):
                config.Settings(**{field: value})
        self.assertEqual(config.Settings(audit_log_max_bytes=4096, audit_log_keep=1000).audit_log_keep, 1000)


class PolicyTests(unittest.TestCase):
    def test_audit_routes_are_engineer_and_human_only(self):
        for path in ("/audit", "/audit.csv"):
            self.assertEqual(policy.ACCESS[("GET", path)], policy.ENGINEER)
            self.assertIn(path, policy.HUMAN_ONLY)

    def test_every_audited_route_is_a_policy_route(self):
        for key in audit.ACTIONS:
            self.assertIn(key, policy.ACCESS)
        # One action per route, except the preparation area's downloads and
        # deletes (#638), two routes each, told apart by details.kind.
        shared = {"prepare.download": 2, "prepare.delete": 2}
        for action in set(audit.ACTIONS.values()):
            routes = [key for key, name in audit.ACTIONS.items() if name == action]
            self.assertEqual(len(routes), shared.get(action, 1), action)

    def test_the_job_lists_are_not_audited(self):
        # The running and recent job lists (#617) are reads, never recorded (#629).
        for key in (("GET", "/ingest/jobs"), ("GET", "/export/jobs"), ("GET", "/import/jobs"),
                    ("GET", "/goldstandard/sessions")):
            with self.subTest(route=key):
                self.assertIn(key, policy.ACCESS)
                self.assertNotIn(key, audit.ACTIONS)


class MiddlewareTests(AuditTestCase):
    def setUp(self):
        super().setUp()
        self.setup_roles()

    def test_login_success_failure_and_throttle(self):
        password = self.passwords["developer"]
        self.client.post("/auth/login", json={"username": "Dev", "password": password},
                         headers={"X-Real-IP": "192.168.1.7"})
        ok = self.last("auth.login")
        self.assertEqual((ok["actor"], ok["actor_kind"], ok["role"], ok["result"], ok["status_code"], ok["client_ip"]),
                         ("dev", "user", "developer", "success", 200, "192.168.1.7"))
        self.client.post("/auth/login", json={"username": "Nobody", "password": "wrong-password-1"})
        failed = self.last("auth.login")
        self.assertEqual((failed["actor"], failed["actor_kind"], failed["role"], failed["target"], failed["result"],
                          failed["status_code"], failed["details"]),
                         (None, "anonymous", None, "Nobody", "refused", 401, {"code": "LOGIN_FAILED"}))
        for _ in range(6):                                   # the sixth is throttled
            self.client.post("/auth/login", json={"username": "user", "password": "wrong-password-1"})
        self.assertEqual(self.last("auth.login")["details"], {"code": "LOGIN_THROTTLED"})
        self.assertEqual(self.last("auth.login")["status_code"], 429)
        text = self.raw()
        for secret in (password, "wrong-password-1"):
            self.assertNotIn(secret, text)

    def test_second_factor_records(self):
        # S10 of RD-117 (#607): each code attempt is its own record with the
        # user as actor, never counted in a window, and no code is written.
        dev = store.get_user("dev")
        secret, _ = store.start_enrollment(dev.id, "dev")
        token = store.create_session(dev.id)
        codes = store.confirm_enrollment(store.authenticate(token), mfa.code_at(secret, int(time.time() // 30) - 1))
        login = self.client.post("/auth/login", json={"username": "dev", "password": self.passwords["developer"]})
        self.assertEqual(login.json(), {"mfa_required": True})
        started = self.last("auth.login")
        self.assertEqual((started["actor"], started["result"], started["details"]), ("dev", "success", {"mfa": "required"}))
        challenge = login.cookies.get(store.MFA_COOKIE)
        self.client.cookies.clear()
        for _ in range(2):
            self.client.post("/auth/login/mfa", json={"code": "zzzz-zzzz-zzzz-zzzz"},
                             headers={"Cookie": f"{store.MFA_COOKIE}={challenge}"})
        # Non-ASCII digits are a wrong code like any other, with its record (#607 review).
        self.client.post("/auth/login/mfa", json={"code": "\u0661\u0662\u0663\u0664\u0665\u0666"},
                         headers={"Cookie": f"{store.MFA_COOKIE}={challenge}"})
        failed = [r for r in self.records() if r["action"] == "auth.mfa"]
        self.assertEqual(len(failed), 3)
        for item in failed:
            self.assertEqual((item["actor"], item["actor_kind"], item["role"], item["result"], item["status_code"],
                              item["details"]),
                             ("dev", "user", "developer", "refused", 401, {"method": "recovery", "code": "MFA_FAILED"}))
        self.client.post("/auth/login/mfa", json={"code": codes[0]}, headers={"Cookie": f"{store.MFA_COOKIE}={challenge}"})
        ok = self.last("auth.mfa")
        self.assertEqual((ok["actor"], ok["result"], ok["details"]), ("dev", "success", {"method": "recovery"}))
        # No live challenge: nobody is named and nothing is written.
        count = len(self.records())
        self.client.post("/auth/login/mfa", json={"code": "123456"}, headers={"Cookie": f"{store.MFA_COOKIE}=nope"})
        self.assertEqual(len(self.records()), count)
        text = self.raw()
        for value in [secret, challenge, "zzzz-zzzz-zzzz-zzzz"] + codes:
            self.assertNotIn(value, text)

    def test_enrollment_reset_and_switch_records(self):
        eng = self.session("eng")
        started = self.client.post("/auth/mfa/enroll", headers=eng).json()
        self.client.post("/auth/mfa/enroll/confirm", headers=eng,
                         json={"code": mfa.code_at(started["secret"], int(time.time() // 30))})
        enrolled = self.last("auth.mfa.enroll")
        self.assertEqual((enrolled["actor"], enrolled["result"]), ("eng", "success"))
        self.client.post("/auth/mfa/policy", headers=eng, json={"required": True})
        switched = self.last("admin.mfa.policy")
        self.assertEqual((switched["actor"], switched["result"], switched["details"]), ("eng", "success", {"required": True}))
        self.client.post("/auth/users/dev/reset-mfa", headers=eng)
        reset = self.last("admin.user.reset-mfa")
        self.assertEqual((reset["actor"], reset["target"], reset["result"]), ("eng", "dev", "success"))
        self.assertNotIn(started["secret"], self.raw())

    def test_logout_and_password_change(self):
        headers = self.session("user")
        self.client.post("/auth/password", headers=headers,
                         json={"current_password": "wrong-current-pw", "new_password": "a-new-password-123"})
        refused = self.last("auth.password")
        self.assertEqual((refused["actor"], refused["result"], refused["details"]),
                         ("user", "refused", {"code": "PASSWORD_INCORRECT"}))
        self.client.post("/auth/logout", headers=headers)
        out = self.last("auth.logout")
        self.assertEqual((out["actor"], out["role"], out["result"]), ("user", "end_user", "success"))
        self.assertNotIn("wrong-current-pw", self.raw())
        self.assertNotIn("a-new-password-123", self.raw())

    def test_identified_403_is_recorded_401_and_unaudited_routes_are_not(self):
        self.client.delete("/collections/Secret?confirm=true", headers=self.session("dev"))
        refused = self.last("collection.delete")
        self.assertEqual((refused["actor"], refused["role"], refused["collection"], refused["result"],
                          refused["status_code"], refused["details"]),
                         ("dev", "developer", "Secret", "refused", 403, {"code": "FORBIDDEN"}))
        count = len(self.records())
        self.client.delete("/collections/Secret?confirm=true")                    # 401: not recorded
        self.client.post("/auth/users/dev/role", json={"role": "engineer"})       # 401 with a target: not recorded
        self.client.get("/collections", headers=self.session("user"))             # not an audited route
        self.assertEqual(len(self.records()), count)

    def test_cross_origin_and_password_change_required_refusals(self):
        headers = {**self.session("eng"), "Origin": "http://elsewhere.example"}
        self.client.post("/ingest/config", headers=headers, json={})
        self.assertEqual(self.last("ingest.config")["details"], {"code": "CROSS_ORIGIN_REFUSED"})
        store.reset_password("dev", passwords.generate_password())
        self.client.post("/retrieval/config", headers=self.session("dev"), json={})
        record = self.last("retrieval.config")
        self.assertEqual((record["actor"], record["details"]), ("dev", {"code": "PASSWORD_CHANGE_REQUIRED"}))

    def test_service_key_actor(self):
        store.create_principal("nightly", "engineer")
        key, secret = store.issue_key("nightly", 30, "")
        answer = self.client.get("/audit", headers={"Authorization": "Bearer " + secret})
        self.assertEqual((answer.status_code, answer.json()["error"]["code"]), (403, "KEY_NOT_ALLOWED"))
        record = self.last("audit.view")
        self.assertEqual((record["actor"], record["actor_kind"], record["role"], record["key_id"], record["result"]),
                         ("nightly", "service", "engineer", key.id, "refused"))
        self.assertNotIn(secret, self.raw())
        self.assertNotIn(secret.split("_", 2)[2], self.raw())

    def test_query_question_only_when_turned_on(self):
        body = {"question": "What is the patient's diagnosis?", "collection": "Docs", "top_k": 3}
        with patch("services.weaviate_client.collection_exists", AsyncMock(return_value=False)):
            self.assertEqual(self.client.post("/query", headers=self.session("user"), json=body).status_code, 404)
            off = self.last("query")
            with patch.object(settings, "audit_log_questions", True):
                self.client.post("/query", headers=self.session("user"), json=body)
            on = self.last("query")
        self.assertEqual(off["details"], {"retrieval_mode": "hnsw", "top_k": 3, "alpha": 0.75,
                                          "response_format": "end_user", "include_citations": False,
                                          "code": "COLLECTION_NOT_FOUND"})
        self.assertEqual((off["collection"], off["result"]), ("Docs", "refused"))
        self.assertEqual(on["details"]["question"], body["question"])
        self.assertEqual(sum(body["question"] in json.dumps(r) for r in self.records()), 1)

    def test_query_question_is_pii_scrubbed(self):
        # #1115: a recorded question never keeps an email, phone, address or ID number.
        body = {"question": "Is jo@example.com at 12 Oak Street, SSN 123-45-6789, phone (410) 555-0123?",
                "collection": "Docs"}
        with patch("services.weaviate_client.collection_exists", AsyncMock(return_value=False)), \
                patch.object(settings, "audit_log_questions", True):
            self.client.post("/query", headers=self.session("user"), json=body)
        self.assertEqual(self.last("query")["details"]["question"],
                         "Is [EMAIL] at [ADDRESS], SSN [ID], phone [PHONE]?")
        for secret in ("jo@example.com", "Oak Street", "6789", "555-0123"):
            self.assertNotIn(secret, self.raw())

    def test_export_records_encryption_never_the_passphrase(self):
        with patch("services.weaviate_client.collection_exists", AsyncMock(return_value=False)):
            self.client.post("/export", headers=self.session("dev"),
                             json={"collection": "Docs", "passphrase": "correct horse battery staple"})
        record = self.last("export")
        self.assertEqual(record["details"], {"include_models": False, "encrypted": True,
                                             "encryption": "passphrase",     # #676
                                             "code": "COLLECTION_NOT_FOUND"})
        self.assertNotIn("correct horse battery staple", self.raw())

    def test_validation_refusal_is_recorded(self):
        self.client.post("/collections", headers=self.session("dev"), json={})
        record = self.last("collection.create")
        self.assertEqual((record["result"], record["status_code"], record["details"]),
                         ("refused", 422, {"code": "INVALID_PARAMETER"}))

    def test_admin_actions_name_the_target_never_the_password(self):
        headers = self.session("eng")
        created = self.client.post("/auth/users", headers=headers, json={"username": "New.Person", "role": "developer"})
        self.assertEqual(created.status_code, 201)
        record = self.last("admin.user.create")
        self.assertEqual((record["actor"], record["target"], record["details"], record["result"]),
                         ("eng", "new.person", {"role": "developer"}, "success"))
        self.assertNotIn(created.json()["password"], self.raw())
        self.client.post("/auth/users/new.person/role", headers=headers, json={"role": "end_user"})
        self.assertEqual(self.last("admin.user.set-role")["details"], {"role": "end_user"})
        self.client.post("/auth/users/eng/reset-password", headers=headers)
        self.assertEqual(self.last("admin.user.reset-password")["details"], {"code": "SELF_RESET_REFUSED"})
        self.client.post("/auth/service-principals", headers=headers, json={"name": "svc", "role": "end_user"})
        issued = self.client.post("/auth/service-principals/svc/keys", headers=headers, json={})
        record = self.last("admin.key.issue")
        self.assertEqual((record["target"], record["details"]["key_id"]), ("svc", issued.json()["key"]["id"]))
        self.assertNotIn(issued.json()["secret"], self.raw())
        self.client.post(f"/auth/service-principals/svc/keys/{issued.json()['key']['id']}/revoke", headers=headers)
        self.assertEqual(self.last("admin.key.revoke")["details"], {"key_id": issued.json()["key"]["id"]})


class ApiTests(AuditTestCase):
    def setUp(self):
        super().setUp()
        for n in range(5):
            audit.record("query", result="success", actor="a", actor_kind="user", role="end_user",
                         collection="Docs", details={"n": n})
        audit.record("auth.login", result="refused", target="=HYPERLINK(1)", status_code=401,
                     details={"code": "LOGIN_FAILED"})
        audit.record("collection.delete", result="success", actor="b", actor_kind="user", role="engineer",
                     collection="Other")
        self.make("eng", "engineer")
        self.make("dev", "developer")

    def get(self, path, user="eng"):
        return self.client.get(path, headers=self.session(user))

    def test_refused_below_engineer(self):
        for path in ("/audit", "/audit.csv"):
            self.assertEqual(self.get(path, "dev").status_code, 403)

    def test_page_newest_first_with_filters_and_cursor(self):
        answer = self.get("/audit")
        self.assertEqual(answer.status_code, 200)
        self.assertEqual(answer.headers["cache-control"], "no-store")
        body = answer.json()
        self.assertEqual([r["action"] for r in body["records"][:2]], ["collection.delete", "auth.login"])
        self.assertIsNone(body["next_before"])
        self.assertFalse(body["question_text_logged"])
        self.assertEqual(body["failed_writes"], audit.failed_writes())
        first = self.get("/audit?action=query&limit=2").json()
        self.assertEqual([r["details"]["n"] for r in first["records"]], [4, 3])
        second = self.get(f"/audit?action=query&limit=2&before={first['next_before']}").json()
        self.assertEqual([r["details"]["n"] for r in second["records"]], [2, 1])
        third = self.get(f"/audit?action=query&limit=2&before={second['next_before']}").json()
        self.assertEqual(([r["details"]["n"] for r in third["records"]], third["next_before"]), ([0], None))
        self.assertEqual(len(self.get("/audit?collection=Other").json()["records"]), 1)
        self.assertEqual(len(self.get("/audit?actor=a&result=success").json()["records"]), 5)
        self.assertEqual(self.get("/audit?to=2000-01-01T00:00:00Z").json()["records"], [])
        self.assertGreaterEqual(len(self.get("/audit?from=2000-01-01T00:00:00").json()["records"]), 7)

    def test_view_is_recorded_after_it_answers(self):
        body = self.get("/audit?action=query").json()
        self.assertNotIn("audit.view", [r["action"] for r in body["records"]])
        record = self.last("audit.view")
        self.assertEqual((record["actor"], record["details"], record["result"]),
                         ("eng", {"action": "query"}, "success"))

    def test_invalid_parameters(self):
        # "²" passes str.isdigit() but int() rejects it; "٣" is a digit int() reads
        # as 3. Only ASCII digits are a limit: both are 422, never a 500.
        for query in ("limit=0", "limit=1001", "limit=x", "before=abc", "result=maybe", "from=yesterday",
                      "limit=%C2%B2", "limit=%D9%A3"):
            with self.subTest(query=query):
                answer = self.get("/audit?" + query)
                self.assertEqual((answer.status_code, answer.json()["error"]["code"]), (422, "INVALID_PARAMETER"))

    def test_csv(self):
        answer = self.get("/audit.csv?action=auth.login")
        self.assertEqual(answer.status_code, 200)
        self.assertTrue(answer.headers["content-type"].startswith("text/csv"))
        self.assertRegex(answer.headers["content-disposition"], r'attachment; filename="audit-\d{8}T\d{6}Z\.csv"')
        rows = list(csv.reader(io.StringIO(answer.text)))
        self.assertEqual(rows[0], list(audit.CSV_COLUMNS))
        self.assertEqual(len(rows), 2)
        row = dict(zip(rows[0], rows[1]))
        self.assertEqual((row["target"], row["actor"], row["status_code"], row["details"]),
                         ("'=HYPERLINK(1)", "", "401", '{"code":"LOGIN_FAILED"}'))
        everything = list(csv.reader(io.StringIO(self.get("/audit.csv").text)))
        self.assertEqual(len(everything), 1 + 7 + 1)      # header, the records, the earlier download
        self.assertEqual(self.last("audit.download")["details"], {})


class JobTests(AuditTestCase):
    PRINCIPAL = store.Principal(1, "dev", "developer", False, "")

    def started(self, store_, job_id, action="export", **details):
        ctx = {"scope": {"state": {"auth": self.PRINCIPAL}}, "action": action, "actor": None,
               "actor_kind": "anonymous", "role": None, "key_id": None, "client_ip": "10.1.1.1",
               "collection": "Docs", "target": None, "details": details, "job_recorded": False}
        token = audit._current.set(ctx)
        try:
            store_[job_id] = {"job_id": job_id, "status": "queued", "collection": "Docs"}
        finally:
            audit._current.reset(token)
        self.assertTrue(ctx["job_recorded"])
        return store_[job_id]

    def test_accepted_then_one_end_record(self):
        jobs = jobstore.JobStore("export")
        jobs.load()
        job = self.started(jobs, "abc123", include_models=False, encrypted=False)
        job["status"] = "running"
        job.update(status="completed", filename="docs.tar.gz", fidelity="with-sources")
        job["status"] = "completed"
        job["warnings"] = []
        accepted, ended = [r for r in self.records() if r["job_id"] == "abc123"]
        self.assertEqual((accepted["result"], accepted["status_code"], accepted["actor"], accepted["client_ip"]),
                         ("accepted", 202, "dev", "10.1.1.1"))
        self.assertEqual((ended["result"], ended["status_code"], ended["actor"], ended["role"], ended["collection"]),
                         ("succeeded", None, "dev", "developer", "Docs"))
        self.assertEqual(ended["details"], {"include_models": False, "encrypted": False, "job_status": "completed",
                                            "package": "docs.tar.gz", "fidelity": "with-sources"})
        self.assertNotIn("_audit", jobstore.JobStore.__dict__)

    def test_partial_is_failed_and_unaudited_jobs_write_nothing(self):
        jobs = jobstore.JobStore("ingest")
        jobs.load()
        job = self.started(jobs, "ing1", action="ingest", files=["a.pdf"], file_count=1, total_bytes=10)
        job["status"] = "partial"
        self.assertEqual(self.records()[-1]["result"], "failed")
        self.assertEqual(self.records()[-1]["details"]["job_status"], "partial")
        jobs["plain"] = {"job_id": "plain", "status": "queued"}
        jobs["plain"]["status"] = "completed"
        self.assertEqual([r for r in self.records() if r["job_id"] == "plain"], [])

    def test_interrupted_at_start(self):
        jobs = jobstore.JobStore("tune")
        jobs.load()
        job = self.started(jobs, "tun1", action="tune.rechunk", operation="rechunk")
        job["status"] = "running"
        again = jobstore.JobStore("tune")
        self.assertEqual(again.load(), ["tun1"])
        ended = self.records()[-1]
        self.assertEqual((ended["action"], ended["result"], ended["job_id"], ended["actor"]),
                         ("tune.rechunk", "interrupted", "tun1", "dev"))
        once_more = jobstore.JobStore("tune")
        once_more.load()
        self.assertEqual(sum(1 for r in self.records() if r["job_id"] == "tun1"), 2)

    def test_import_end_names_the_collection(self):
        jobs = jobstore.JobStore("import")
        jobs.load()
        job = self.started(jobs, "imp1", action="import", package="p.tar.gz", on_conflict="rename", encrypted=False)
        job.update(status="completed", collection="Docs_2")
        self.assertEqual(self.records()[-1]["collection"], "Docs_2")


class CommandTests(AuditTestCase):
    def run_auth(self, *args):
        env = {**os.environ, "AUTH_DIR": str(self.root / "auth"), "AUDIT_DIR": str(self.audit_dir)}
        return subprocess.run([sys.executable, "-m", "auth", *args], cwd=API_DIR, env=env,
                              capture_output=True, text=True, timeout=120)

    def test_operator_actions_are_recorded_never_the_password(self):
        made = self.run_auth("bootstrap", "Admin")
        self.assertEqual(made.returncode, 0, made.stderr)
        record = self.last("operator.bootstrap")
        self.assertEqual((record["actor"], record["actor_kind"], record["target"], record["details"],
                          record["result"], record["client_ip"], record["status_code"]),
                         ("operator", "operator", "admin", {"role": "engineer"}, "success", None, None))
        refused = self.run_auth("bootstrap", "second")
        self.assertEqual(refused.returncode, 1)
        self.assertEqual(self.last("operator.bootstrap")["result"], "refused")
        self.assertIn("code", self.last("operator.bootstrap")["details"])
        reset = self.run_auth("reset-password", "admin")
        self.assertEqual(self.last("operator.reset-password")["target"], "admin")
        self.assertEqual(self.run_auth("reset-mfa", "admin").returncode, 0)          # #607
        mfa_reset = self.last("operator.reset-mfa")
        self.assertEqual((mfa_reset["actor"], mfa_reset["target"], mfa_reset["result"]), ("operator", "admin", "success"))
        count = len(self.records())
        self.run_auth("list")
        self.run_auth("set-role", "!!", "developer")                   # usage error
        self.assertEqual(len(self.records()), count)
        for secret in (made.stdout.strip(), reset.stdout.strip()):
            self.assertNotIn(secret, self.raw())

    def test_unwritable_log_is_one_more_stderr_line(self):
        blocker = self.root / "file"
        blocker.write_text("x")
        env = {**os.environ, "AUTH_DIR": str(self.root / "auth"), "AUDIT_DIR": str(blocker / "audit")}
        result = subprocess.run([sys.executable, "-m", "auth", "bootstrap", "admin"], cwd=API_DIR, env=env,
                                capture_output=True, text=True, timeout=120)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("the audit record could not be written", result.stderr)


class ReviewerEdgeTests(AuditTestCase):
    """The testing reviewer's additions: concurrent appends across a rotation,
    the smallest keep, write failures in an existing folder and in a job, the
    failed-write count on the API, and a read that spans a rotation."""

    def all_lines(self):
        """Every line of every file, oldest file first."""
        names = sorted(self.audit_dir.glob("audit.jsonl.*"), key=lambda p: -int(p.suffix[1:]))
        current = self.audit_dir / "audit.jsonl"
        if current.exists():                  # absent right after a rotation
            names.append(current)
        return [line for path in names for line in path.read_text().splitlines()]

    def test_concurrent_appends_across_rotations_lose_nothing(self):
        # 6 threads and a second process, with rotation every few dozen records
        # and enough files kept to hold them all: every record is kept exactly
        # once, every line is whole, and ids follow the order of the files.
        script = ("import sys; sys.path.insert(0, sys.argv[1]);"
                  "from services import audit\n"
                  "for n in range(200): audit.record('operator.enable', result='success', details={'n': n})")
        env = {**os.environ, "AUDIT_DIR": str(self.audit_dir), "AUTH_DIR": str(self.root / "auth"),
               "AUDIT_LOG_MAX_BYTES": "8192", "AUDIT_LOG_KEEP": "1000"}
        with patch.object(settings, "audit_log_max_bytes", 8192), patch.object(settings, "audit_log_keep", 1000):
            child = subprocess.Popen([sys.executable, "-c", script, API_DIR], env=env, cwd=API_DIR)

            def write(t):
                for n in range(100):
                    audit.record("query", result="success", details={"t": t, "n": n, "pad": "z" * 200})

            threads = [threading.Thread(target=write, args=(t,)) for t in range(6)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
            self.assertEqual(child.wait(timeout=120), 0)
            self.assertGreater(len(list(self.audit_dir.glob("audit.jsonl.*"))), 5)   # it did rotate
            items = [json.loads(line) for line in self.all_lines()]                  # every line whole
            ids = [i["id"] for i in items]
            self.assertEqual(len(ids), 800)
            self.assertEqual(len(set(ids)), 800)
            self.assertEqual(ids, sorted(ids))
            mine = sorted((i["details"]["t"], i["details"]["n"]) for i in items if i["action"] == "query")
            self.assertEqual(mine, [(t, n) for t in range(6) for n in range(100)])
            self.assertEqual(sorted(i["details"]["n"] for i in items if i["action"] == "operator.enable"),
                             list(range(200)))

    def test_keep_one(self):
        with patch.object(settings, "audit_log_max_bytes", 4096), patch.object(settings, "audit_log_keep", 1):
            for n in range(200):
                audit.record("query", result="success", details={"n": n, "pad": "x" * 100})
            names = sorted(p.name for p in self.audit_dir.glob("audit.jsonl*"))
            self.assertEqual(names, ["audit.jsonl", "audit.jsonl.1"])
            kept = [r["details"]["n"] for r in self.records()]
            self.assertEqual(kept, list(range(kept[0], 200)))

    def test_rotation_at_exactly_the_limit(self):
        # A file that reaches the limit exactly is rotated; one byte under isn't.
        audit.record("query", result="success")
        size = (self.audit_dir / "audit.jsonl").stat().st_size
        with patch.object(settings, "audit_log_max_bytes", 2 * size):
            audit.record("query", result="success")
        self.assertTrue((self.audit_dir / "audit.jsonl.1").is_file())
        self.assertFalse((self.audit_dir / "audit.jsonl").exists())
        audit.record("query", result="success")
        with patch.object(settings, "audit_log_max_bytes", 2 * size + 1):
            audit.record("query", result="success")
        self.assertFalse((self.audit_dir / "audit.jsonl.2").exists())
        self.assertEqual(len(self.records()), 4)

    def test_write_failure_in_an_existing_folder(self):
        # The folder exists but the file can't be opened (a directory in its
        # place, which fails even as root): counted, logged, never raised, and
        # the next record after the cause is gone is written.
        audit.record("query", result="success")
        (self.audit_dir / "audit.jsonl").rename(self.audit_dir / "audit.jsonl.1")
        (self.audit_dir / "audit.jsonl").mkdir()
        before = audit.failed_writes()
        with self.assertLogs("audit", level="ERROR"):
            self.assertFalse(audit.record("query", result="refused"))
        self.assertEqual(audit.failed_writes(), before + 1)
        (self.audit_dir / "audit.jsonl").rmdir()
        self.assertTrue(audit.record("query", result="error"))
        self.assertEqual([r["result"] for r in self.records()], ["success", "error"])

    def test_failed_writes_reach_the_api(self):
        self.make("eng", "engineer")
        headers = self.session("eng")
        before = self.client.get("/audit", headers=headers).json()["failed_writes"]
        blocker = self.root / "file"
        blocker.write_text("not a folder")
        with patch.object(settings, "audit_dir", str(blocker / "audit")), self.assertLogs("audit", level="ERROR"):
            answer = self.client.post("/collections", headers=headers, json={})
        self.assertEqual(answer.status_code, 422)                 # the answer is the route's own
        body = self.client.get("/audit", headers=headers).json()
        # The failed collection.create plus the audit.view of the first read.
        self.assertGreaterEqual(body["failed_writes"], before + 1)
        self.assertEqual(body["failed_writes"], audit.failed_writes())

    def test_write_failure_never_stops_a_job(self):
        principal = store.Principal(1, "dev", "developer", False, "")
        jobs = jobstore.JobStore("export")
        jobs.load()
        ctx = {"scope": {"state": {"auth": principal}}, "action": "export", "actor": None,
               "actor_kind": "anonymous", "role": None, "key_id": None, "client_ip": "10.1.1.1",
               "collection": "Docs", "target": None, "details": {}, "job_recorded": False}
        blocker = self.root / "file"
        blocker.write_text("not a folder")
        before = audit.failed_writes()
        with patch.object(settings, "audit_dir", str(blocker / "audit")), self.assertLogs("audit", level="ERROR"):
            token = audit._current.set(ctx)
            try:
                jobs["exp1"] = {"job_id": "exp1", "status": "queued", "collection": "Docs"}
            finally:
                audit._current.reset(token)
            jobs["exp1"]["status"] = "completed"
        self.assertEqual(jobs["exp1"]["status"], "completed")
        self.assertEqual(audit.failed_writes(), before + 2)       # accepted and ended, both counted
        self.assertEqual(self.records(), [])

    def test_a_read_that_spans_a_rotation_has_no_duplicates(self):
        # GET /audit and /audit.csv read the files without the write lock. A
        # rotation between reading audit.jsonl and audit.jsonl.1 must not make
        # one record appear twice.
        with patch.object(settings, "audit_log_max_bytes", 4096), patch.object(settings, "audit_log_keep", 50):
            n = 0
            while not (self.audit_dir / "audit.jsonl.1").exists():
                audit.record("query", result="success", details={"n": n, "pad": "x" * 100})
                n += 1
            audit.record("query", result="success", details={"n": n, "pad": "x" * 100})
            present = {item["id"] for item in audit.newest_first()}   # every record when the read starts
            reader = audit.newest_first()
            seen = [next(reader)["id"]]                           # audit.jsonl has been read
            while not (self.audit_dir / "audit.jsonl.2").exists():
                audit.record("query", result="success", details={"pad": "x" * 100})
            seen += [item["id"] for item in reader]
            missed = present - set(seen)                          # all still kept: keep is 50
            self.assertEqual((len(seen) - len(set(seen)), len(missed)), (0, 0),
                             f"across a rotation, {len(seen) - len(set(seen))} record(s) were read twice and "
                             f"{len(missed)} of the {len(present)} records present were missed")


class ReviewerCoverageTests(AuditTestCase):
    """The testing reviewer's additions for D3, D4, D9 and D15 cases the PR's
    tests don't reach: the decided action list, successful config saves and
    password change, gold-standard save/download, import and tune records, an
    invalid key and the not-recorded routes, and the other formula prefixes."""

    def setUp(self):
        super().setUp()
        self.setup_roles()

    def test_the_action_list_is_the_decided_one(self):
        self.assertEqual(set(audit.ACTIONS.values()), {
            "auth.login", "auth.logout", "auth.password", "query", "collection.create", "collection.delete",
            "ingest", "ingest.config", "ingest.held.release", "ingest.held.discard", "retrieval.config", "export", "import", "tune.rechunk", "tune.reembed",
            "tune.reindex", "goldstandard.save", "goldstandard.download", "admin.user.create",
            "admin.user.reset-password", "admin.user.set-role", "admin.user.disable", "admin.user.enable",
            "admin.principal.create", "admin.principal.set-role", "admin.principal.disable",
            "admin.principal.enable", "admin.key.issue", "admin.key.revoke", "audit.view", "audit.download",
            # Document preparation (#638).
            "prepare.upload", "prepare.start", "prepare.cancel", "prepare.import", "prepare.download",
            "prepare.delete",
            # Downloading an export package (#677).
            "package.download",
            # Two-step verification (#607).
            "auth.mfa", "auth.mfa.enroll", "auth.mfa.recovery-codes", "auth.mfa.disable", "admin.user.reset-mfa",
            "admin.mfa.policy",
            # Per-collection access (#606); its refusals elsewhere are written directly.
            "collection.access",
            # Groups for collection access (#784).
            "admin.group.create", "admin.group.rename", "admin.group.members", "admin.group.delete",
            # A collection's answer settings (#1106).
            "answer.config",
            # Anonymous questions (#1109): which collection is open to them.
            "anonymous-qa.settings",
            # Guardrail block counts (#1115).
            "audit.blocks"})
        # Not recorded (D3): other GETs, job polling, gold-standard generate/edit/regenerate.
        # A preparation job's cancel is an action, not polling (#638).
        for method, path in audit.ACTIONS:
            self.assertFalse(method == "GET" and path not in (
                "/goldstandard/download/{filename}", "/audit", "/audit.csv", "/audit/guardrail-blocks",
                "/prepare/documents/{document_id}/raw", "/prepare/documents/{document_id}/prepared",
                "/packages/{filename}"), path)
            if path != "/prepare/job/{job_id}/cancel":
                self.assertNotIn("/job/", path)
            self.assertFalse(path.startswith("/goldstandard/") and path not in (
                "/goldstandard/save", "/goldstandard/download/{filename}"), path)

    def test_successful_config_saves_and_password_change(self):
        # The settings routes answer 404 for a collection that doesn't exist (#606).
        with patch("services.ingest_config.save", lambda cfg: cfg), \
                patch("services.retrieval_config.save", lambda cfg: cfg), \
                patch("services.answer_config.save", lambda cfg: cfg), \
                patch("services.weaviate_client.collection_exists", AsyncMock(return_value=True)):
            self.assertEqual(self.client.post("/ingest/config", headers=self.session("dev"),
                                              json={"collection": "Docs"}).status_code, 201)
            self.assertEqual(self.client.post("/retrieval/config", headers=self.session("dev"),
                                              json={"collection": "Docs"}).status_code, 201)
            self.assertEqual(self.client.post("/answer/config", headers=self.session("dev"),
                                              json={"collection": "Docs"}).status_code, 201)
        for action in ("ingest.config", "retrieval.config", "answer.config"):
            record = self.last(action)
            self.assertEqual((record["actor"], record["role"], record["collection"], record["result"],
                              record["status_code"]), ("dev", "developer", "Docs", "success", 201))
        new = "a-brand-new-password-42"
        answer = self.client.post("/auth/password", headers=self.session("user"),
                                  json={"current_password": self.passwords["end_user"], "new_password": new})
        self.assertEqual(answer.status_code, 200, answer.text)
        record = self.last("auth.password")
        self.assertEqual((record["actor"], record["result"]), ("user", "success"))
        for secret in (self.passwords["end_user"], new):
            self.assertNotIn(secret, self.raw())

    def test_goldstandard_save_and_download_are_recorded(self):
        self.client.post("/goldstandard/save", headers=self.session("dev"),
                         json={"session_id": "nosuchsession", "filename": "gold.json"})
        saved = self.last("goldstandard.save")
        self.assertEqual((saved["actor"], saved["result"], saved["details"]["session_id"], saved["details"]["file"]),
                         ("dev", "refused", "nosuchsession", "gold.json"))
        self.client.get("/goldstandard/download/nosuch.json", headers=self.session("dev"))
        got = self.last("goldstandard.download")
        self.assertEqual((got["actor"], got["result"], got["details"]["file"]), ("dev", "refused", "nosuch.json"))

    def test_import_and_tune_requests_carry_their_parameters(self):
        self.client.post("/import", headers=self.session("eng"),
                         json={"filename": "pkg.tar.gz.age", "on_conflict": "rename"})
        imported = self.last("import")
        self.assertEqual((imported["result"], imported["details"]["package"], imported["details"]["encrypted"]),
                         ("refused", "pkg.tar.gz.age", False))
        with patch("services.weaviate_client.collection_exists", AsyncMock(return_value=False)):
            self.client.post("/tune/rechunk", headers=self.session("eng"), json={"collection": "Docs"})
        tuned = self.last("tune.rechunk")
        self.assertEqual((tuned["collection"], tuned["details"]["operation"], tuned["result"]),
                         ("Docs", "rechunk", "refused"))

    def test_invalid_key_and_unaudited_routes_write_nothing(self):
        count = len(self.records())
        self.client.get("/audit", headers={"Authorization": "Bearer rag_nosuchkey_nosuchsecret"})   # 401 KEY_INVALID
        self.client.get("/ingest/job/nosuchjob", headers=self.session("dev"))                   # job polling
        with patch("services.weaviate_client.collection_exists", AsyncMock(return_value=False)):
            self.client.post("/goldstandard/generate", headers=self.session("dev"), json={"collection": "Docs"})
        self.assertEqual([r["action"] for r in self.records()[count:]], [])

    def test_every_formula_prefix_is_escaped_and_csv_spans_rotated_files(self):
        with patch.object(settings, "audit_log_max_bytes", 4096):
            for prefix in ("=", "+", "-", "@"):
                audit.record("auth.login", result="refused", target=prefix + "cmd", status_code=401)
            for n in range(60):
                audit.record("query", result="success", details={"n": n, "pad": "x" * 100})
        self.assertTrue((self.audit_dir / "audit.jsonl.1").exists())
        rows = list(csv.reader(io.StringIO(self.client.get("/audit.csv", headers=self.session("eng")).text)))
        targets = [dict(zip(rows[0], row))["target"] for row in rows[1:]]
        self.assertEqual(sorted(t for t in targets if t), ["'+cmd", "'-cmd", "'=cmd", "'@cmd"])
        self.assertEqual(sum(1 for row in rows[1:] if dict(zip(rows[0], row))["action"] == "query"), 60)


class EvaluationFixTests(AuditTestCase):
    """The PR #570 evaluation's Lows: a tab or carriage return also leads a
    formula in a spreadsheet, so those cells are escaped too."""

    def test_tab_and_carriage_return_are_escaped(self):
        self.make("eng", "engineer")
        for prefix in ("\t", "\r"):
            audit.record("auth.login", result="refused", target=prefix + "=cmd", status_code=401)
        rows = list(csv.reader(io.StringIO(self.client.get("/audit.csv?action=auth.login",
                                                           headers=self.session("eng")).text)))
        targets = sorted(dict(zip(rows[0], row))["target"] for row in rows[1:])
        self.assertEqual(targets, ["'\t=cmd", "'\r=cmd"])
        self.assertEqual(audit._cell("plain"), "plain")
        self.assertEqual(audit._cell(" =cmd"), " =cmd")


class ReviewerConcurrencyTests(AuditTestCase):
    """The testing reviewer's checks on 46f9280's read fix under real
    concurrency: reads, pages and CSV downloads that run while threads and a
    second process append and rotate. Each runs several rounds
    (RAG_AUDIT_ROUNDS, default 3), since a race shows only some of the time."""

    ROUNDS = int(os.environ.get("RAG_AUDIT_ROUNDS", "3"))
    MAX, KEEP = 4096, 1000                            # rotate every ~20 records; delete nothing

    def writers(self, records_per_thread=150, threads=4, child_records=150, hold=None):
        """Start 4 threads and a second process appending padded, numbered
        records; returns a function that waits for them all. `hold`, when
        given, is called by each thread once, after half its records (#790)."""
        script = ("import sys; sys.path.insert(0, sys.argv[1]);"
                  "from services import audit\n"
                  f"for n in range({child_records}): audit.record('query', result='success',"
                  " details={'t': 'p', 'n': n, 'pad': 'q' * 150})")
        env = {**os.environ, "AUDIT_DIR": str(self.audit_dir), "AUTH_DIR": str(self.root / "auth"),
               "AUDIT_LOG_MAX_BYTES": str(self.MAX), "AUDIT_LOG_KEEP": str(self.KEEP)}
        child = subprocess.Popen([sys.executable, "-c", script, API_DIR], env=env, cwd=API_DIR)

        def write(t):
            for n in range(records_per_thread):
                if hold and n == records_per_thread // 2:
                    hold()
                audit.record("query", result="success", details={"t": t, "n": n, "pad": "w" * 150})

        pool = [threading.Thread(target=write, args=(t,)) for t in range(threads)]
        for thread in pool:
            thread.start()

        def wait():
            for thread in pool:
                thread.join()
            self.assertEqual(child.wait(timeout=180), 0)
        return wait

    def settings_patch(self):
        return patch.multiple(settings, audit_log_max_bytes=self.MAX, audit_log_keep=self.KEEP)

    def seed(self):
        # Enough rotated files before the race starts that every read spans several.
        for n in range(60):
            audit.record("query", result="success", details={"t": "seed", "n": n, "pad": "s" * 150})

    def test_full_reads_while_writers_rotate_are_whole_prefixes(self):
        # A read holds every record up to some point, each once, newest first:
        # exactly the oldest-first prefix of the final log, reversed.
        partial = 0                                   # reads, other than the held one, made while the writers ran
        THREADS = 4
        for round_ in range(self.ROUNDS):
            with self.subTest(round=round_), self.settings_patch():
                for path in self.audit_dir.glob("audit.jsonl*"):
                    path.unlink()
                self.seed()
                reads, done = [], threading.Event()
                arrived, count = threading.Lock(), [0]
                all_held, released = threading.Event(), threading.Event()
                held_read, stuck = [], []

                def hold():
                    # Each thread stops after half its records until the reader has finished a
                    # read it started while all four were stopped (#790): that read can't hold
                    # the threads' second halves, so every round has a partial read.
                    with arrived:
                        count[0] += 1
                        if count[0] == THREADS:
                            all_held.set()
                    if not released.wait(timeout=60):
                        stuck.append(True)

                def reader():
                    while not done.is_set() or len(reads) < 3:
                        held = all_held.is_set() and not released.is_set()
                        reads.append([item["id"] for item in audit.newest_first()])
                        if held and not released.is_set():
                            held_read.append(reads[-1])
                            released.set()

                watcher = threading.Thread(target=reader)
                wait = self.writers(threads=THREADS, hold=hold)
                watcher.start()
                wait()
                done.set()
                watcher.join()
                final = [r["id"] for r in self.records()]                 # oldest first
                self.assertFalse(stuck, "the reader didn't finish a read while the writer threads were held")
                self.assertEqual(len(held_read), 1)
                self.assertLess(len(held_read[0]), len(final),
                                "the read made while the writer threads were held isn't partial")
                self.assertEqual(len(final), 60 + 4 * 150 + 150)
                self.assertEqual(len(set(final)), len(final))
                self.assertGreater(len(list(self.audit_dir.glob("audit.jsonl.*"))), 20)   # it rotated a lot
                partial += sum(1 for ids in reads if len(ids) < len(final) and ids is not held_read[0])
                for n, ids in enumerate(reads):
                    self.assertEqual(list(reversed(ids)), final[:len(ids)],
                                     f"read {n} of {len(reads)} ({len(ids)} records) isn't a whole prefix: "
                                     f"{len(ids) - len(set(ids))} duplicate(s)")
        self.assertGreater(partial, 0, "no read other than the held one overlapped the writers, "
                                       "so the race wasn't exercised")

    def test_paging_with_the_cursor_while_writers_rotate(self):
        # Paging back from the first page with `before` while records are added
        # and files rotate returns every older query record exactly once.
        self.make("eng", "engineer")
        headers = self.session("eng")
        for round_ in range(self.ROUNDS):
            with self.subTest(round=round_), self.settings_patch():
                for path in self.audit_dir.glob("audit.jsonl*"):
                    path.unlink()
                self.seed()
                wait = self.writers()
                pages, before = [], None
                while True:
                    query = "/audit?action=query&limit=17" + (f"&before={before}" if before else "")
                    answer = self.client.get(query, headers=headers)
                    self.assertEqual(answer.status_code, 200, answer.text)
                    body = answer.json()
                    pages += [r["id"] for r in body["records"]]
                    before = body["next_before"]
                    if before is None:
                        break
                wait()
                self.assertEqual(len(pages), len(set(pages)), "a record appeared on two pages")
                self.assertEqual(pages, sorted(pages, reverse=True))
                everything = [r["id"] for r in self.records() if r["action"] == "query"]
                self.assertEqual(sorted(pages), [i for i in everything if i <= pages[0]],
                                 "paging missed a record older than the first page")

    def test_csv_while_writers_rotate_has_each_record_once(self):
        # The CSV has no id column: each writer's numbered records must appear
        # once each, as an unbroken run from its first record.
        self.make("eng", "engineer")
        headers = self.session("eng")
        for round_ in range(self.ROUNDS):
            with self.subTest(round=round_), self.settings_patch():
                for path in self.audit_dir.glob("audit.jsonl*"):
                    path.unlink()
                self.seed()
                wait = self.writers()
                downloads = []
                for _ in range(3):
                    answer = self.client.get("/audit.csv?action=query", headers=headers)
                    self.assertEqual(answer.status_code, 200)
                    downloads.append(list(csv.DictReader(io.StringIO(answer.text))))
                wait()
                for n, rows in enumerate(downloads):
                    keys = [(d["t"], d["n"]) for d in (json.loads(row["details"]) for row in rows)]
                    self.assertEqual(len(keys), len(set(keys)), f"download {n}: a record appears twice")
                    by_writer = {}
                    for t, k in keys:
                        by_writer.setdefault(t, []).append(k)
                    self.assertEqual(sorted(by_writer["seed"]), list(range(60)), f"download {n} lost a seed record")
                    for t, ks in by_writer.items():
                        self.assertEqual(sorted(ks), list(range(len(ks))), f"download {n}: writer {t} has a gap")

    def test_the_rotation_read_test_holds_repeatedly(self):
        # The earlier evaluation's rotation-read test, ten more times.
        for round_ in range(10):
            with self.subTest(round=round_):
                for path in self.audit_dir.glob("audit.jsonl*"):
                    path.unlink()
                ReviewerEdgeTests.test_a_read_that_spans_a_rotation_has_no_duplicates(self)


class LoginCoalescingTests(AuditTestCase):
    """#577: repeated failed logins for one key (typed username lowercased,
    address, status) within 60 seconds are one record at once and one count
    record when the window closes."""

    def setUp(self):
        super().setUp()
        self.setup_roles()
        self.now = 1000.0
        clock = patch.object(audit, "_clock", lambda: self.now)
        clock.start()
        self.addCleanup(clock.stop)

    def failed_login(self, username, ip="10.0.0.5"):
        return self.client.post("/auth/login", json={"username": username, "password": "wrong-password-1"},
                                headers={"X-Real-IP": ip})

    def logins(self):
        return [r for r in self.records() if r["action"] == "auth.login"]

    def test_a_lone_failure_is_written_at_once_as_before(self):
        self.assertEqual(self.failed_login("Nobody").status_code, 401)
        (item,) = self.logins()
        self.assertEqual((item["target"], item["status_code"], item["client_ip"], item["details"]),
                         ("Nobody", 401, "10.0.0.5", {"code": "LOGIN_FAILED"}))
        self.now += 61
        audit.flush_logins(due_only=True)
        self.assertEqual(len(self.logins()), 1, "a window with nothing counted writes nothing")
        self.assertEqual(audit._logins, {})

    def test_repeats_are_counted_and_written_once_the_window_closes(self):
        self.failed_login("Nobody")
        for name in ("nobody", "NOBODY", "Nobody"):           # case doesn't matter
            self.now += 10
            self.assertEqual(self.failed_login(name).status_code, 401)
        self.assertEqual(len(self.logins()), 1, "repeats inside the window wrote records")
        self.now += 25                                        # 55 s: still open
        audit.flush_logins(due_only=True)
        self.assertEqual(len(self.logins()), 1)
        self.now += 5                                         # 60 s: closed
        audit.flush_logins(due_only=True)
        first, counted = self.logins()
        self.assertEqual((counted["actor"], counted["actor_kind"], counted["target"], counted["result"],
                          counted["status_code"], counted["client_ip"]),
                         (None, "anonymous", "Nobody", "refused", 401, "10.0.0.5"))
        self.assertEqual(set(counted["details"]), {"code", "count", "last_attempt"})
        self.assertEqual((counted["details"]["code"], counted["details"]["count"]), ("LOGIN_FAILED", 3))
        self.assertRegex(counted["details"]["last_attempt"], TIME)
        self.assertGreater(counted["id"], first["id"])

    def test_a_failure_after_the_window_follows_its_count(self):
        self.failed_login("Nobody")
        self.now += 5
        self.failed_login("Nobody")
        self.now += 60
        self.failed_login("Nobody")                           # the closed window's count goes first
        items = self.logins()
        self.assertEqual([r["details"].get("count") for r in items], [None, 1, None])
        self.assertEqual(len(audit._logins), 1)

    def test_address_and_status_are_part_of_the_key(self):
        self.failed_login("Nobody", ip="10.0.0.5")
        self.failed_login("Nobody", ip="10.0.0.6")
        self.assertEqual([r["client_ip"] for r in self.logins()], ["10.0.0.5", "10.0.0.6"])
        for _ in range(5):                                    # the 5th failure from .5 locks; 4 counted
            self.failed_login("user", ip="10.0.0.7")
        self.assertEqual(self.failed_login("user", ip="10.0.0.7").status_code, 429)
        self.assertEqual([r["status_code"] for r in self.logins() if r["target"] == "user"], [401, 429])
        self.assertEqual(self.failed_login("user", ip="10.0.0.7").status_code, 429)   # counted in the 429 window
        audit.flush_logins()                                  # shutdown: open counts too
        counts = {(r["target"], r["client_ip"], r["status_code"]): r["details"]["count"]
                  for r in self.logins() if "count" in r["details"]}
        self.assertEqual(counts, {("user", "10.0.0.7", 401): 4, ("user", "10.0.0.7", 429): 1})
        self.assertEqual(audit._logins, {})

    def test_past_the_cap_failures_are_written_one_by_one(self):
        with patch.object(audit, "LOGIN_WINDOWS_MAX", 2):
            for name in ("a1", "a2", "a3", "a3", "a1"):
                self.failed_login(name)
        self.assertEqual([r["target"] for r in self.logins()], ["a1", "a2", "a3", "a3"])
        self.assertEqual(sorted(k[0] for k in audit._logins), ["a1", "a2"])

    def test_successful_logins_and_other_records_are_never_coalesced(self):
        for _ in range(3):
            self.client.post("/auth/login", json={"username": "dev", "password": self.passwords["developer"]})
        self.assertEqual([r["result"] for r in self.logins()], ["success"] * 3)
        self.assertEqual(audit._logins, {})

    def test_a_write_failure_never_changes_the_answer(self):
        with patch.object(audit, "record", side_effect=RuntimeError("boom")), \
                self.assertLogs("audit", level="ERROR"):
            self.assertEqual(self.failed_login("Nobody").status_code, 401)

    def test_a_lost_first_record_opens_no_window(self):
        # #591: a first record that wasn't written opens no window, so the
        # next failure is written instead of counted.
        real, lost = audit._append, []

        def append(fields):
            if fields["action"] == "auth.login" and not lost:
                lost.append(fields)
                raise OSError("disk full")
            return real(fields)

        with patch.object(audit, "_append", side_effect=append), self.assertLogs("audit", level="ERROR"):
            self.assertEqual(self.failed_login("Nobody").status_code, 401)
        self.assertEqual(len(lost), 1)
        self.assertEqual(audit._logins, {})
        self.assertEqual(self.failed_login("Nobody").status_code, 401)
        self.assertEqual([(r["target"], r["details"]) for r in self.logins()], [("Nobody", {"code": "LOGIN_FAILED"})])
        self.assertEqual(len(audit._logins), 1)

    def test_the_api_writes_closed_windows_and_its_shutdown_the_open_ones(self):
        # The real lifespan, in another process (as test_jobstore's lifespan
        # test): its background task writes a closed window's count; its
        # shutdown writes the still open one's.
        script = """
import asyncio, sys
from unittest.mock import AsyncMock, patch
sys.path.insert(0, sys.argv[1])
from main import app, lifespan
from services import audit, importer, packager, weaviate_client as wc
audit.LOGIN_WINDOW_S = 1
def fail(name):
    audit._login_failure({"action": "auth.login", "result": "refused", "status_code": 401, "collection": None,
                          "target": name, "details": {"code": "LOGIN_FAILED"}, "actor": None,
                          "actor_kind": "anonymous", "role": None, "key_id": None, "client_ip": "10.0.0.9"})
async def run():
    with patch.object(wc, 'sweep_staging', new=AsyncMock(return_value=[])), \\
         patch.object(importer, 'sweep_interrupted_imports', return_value=[]), \\
         patch.object(importer, 'sweep_stale_workdirs', return_value=[]), \\
         patch.object(packager, 'sweep_build_leftovers', return_value=[]), \\
         patch.object(wc, 'close_client'):
        async with lifespan(app):
            for _ in range(3):
                fail("closed")
            await asyncio.sleep(3)
            audit.LOGIN_WINDOW_S = 600
            for _ in range(2):
                fail("open")
asyncio.run(run())
"""
        env = {**os.environ, "AUDIT_DIR": str(self.audit_dir), "AUTH_DIR": str(self.root / "auth"),
               "UPLOAD_DIR": str(self.root / "uploads"), "EXPORTS_DIR": str(self.root / "exports")}
        result = subprocess.run([sys.executable, "-c", script, API_DIR], capture_output=True, text=True,
                                timeout=120, cwd=API_DIR, env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        found = [(r["target"], r["details"].get("count")) for r in self.logins()]
        self.assertEqual(found, [("closed", None), ("closed", 2), ("open", None), ("open", 1)])


class IdOrderTests(AuditTestCase):
    """#577 item 3: a new id is above the last one in the log, even from a
    process with no memory of it and a clock that stepped back."""

    def test_a_clock_step_back_across_processes_keeps_id_order(self):
        audit.record("query", result="success", details={"n": 1})
        later = int(self.records()[-1]["id"][:19])
        with patch.object(audit, "_last_ns", 0), \
                patch.object(audit.time, "time_ns", return_value=later - 3600 * 10**9):
            audit.record("query", result="success", details={"n": 2})
        first, second = self.records()
        self.assertGreater(second["id"], first["id"])
        self.assertGreaterEqual(second["time"], first["time"])
        newest = list(audit.matching({"from": audit.parse_time(first["time"])}))
        self.assertEqual([r["details"]["n"] for r in newest], [2, 1])
        self.assertEqual([r["details"]["n"] for r in audit.matching({}, before=second["id"])], [1])

    def test_a_torn_last_line_and_a_fresh_rotation_are_read_past(self):
        audit.record("query", result="success", details={"pad": "x" * 9000})   # longer than one read
        last = int(self.records()[-1]["id"][:19])
        with open(self.audit_dir / "audit.jsonl", "ab") as handle:
            handle.write(b'{"torn":')
        self.assertEqual(audit._last_logged_ns(self.audit_dir), last)
        os.replace(self.audit_dir / "audit.jsonl", self.audit_dir / "audit.jsonl.1")
        (self.audit_dir / "audit.jsonl").write_bytes(b"")
        self.assertEqual(audit._last_logged_ns(self.audit_dir), last)
        self.assertEqual(audit._last_logged_ns(self.root / "nothing"), 0)


class GuardrailEventTests(AuditTestCase):
    """Guardrail events (#1115): one line per decision in a UTC day file."""

    def scope(self, method="POST", path="/query", principal=None, ip="10.0.0.2"):
        return SimpleNamespace(scope={"method": method, "path": path, "state": {"auth": principal},
                                      "client": (ip, 5000), "headers": []})

    def events(self):
        lines = []
        for path in sorted(self.audit_dir.glob("guardrail-*.jsonl")):
            lines += [json.loads(line) for line in path.read_text().splitlines()]
        return lines

    def test_shape_key_order_and_file(self):
        user = SimpleNamespace(username="eng", kind="user", role="engineer", key_id=None)
        self.assertTrue(audit.guardrail("question_gate", "block", "Out_Of_Scope ", question="Hi",
                                        collection="Docs", target="notes.txt", request=self.scope(principal=user)))
        (item,) = self.events()
        self.assertEqual(list(item), list(audit.GUARDRAIL_KEYS))
        self.assertRegex(item["id"], ID)
        self.assertRegex(item["time"], TIME)
        self.assertEqual({k: item[k] for k in audit.GUARDRAIL_KEYS[2:]}, {
            "gate": "question_gate", "decision": "block", "reason": "out_of_scope", "collection": "Docs",
            "target": "notes.txt", "actor": "eng", "actor_kind": "user", "role": "engineer", "key_id": None,
            "client_ip": "10.0.0.2", "anonymous": False, "question": "Hi", "question_truncated": False})
        (path,) = self.audit_dir.glob("guardrail-*.jsonl")
        self.assertEqual(path.name, f"guardrail-{item['time'][:10]}.jsonl")
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.audit_dir.stat().st_mode), 0o700)
        # audit.jsonl and GET /audit never hold guardrail events.
        self.assertFalse((self.audit_dir / "audit.jsonl").exists())
        self.assertEqual(self.records(), [])
        self.assertNotIn(path, audit._files())

    def test_day_file_is_the_utc_date_of_the_time(self):
        ns = int(datetime(2026, 12, 31, 23, 59, 59, 999000, tzinfo=timezone.utc).timestamp() * 1e9)
        # _last_ns is process-wide and earlier tests leave it at the real time (#1267).
        with patch.object(audit, "_last_ns", 0):
            with patch.object(audit.time, "time_ns", return_value=ns):
                audit.guardrail("input_filter", "pass", "ok")
            self.assertEqual([p.name for p in self.audit_dir.glob("guardrail-*")], ["guardrail-2026-12-31.jsonl"])
            with patch.object(audit.time, "time_ns", return_value=ns + 2_000_000):
                audit.guardrail("input_filter", "pass", "ok")
            self.assertEqual(sorted(p.name for p in self.audit_dir.glob("guardrail-*")),
                             ["guardrail-2026-12-31.jsonl", "guardrail-2027-01-01.jsonl"])

    def test_question_at_the_limit_is_not_cut(self):
        # Reviewer (#1115): the boundary of GUARDRAIL_QUESTION_MAX, and the
        # scrubbed length (not the original) is what is cut.
        audit.guardrail("question_gate", "pass", "ok", question="q" * audit.GUARDRAIL_QUESTION_MAX)
        item = self.events()[-1]
        self.assertEqual((len(item["question"]), item["question_truncated"]), (audit.GUARDRAIL_QUESTION_MAX, False))
        email = "jo@example.com"
        audit.guardrail("question_gate", "pass", "ok",
                        question="q" * (audit.GUARDRAIL_QUESTION_MAX - len(" [EMAIL]")) + " " + email)
        item = self.events()[-1]
        self.assertFalse(item["question_truncated"])
        self.assertTrue(item["question"].endswith("[EMAIL]"))

    def test_question_is_scrubbed_then_cut(self):
        audit.guardrail("question_gate", "pass", "ok", question="Mail jo@example.com or call 410-555-0123")
        self.assertEqual(self.events()[-1]["question"], "Mail [EMAIL] or call [PHONE]")
        long = "x" * (audit.GUARDRAIL_QUESTION_MAX - 3) + " jo@example.com tail"
        audit.guardrail("question_gate", "pass", "ok", question=long)
        item = self.events()[-1]
        self.assertEqual(len(item["question"]), audit.GUARDRAIL_QUESTION_MAX)
        self.assertTrue(item["question_truncated"])
        self.assertNotIn("@", item["question"])
        self.assertTrue(item["question"].endswith(" [E"))
        audit.guardrail("ingest_scan", "block", "pii", target="call 410-555-0123.pdf" + "y" * 400)
        item = self.events()[-1]
        self.assertTrue(item["target"].startswith("call [PHONE].pdf"))
        self.assertEqual(len(item["target"]), audit.GUARDRAIL_TARGET_MAX)
        self.assertIsNone(item["question"])

    def test_bad_gate_or_decision_raises(self):
        for gate, decision in (("lookup", "pass"), ("question_gate", "allow"), ("", "block")):
            with self.subTest(gate=gate, decision=decision), self.assertRaises(ValueError):
                audit.guardrail(gate, decision, "x")
        self.assertEqual(self.events(), [])

    def test_free_text_reason_is_unrecognized(self):
        for reason in ("The model said: patient John has cancer", "", "-lead", "a" * 65, None, 7):
            with self.subTest(reason=reason):
                audit.guardrail("output_filter", "block", reason)
                self.assertEqual(self.events()[-1]["reason"], "unrecognized")
        audit.guardrail("output_filter", "block", "pii:email")
        self.assertEqual(self.events()[-1]["reason"], "pii:email")

    def test_anonymous_events_keep_only_the_decision(self):
        user = SimpleNamespace(username="eng", kind="user", role="engineer", key_id="k1")
        audit.guardrail("question_gate", "block", "off_topic", question="my SSN is 123-45-6789", collection="Pub",
                        target="t", request=self.scope(principal=user), anonymous=True)
        audit.guardrail("retrieval_gate", "pass", "ok", question="hello", collection="Pub", target="t",
                        request=self.scope("POST", "/anonymous-qa/query"))
        for item in self.events():
            with self.subTest(gate=item["gate"]):
                self.assertTrue(item["anonymous"])
                self.assertEqual(item["collection"], "Pub")
                for key in ("actor", "actor_kind", "role", "key_id", "client_ip", "question",
                            "question_truncated", "target"):
                    self.assertIsNone(item[key], key)
        self.assertNotIn("10.0.0.2", "".join(p.read_text() for p in self.audit_dir.glob("guardrail-*")))

    def test_actor_from_the_audited_request_in_progress(self):
        self.setup_roles()

        async def gate(*_args, **_kwargs):
            audit.guardrail("question_gate", "block", "off_topic", question="What now?")
            return False

        with patch("services.weaviate_client.collection_exists", gate):
            self.client.post("/query", headers={**self.session("user"), "X-Real-IP": "192.168.1.9"},
                             json={"question": "What now?", "collection": "Docs"})
        (item,) = self.events()
        self.assertEqual((item["actor"], item["actor_kind"], item["role"], item["client_ip"], item["question"]),
                         ("user", "user", "end_user", "192.168.1.9", "What now?"))

    def test_ids_follow_audit_jsonl(self):
        audit.record("query", result="success")
        audit.guardrail("input_filter", "pass", "ok")
        audit.record("query", result="success")
        ids = [self.records()[0]["id"], self.events()[0]["id"], self.records()[1]["id"]]
        self.assertEqual(ids, sorted(ids))
        self.assertEqual(len(set(ids)), 3)

    def test_torn_last_line_starts_a_new_line(self):
        audit.guardrail("input_filter", "pass", "ok")
        (path,) = self.audit_dir.glob("guardrail-*.jsonl")
        with open(path, "a") as handle:
            handle.write('{"id":"torn')
        audit.guardrail("input_filter", "block", "x")
        lines = path.read_text().splitlines()
        self.assertEqual((len(lines), json.loads(lines[-1])["decision"]), (3, "block"))

    def test_write_failure_is_counted_and_logged_never_raised(self):
        blocker = self.root / "file"
        blocker.write_text("not a folder")
        before = audit.failed_writes()
        with patch.object(settings, "audit_dir", str(blocker / "audit")), \
                self.assertLogs("audit", level="ERROR") as logs:
            self.assertFalse(audit.guardrail("grounding_check", "block", "x", question="secret question"))
        self.assertEqual(audit.failed_writes(), before + 1)
        self.assertIn("grounding_check", logs.output[0])
        self.assertNotIn("secret question", "".join(logs.output))


class GuardrailRetentionTests(AuditTestCase):
    """Day files older than GUARDRAIL_LOG_RETENTION_DAYS are deleted (#1115)."""

    def test_keeps_the_last_n_days_and_records_the_deletion(self):
        self.audit_dir.mkdir(mode=0o700)
        days = ["2026-11-30", "2026-12-01", "2026-12-02", "2026-12-31", "2027-01-05"]
        for day in days:
            (self.audit_dir / f"guardrail-{day}.jsonl").write_text("{}\n")
        others = ["audit.jsonl", "audit.jsonl.1", "guardrail-2026-02-30.jsonl", "guardrail-2026-11-01.jsonl.bak",
                  "guardrail-2026-1-01.jsonl", "notes.txt"]
        for name in others:
            (self.audit_dir / name).write_text("")
        with patch.object(settings, "guardrail_log_retention_days", 30):
            deleted = audit.sweep_guardrail_files(today=date(2026, 12, 31))
        self.assertEqual(deleted, ["guardrail-2026-11-30.jsonl", "guardrail-2026-12-01.jsonl"])
        left = sorted(p.name for p in self.audit_dir.iterdir())
        self.assertEqual(left, sorted([".lock", "guardrail-2026-12-02.jsonl", "guardrail-2026-12-31.jsonl",
                                       "guardrail-2027-01-05.jsonl", *others]))
        record = self.last("guardrail.expire")
        self.assertEqual((record["actor"], record["actor_kind"], record["result"], record["details"]),
                         ("system", "system", "success", {"files": deleted, "retention_days": 30}))
        # Nothing more to delete: no second record.
        with patch.object(settings, "guardrail_log_retention_days", 30):
            self.assertEqual(audit.sweep_guardrail_files(today=date(2026, 12, 31)), [])
        self.assertEqual(sum(r["action"] == "guardrail.expire" for r in self.records()), 1)

    def test_one_day_keeps_only_today(self):
        self.audit_dir.mkdir(mode=0o700)
        for day in ("2026-12-30", "2026-12-31"):
            (self.audit_dir / f"guardrail-{day}.jsonl").write_text("")
        with patch.object(settings, "guardrail_log_retention_days", 1):
            self.assertEqual(audit.sweep_guardrail_files(today=date(2026, 12, 31)), ["guardrail-2026-12-30.jsonl"])

    def test_missing_folder_deletes_nothing(self):
        self.assertEqual(audit.sweep_guardrail_files(), [])
        self.assertFalse(self.audit_dir.exists())

    def test_setting_range(self):
        self.assertEqual(config.Settings().guardrail_log_retention_days, 30)
        for value in (0, 3651, -1):
            with self.subTest(value=value), self.assertRaises(ValidationError) as caught:
                config.Settings(guardrail_log_retention_days=value)
            self.assertIn("GUARDRAIL_LOG_RETENTION_DAYS must be 1 to 3650", str(caught.exception))
        self.assertEqual(config.Settings(guardrail_log_retention_days=3650).guardrail_log_retention_days, 3650)

    def test_compose_and_start_wiring(self):
        root = Path(API_DIR).parent
        self.assertIn('GUARDRAIL_LOG_RETENTION_DAYS: "30"', (root / "docker-compose.yml").read_text())
        main = (root / "api" / "main.py").read_text()
        self.assertIn('"guardrail_retention_days": settings.guardrail_log_retention_days', main)
        self.assertIn("asyncio.create_task(audit.guardrail_sweeper())", main)
        self.assertIn("guardrail_sweeper.cancel()", main)

    def test_the_api_sweeps_at_start(self):
        # Reviewer (#1115): the real lifespan, in another process, with
        # GUARDRAIL_LOG_RETENTION_DAYS from the environment: its start record
        # names the retention, and its sweep deletes an expired day file at once.
        self.audit_dir.mkdir(mode=0o700)
        today = datetime.now(timezone.utc).date()
        old = self.audit_dir / "guardrail-2000-01-01.jsonl"
        kept = self.audit_dir / f"guardrail-{today.isoformat()}.jsonl"
        old.write_text("{}\n")
        kept.write_text("{}\n")
        script = """
import asyncio, sys
from unittest.mock import AsyncMock, patch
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
            await asyncio.sleep(2)
asyncio.run(run())
"""
        env = {**os.environ, "AUDIT_DIR": str(self.audit_dir), "AUTH_DIR": str(self.root / "auth"),
               "UPLOAD_DIR": str(self.root / "uploads"), "EXPORTS_DIR": str(self.root / "exports"),
               "GUARDRAIL_LOG_RETENTION_DAYS": "7"}
        result = subprocess.run([sys.executable, "-c", script, API_DIR], capture_output=True, text=True,
                                timeout=120, cwd=API_DIR, env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(old.exists())
        self.assertTrue(kept.exists())
        self.assertEqual(self.last("system.start")["details"]["guardrail_retention_days"], 7)
        self.assertEqual(self.last("guardrail.expire")["details"],
                         {"files": ["guardrail-2000-01-01.jsonl"], "retention_days": 7})

    def test_sweeper_carries_on_after_a_failed_sweep(self):
        # Reviewer (#1115): a sweep that raises is logged, and the next hour's runs.
        import asyncio
        calls, sleeps = [], []

        def sweep():
            calls.append(1)
            if len(calls) == 1:
                raise OSError("disk gone")
            return []

        async def sleep(seconds):
            sleeps.append(seconds)
            if len(sleeps) == 2:
                raise asyncio.CancelledError

        with patch.object(audit, "sweep_guardrail_files", sweep), patch.object(audit.asyncio, "sleep", sleep), \
                self.assertLogs("audit", level="ERROR") as logs:
            with self.assertRaises(asyncio.CancelledError):
                asyncio.run(audit.guardrail_sweeper())
        self.assertEqual((len(calls), sleeps), (2, [audit.GUARDRAIL_SWEEP_INTERVAL_S] * 2))
        self.assertIn("retention sweep failed", logs.output[0])


class GuardrailCountTests(AuditTestCase):
    """Blocks per UTC day and gate (#1115), and GET /audit/guardrail-blocks."""

    def write(self, day, *items, extra=b""):
        self.audit_dir.mkdir(mode=0o700, exist_ok=True)
        with open(self.audit_dir / f"guardrail-{day}.jsonl", "ab") as handle:
            for item in items:
                handle.write((json.dumps(item) + "\n").encode())
            handle.write(extra)

    def test_counts_per_day_and_gate(self):
        self.write("2026-12-30", {"gate": "question_gate", "decision": "block"},
                   {"gate": "question_gate", "decision": "block", "anonymous": True},
                   {"gate": "output_filter", "decision": "block"}, {"gate": "output_filter", "decision": "pass"},
                   {"gate": "lookup", "decision": "block"}, [1, 2], extra=b'not json\n{"gate":"inp')
        counts = audit.guardrail_block_counts(3, today=date(2026, 12, 31))
        self.assertEqual([c["date"] for c in counts], ["2026-12-29", "2026-12-30", "2026-12-31"])
        self.assertEqual([c["blocks"] for c in counts], [0, 3, 0])
        self.assertEqual(counts[1]["by_gate"], {**dict.fromkeys(audit.GATES, 0), "question_gate": 2,
                                                "output_filter": 1})
        self.assertEqual(counts[0]["by_gate"], dict.fromkeys(audit.GATES, 0))
        self.assertEqual(list(counts[0]["by_gate"]), list(audit.GATES))

    def test_written_events_are_counted(self):
        audit.guardrail("input_filter", "block", "x")
        audit.guardrail("input_filter", "block", "x", anonymous=True)
        audit.guardrail("input_filter", "pass", "x")
        (today,) = audit.guardrail_block_counts(1)
        self.assertEqual((today["blocks"], today["by_gate"]["input_filter"]), (2, 2))

    def get(self, path, user="eng"):
        return self.client.get(path, headers=self.session(user))

    def test_route(self):
        self.make("eng", "engineer")
        self.make("dev", "developer")
        audit.guardrail("question_gate", "block", "x")
        answer = self.get("/audit/guardrail-blocks")
        self.assertEqual(answer.status_code, 200)
        self.assertEqual(answer.headers["cache-control"], "no-store")
        body = answer.json()
        self.assertEqual((body["days"], body["retention_days"], len(body["counts"])), (30, 30, 30))
        self.assertEqual((body["counts"][-1]["blocks"], body["counts"][-1]["by_gate"]["question_gate"]), (1, 1))
        self.assertEqual(len(self.get("/audit/guardrail-blocks?days=1").json()["counts"]), 1)
        self.assertEqual(len(self.get("/audit/guardrail-blocks?days=90").json()["counts"]), 90)
        for query in ("days=0", "days=91", "days=x", "days=%C2%B2", "days=%D9%A3", "days=-1"):
            with self.subTest(query=query):
                answer = self.get("/audit/guardrail-blocks?" + query)
                self.assertEqual((answer.status_code, answer.json()["error"]["code"]), (422, "INVALID_PARAMETER"))
        record = self.last("audit.blocks")
        self.assertEqual((record["actor"], record["details"]), ("eng", {"days": "-1", "code": "INVALID_PARAMETER"}))
        self.assertEqual(self.get("/audit/guardrail-blocks", "dev").status_code, 403)
        # The blocks route never lists events: GET /audit shows only audit records.
        self.assertNotIn("question_gate", self.get("/audit").text)


class GuardrailBoundTests(AuditTestCase):
    """A day file grows to at most GUARDRAIL_LOG_MAX_BYTES_PER_DAY (#1110 review):
    past it, events are counted in memory, not written, with one WARNING a day."""

    def setUp(self):
        super().setUp()
        for target in (patch.object(audit, "_dropped", {}), patch.object(audit, "_dropped_warned", set()),
                       patch.object(settings, "guardrail_log_max_bytes_per_day", 65536)):
            target.start()
            self.addCleanup(target.stop)

    def fill(self, day, size):
        self.audit_dir.mkdir(mode=0o700, exist_ok=True)
        (self.audit_dir / f"guardrail-{day}.jsonl").write_bytes(b"{}\n" * (size // 3))

    def test_past_the_bound_events_are_counted_not_written(self):
        today = audit._utc_today().isoformat()
        self.fill(today, 65536 - 10)
        path = self.audit_dir / f"guardrail-{today}.jsonl"
        before = path.stat().st_size
        failed = audit._failed
        with self.assertLogs(audit._log.name, "WARNING") as logs:
            self.assertFalse(audit.guardrail("input_filter", "block", "x"))
            self.assertFalse(audit.guardrail("input_filter", "block", "x", anonymous=True))
            self.assertFalse(audit.guardrail("question_gate", "pass", "x"))
        self.assertEqual(path.stat().st_size, before)
        self.assertEqual(audit._failed, failed)
        self.assertEqual(len(logs.output), 1)                      # one WARNING a day
        self.assertIn("GUARDRAIL_LOG_MAX_BYTES_PER_DAY", logs.output[0])
        self.assertIn(path.name, logs.output[0])
        (counts,) = audit.guardrail_block_counts(1)
        self.assertEqual((counts["blocks"], counts["by_gate"]["input_filter"]), (2, 2))
        self.assertEqual(counts["by_gate"]["question_gate"], 0)    # a pass isn't a block

    def test_under_the_bound_events_are_written(self):
        self.assertTrue(audit.guardrail("input_filter", "block", "x"))
        (path,) = self.audit_dir.glob("guardrail-*.jsonl")
        self.assertLessEqual(path.stat().st_size, 65536)
        self.assertEqual(audit._dropped, {})

    def test_the_sweep_drops_old_counts(self):
        audit._dropped.update({("2026-11-30", "input_filter", "block"): 4,
                               ("2026-12-31", "input_filter", "block"): 2})
        audit._dropped_warned.update({"2026-11-30", "2026-12-31"})
        with patch.object(settings, "guardrail_log_retention_days", 30):
            audit.sweep_guardrail_files(today=date(2026, 12, 31))
        self.assertEqual(audit._dropped, {("2026-12-31", "input_filter", "block"): 2})
        self.assertEqual(audit._dropped_warned, {"2026-12-31"})

    def test_setting_range(self):
        self.assertEqual(config.Settings().guardrail_log_max_bytes_per_day, 52428800)
        for value in (65535, 10737418241, 0):
            with self.subTest(value=value), self.assertRaises(ValidationError) as caught:
                config.Settings(guardrail_log_max_bytes_per_day=value)
            self.assertIn("GUARDRAIL_LOG_MAX_BYTES_PER_DAY must be 65536 to 10737418240", str(caught.exception))
        for value in (65536, 10737418240):
            self.assertEqual(config.Settings(guardrail_log_max_bytes_per_day=value).guardrail_log_max_bytes_per_day,
                             value)
        root = Path(API_DIR).parent
        self.assertIn('GUARDRAIL_LOG_MAX_BYTES_PER_DAY: "52428800"', (root / "docker-compose.yml").read_text())


class VocabularyTests(unittest.TestCase):
    def test_every_audited_route_is_in_the_telemetry_route_vocabulary(self):
        # #577 item 2: a missing route is labelled "unmatched" in spans and metrics.
        from services import telemetry
        missing = sorted(f"{m} {p}" for m, p in audit.ACTIONS if f"{m} {p}" not in telemetry.ROUTES)
        self.assertEqual(missing, [])

    def test_the_audit_page_lists_every_action(self):
        # #577 item 4: the page's filter list is a copy of ALL_ACTIONS.
        page = (Path(API_DIR).parent / "ui" / "src" / "pages" / "AuditPage.tsx").read_text()
        block = re.search(r"const ACTIONS = \[(.*?)\]", page, re.S)
        self.assertIsNotNone(block, "no ACTIONS array in AuditPage.tsx")
        self.assertEqual(re.findall(r"'([^']+)'", block.group(1)), list(audit.ALL_ACTIONS))


class ImplementationCopyTests(unittest.TestCase):
    def test_embedded_copies_match(self):
        root = Path(API_DIR).parent
        document = (root / "IMPLEMENTATION.md").read_text()
        for name in ("api/services/audit.py", "api/routers/audit.py", "ui/src/pages/AuditPage.tsx",
                     "scripts/verify/19_audit.sh", "scripts/verify/audit_stack.py", "api/services/pii_patterns.py"):
            with self.subTest(name=name):
                header = "### " + name + "\n\n```"
                start = document.index("\n", document.index(header) + len(header)) + 1
                end = document.index("\n```\n", start)
                self.assertEqual(document[start:end], (root / name).read_text().rstrip("\n"))


if __name__ == "__main__":
    logging.basicConfig(level=logging.CRITICAL)
    unittest.main(verbosity=2)
