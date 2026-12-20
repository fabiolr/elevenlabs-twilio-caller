"""Tests for the mid-call relay. Run: python3 -m pytest -q test_relay.py
All data is fictional (alice/bob, 555-01xx)."""
import json
import os
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import reply_cli  # noqa: E402
import server  # noqa: E402

SECRET = "unit-test-secret-not-real"
TARGET_A = "owner-a"
TARGET_B = "owner-b"


def http(base, method, path, body=None, secret=SECRET, timeout=30):
    headers = {"Content-Type": "application/json"}
    if secret is not None:
        headers["X-Caller-Relay-Secret"] = secret
    req = urllib.request.Request(base + path, method=method,
                                 data=json.dumps(body).encode() if body is not None else None, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


class RelayCase(unittest.TestCase):
    cfg_overrides: dict = {}

    def setUp(self):
        kw = dict(secret=SECRET, default_wait=2, max_wait=5, expire_secs=240,
                  db_path="", wake_mode="none", wake_targets={}, default_target=TARGET_A)
        kw.update(self.cfg_overrides)
        cfg = server.Config(**kw)
        self.srv = server.serve(cfg, "127.0.0.1", 0)
        self.base = f"http://127.0.0.1:{self.srv.server_address[1]}"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()

    def ask_async(self, body, out):
        def run():
            out["t0"] = time.time()
            out["res"] = http(self.base, "POST", "/v1/ask-owner", body)
            out["dt"] = time.time() - out["t0"]
        t = threading.Thread(target=run)
        t.start()
        return t


class TestAuth(RelayCase):
    def test_health_open(self):
        self.assertEqual(http(self.base, "GET", "/health", secret=None), (200, {"ok": True}))

    def test_missing_secret_rejected(self):
        for m, p, b in (("POST", "/v1/ask-owner", {"question": "q"}), ("POST", "/v1/check-owner-reply", {"request_id": "x"}),
                        ("POST", "/v1/reply", {"request_id": "x", "answer": "a"}), ("GET", "/v1/pending", None)):
            self.assertEqual(http(self.base, m, p, b, secret=None)[0], 401, p)

    def test_wrong_secret_rejected(self):
        self.assertEqual(http(self.base, "POST", "/v1/ask-owner", {"question": "q"}, secret="wrong")[0], 401)
        self.assertEqual(http(self.base, "GET", "/v1/pending", secret="wrong")[0], 401)

    def test_empty_server_secret_fails_closed(self):
        self.srv.relay.cfg.secret = ""
        self.assertEqual(http(self.base, "GET", "/v1/pending", secret="")[0], 401)


class TestFlows(RelayCase):
    def test_ask_owner_instant_answer_while_polling(self):
        out = {}
        t = self.ask_async({"conversation_id": "conv_alice", "question": "What is the code alice was sent?",
                            "context": "bank rep on hold", "wait_secs": 4}, out)
        rid = None
        for _ in range(50):
            time.sleep(0.05)
            st, d = http(self.base, "GET", "/v1/pending")
            if d["pending"]:
                rid = d["pending"][0]["request_id"]
                break
        self.assertIsNotNone(rid)
        self.assertEqual(d["pending"][0]["target_id"], TARGET_A)
        st, r = http(self.base, "POST", "/v1/reply", {"request_id": rid, "answer": "654321"})
        self.assertEqual((st, r["ok"]), (200, True))
        t.join(10)
        code, res = out["res"]
        self.assertEqual(code, 200)
        self.assertEqual(res, {"status": "answered", "answer": "654321", "request_id": rid})
        self.assertLess(out["dt"], 3.5, "reply should unblock the long-poll promptly")

    def test_timeout_then_check_receives_answer(self):
        t0 = time.time()
        st, d = http(self.base, "POST", "/v1/ask-owner", {"conversation_id": "conv_bob", "question": "Account PIN for bob?",
                                                          "wait_secs": 1})
        dt = time.time() - t0
        self.assertEqual(st, 200)
        self.assertEqual(d["status"], "pending")
        self.assertIn("check_owner_reply", d["instruction"])
        self.assertGreaterEqual(dt, 0.9)
        self.assertLess(dt, 3)
        rid = d["request_id"]

        # check times out again while still unanswered
        st, d2 = http(self.base, "POST", "/v1/check-owner-reply", {"request_id": rid, "wait_secs": 0.5})
        self.assertEqual(d2["status"], "pending")

        out = {}

        def checker():
            out["res"] = http(self.base, "POST", "/v1/check-owner-reply", {"request_id": rid, "wait_secs": 4})
        t = threading.Thread(target=checker)
        t.start()
        time.sleep(0.3)
        self.assertEqual(http(self.base, "POST", "/v1/reply", {"request_id": rid, "answer": "bob-answer"})[0], 200)
        t.join(10)
        self.assertEqual(out["res"][1], {"status": "answered", "answer": "bob-answer", "request_id": rid})
        # later checks return the stored answer immediately
        self.assertEqual(http(self.base, "POST", "/v1/check-owner-reply", {"request_id": rid})[1]["status"], "answered")
        self.assertEqual(http(self.base, "GET", "/v1/pending")[1]["pending"], [])

    def test_target_per_call_override(self):
        st, d = http(self.base, "POST", "/v1/ask-owner", {"question": "q", "target_id": TARGET_B, "wait_secs": 0})
        self.assertEqual(d["status"], "pending")
        pend = http(self.base, "GET", "/v1/pending")[1]["pending"]
        self.assertEqual(pend[0]["target_id"], TARGET_B)

    def test_validation(self):
        self.assertEqual(http(self.base, "POST", "/v1/ask-owner", {"conversation_id": "c"})[0], 400)
        self.assertEqual(http(self.base, "POST", "/v1/check-owner-reply", {})[0], 400)
        self.assertEqual(http(self.base, "POST", "/v1/reply", {"request_id": "rq_nope", "answer": "a"})[0], 404)
        st, d = http(self.base, "POST", "/v1/check-owner-reply", {"request_id": "rq_nope", "wait_secs": 0})
        self.assertEqual(d["status"], "expired")

    def test_first_answer_kept(self):
        rid = http(self.base, "POST", "/v1/ask-owner", {"question": "q", "wait_secs": 0})[1]["request_id"]
        http(self.base, "POST", "/v1/reply", {"request_id": rid, "answer": "first"})
        st, r = http(self.base, "POST", "/v1/reply", {"request_id": rid, "answer": "second"})
        self.assertEqual(st, 200)
        self.assertEqual(http(self.base, "POST", "/v1/check-owner-reply", {"request_id": rid})[1]["answer"], "first")

    def test_reply_cli(self):
        rid = http(self.base, "POST", "/v1/ask-owner", {"question": "q", "wait_secs": 0})[1]["request_id"]
        old = dict(os.environ)
        os.environ["CALLER_RELAY_URL"] = self.base
        os.environ["CALLER_RELAY_SECRET"] = SECRET
        try:
            st, d = reply_cli.call("GET", "/v1/pending")
            self.assertEqual(st, 200)
            self.assertEqual(d["pending"][0]["request_id"], rid)
            st, d = reply_cli.call("POST", "/v1/reply", {"request_id": rid, "answer": "cli-answer"})
            self.assertEqual((st, d["ok"]), (200, True))
        finally:
            os.environ.clear()
            os.environ.update(old)
        self.assertEqual(http(self.base, "POST", "/v1/check-owner-reply", {"request_id": rid})[1]["answer"], "cli-answer")


class TestExpiry(RelayCase):
    cfg_overrides = {"expire_secs": 1.0}

    def test_expiration(self):
        rid = http(self.base, "POST", "/v1/ask-owner", {"question": "q", "wait_secs": 0})[1]["request_id"]
        time.sleep(1.2)
        st, d = http(self.base, "POST", "/v1/check-owner-reply", {"request_id": rid, "wait_secs": 3})
        self.assertEqual(d["status"], "expired")
        self.assertEqual(http(self.base, "POST", "/v1/reply", {"request_id": rid, "answer": "late"})[0], 410)
        self.assertEqual(http(self.base, "GET", "/v1/pending")[1]["pending"], [])

    def test_wait_returns_expired_when_expiry_hits_during_poll(self):
        t0 = time.time()
        st, d = http(self.base, "POST", "/v1/ask-owner", {"question": "q", "wait_secs": 4})
        self.assertEqual(d["status"], "expired")
        self.assertLess(time.time() - t0, 3)


class TestPersistence(unittest.TestCase):
    def test_sqlite_reload(self):
        with tempfile.TemporaryDirectory() as td:
            db = os.path.join(td, "relay.sqlite")
            s1 = server.Store(240, db)
            r = s1.create(conversation_id="conv_alice", question="q", context=None, kind=None, target_id=TARGET_A)
            s1.reply(r["request_id"], "persisted")
            s2 = server.Store(240, db)
            self.assertEqual(s2.get(r["request_id"])["answer"], "persisted")


class _Hook(BaseHTTPRequestHandler):
    received: list = []

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        _Hook.received.append({"path": self.path, "auth": self.headers.get("Authorization"),
                               "body": json.loads(self.rfile.read(n))})
        self.send_response(200)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"{}")

    def log_message(self, *a):
        pass


class TestWake(RelayCase):
    def setUp(self):
        _Hook.received = []
        self.hook = ThreadingHTTPServer(("127.0.0.1", 0), _Hook)
        threading.Thread(target=self.hook.serve_forever, daemon=True).start()
        url = f"http://127.0.0.1:{self.hook.server_address[1]}/wake"
        os.environ["UNIT_TEST_WEBHOOK_SECRET"] = "fake-webhook-secret"
        self.cfg_overrides = {"wake_mode": "webhook", "public_url": "https://relay.example.invalid",
                              "wake_targets": {TARGET_B: {"url": url, "key_env": "UNIT_TEST_WEBHOOK_SECRET"}}}
        super().setUp()

    def tearDown(self):
        super().tearDown()
        self.hook.shutdown()
        self.hook.server_close()
        os.environ.pop("UNIT_TEST_WEBHOOK_SECRET", None)

    def test_webhook_wake_payload(self):
        rid = http(self.base, "POST", "/v1/ask-owner", {"conversation_id": "conv_alice", "question": "OTP?",
                                                        "target_id": TARGET_B, "wait_secs": 0})[1]["request_id"]
        for _ in range(50):
            if _Hook.received:
                break
            time.sleep(0.05)
        self.assertEqual(len(_Hook.received), 1)
        h = _Hook.received[0]
        self.assertEqual(h["auth"], "Bearer fake-webhook-secret")
        b = h["body"]
        self.assertEqual((b["type"], b["request_id"], b["conversation_id"], b["question"], b["target_id"]),
                         ("caller_midcall_ask", rid, "conv_alice", "OTP?", TARGET_B))
        self.assertEqual(b["reply"]["url"], "https://relay.example.invalid/v1/reply")
        self.assertIn(rid, b["reply"]["cli"])

    def test_unconfigured_target_is_logged_not_sent(self):
        rid = http(self.base, "POST", "/v1/ask-owner", {"question": "q", "target_id": "someone-else", "wait_secs": 0})[1]["request_id"]
        time.sleep(0.3)
        self.assertEqual(_Hook.received, [])
        self.assertEqual(self.srv.relay.store.get(rid)["wake"], "not_configured")


if __name__ == "__main__":
    unittest.main()
