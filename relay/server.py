#!/usr/bin/env python3
"""Mid-call info-injection relay for the ElevenLabs + Twilio outbound caller.

Zero-dependency Python 3 stdlib (ThreadingHTTPServer). ElevenLabs webhook tools call
`ask_owner` / `check_owner_reply`; the owner (a person, an assistant, or a script such as reply_cli.py) answers via `/v1/reply`.

Endpoints (all except GET /health require header `X-Caller-Relay-Secret: $CALLER_RELAY_SECRET`):
  GET  /health                 -> {"ok": true}
  POST /v1/ask-owner           {conversation_id, question, context?, kind?, target_id?, wait_secs?}
  POST /v1/check-owner-reply   {request_id, wait_secs?}
  POST /v1/reply               {request_id, answer}
  GET  /v1/pending             -> open (unanswered, unexpired) requests

Owner notification: pluggable webhook, OFF unless configured (see the top-level README.md). Never logs secrets or answers.
"""
from __future__ import annotations

import hmac
import json
import logging
import os
import secrets
import sqlite3
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

log = logging.getLogger("caller-relay")

DEFAULT_TARGET = "owner"

PENDING_INSTRUCTION = ("Ask the other party to hold a moment longer and call check_owner_reply "
                       "with this request_id.")
EXPIRED_INSTRUCTION = ("No answer is available. Do not keep waiting: tell the other party you will "
                       "check and call back, then wrap up politely.")
MAX_BODY = 64 * 1024


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except ValueError:
        return default


class Config:
    def __init__(self, **kw):
        e = os.environ
        self.secret = kw.get("secret", e.get("CALLER_RELAY_SECRET", ""))
        self.default_wait = kw.get("default_wait", _env_float("CALLER_RELAY_DEFAULT_WAIT", 22))
        self.max_wait = kw.get("max_wait", _env_float("CALLER_RELAY_MAX_WAIT", 25))
        self.expire_secs = kw.get("expire_secs", _env_float("CALLER_RELAY_EXPIRE_SECS", 240))
        self.db_path = kw.get("db_path", e.get("CALLER_RELAY_DB", ""))
        self.default_target = kw.get("default_target", e.get("CALLER_RELAY_TARGET", DEFAULT_TARGET))
        self.public_url = kw.get("public_url", e.get("CALLER_RELAY_PUBLIC_URL", "")).rstrip("/")
        self.wake_url = kw.get("wake_url", e.get("OWNER_WEBHOOK_URL", "") or e.get("RELAY_WEBHOOK_URL", ""))
        # Default mode: webhook when a webhook URL is configured, otherwise none.
        self.wake_mode = kw.get("wake_mode", e.get("OWNER_WEBHOOK_MODE", "")
                               or ("webhook" if self.wake_url else "none")).strip().lower()
        self.wake_key = kw.get("wake_key", (e.get("OWNER_WEBHOOK_SECRET", "") or e.get("RELAY_WEBHOOK_SECRET", "")))
        self.wake_key_header = kw.get("wake_key_header", e.get("OWNER_WEBHOOK_SECRET_HEADER", "Authorization"))
        self.wake_key_prefix = kw.get("wake_key_prefix", e.get("OWNER_WEBHOOK_SECRET_PREFIX", "Bearer "))
        self.wake_targets = kw.get("wake_targets", None)
        if self.wake_targets is None:
            try:
                self.wake_targets = json.loads(e.get("OWNER_WEBHOOK_TARGETS", "") or "{}")
            except ValueError:
                log.error("OWNER_WEBHOOK_TARGETS is not valid JSON; ignoring")
                self.wake_targets = {}
        self.wake_timeout = kw.get("wake_timeout", _env_float("OWNER_WEBHOOK_TIMEOUT", 8))


class Store:
    """In-memory request store with optional SQLite persistence and a condition for long-polls."""

    def __init__(self, expire_secs: float, db_path: str = ""):
        self.expire_secs = expire_secs
        self.cond = threading.Condition()
        self.reqs: dict[str, dict] = {}
        self.db = None
        if db_path:
            self.db = sqlite3.connect(db_path, check_same_thread=False)
            self.db.execute("CREATE TABLE IF NOT EXISTS requests (request_id TEXT PRIMARY KEY, data TEXT NOT NULL)")
            for rid, data in self.db.execute("SELECT request_id, data FROM requests"):
                self.reqs[rid] = json.loads(data)
            self.db.commit()

    def _save(self, r: dict):
        if self.db:
            self.db.execute("INSERT OR REPLACE INTO requests VALUES (?, ?)", (r["request_id"], json.dumps(r)))
            self.db.commit()

    def create(self, **fields) -> dict:
        with self.cond:
            rid = "rq_" + secrets.token_hex(8)
            r = {"request_id": rid, "created_at": time.time(), "answer": None, "answered_at": None,
                 "wake": "not_attempted", **fields}
            self.reqs[rid] = r
            self._save(r)
            return dict(r)

    def get(self, rid: str):
        with self.cond:
            r = self.reqs.get(rid)
            return dict(r) if r else None

    def status(self, r: dict, now: float | None = None) -> str:
        if r.get("answer") is not None:
            return "answered"
        if (now or time.time()) - r["created_at"] >= self.expire_secs:
            return "expired"
        return "pending"

    def wait(self, rid: str, wait_secs: float):
        """Block until answered, expired, or wait_secs elapsed. Returns (status, record|None)."""
        deadline = time.time() + max(0.0, wait_secs)
        with self.cond:
            while True:
                r = self.reqs.get(rid)
                if r is None:
                    return "unknown", None
                st = self.status(r)
                if st != "pending":
                    return st, dict(r)
                remaining = deadline - time.time()
                exp_remaining = r["created_at"] + self.expire_secs - time.time()
                if remaining <= 0:
                    return "pending", dict(r)
                self.cond.wait(timeout=min(remaining, max(exp_remaining, 0.01)))

    def reply(self, rid: str, answer: str):
        with self.cond:
            r = self.reqs.get(rid)
            if r is None:
                return "unknown", None
            st = self.status(r)
            if st == "expired":
                return "expired", dict(r)
            if st == "answered":
                return "already_answered", dict(r)
            r["answer"] = answer
            r["answered_at"] = time.time()
            self._save(r)
            self.cond.notify_all()
            return "ok", dict(r)

    def set_wake(self, rid: str, wake: str):
        with self.cond:
            r = self.reqs.get(rid)
            if r:
                r["wake"] = wake
                self._save(r)

    def pending(self) -> list[dict]:
        with self.cond:
            now = time.time()
            return [dict(r) for r in self.reqs.values() if self.status(r, now) == "pending"]


class Waker:
    """Notifies the owner about a new mid-call question. Modes:
      none     - disabled (default); logs that no notification was sent.
      webhook  - HTTP POST JSON to an owner webhook URL.
    Per-target config: OWNER_WEBHOOK_TARGETS = {"<target_id>": {"url": "...", "key_env": "ENV_NAME"}}.
    Falls back to OWNER_WEBHOOK_URL + OWNER_WEBHOOK_SECRET.
    """

    def __init__(self, cfg: Config, store: Store):
        self.cfg, self.store = cfg, store

    def target(self, target_id: str):
        t = (self.cfg.wake_targets or {}).get(target_id)
        if t and t.get("url"):
            key = os.environ.get(t["key_env"], "") if t.get("key_env") else t.get("key", "")
            return t["url"], key, t.get("key_header", self.cfg.wake_key_header), t.get("key_prefix", self.cfg.wake_key_prefix)
        if self.cfg.wake_url:
            return self.cfg.wake_url, self.cfg.wake_key, self.cfg.wake_key_header, self.cfg.wake_key_prefix
        return None

    def fire_async(self, rec: dict):
        threading.Thread(target=self._fire, args=(rec,), daemon=True).start()

    def _fire(self, rec: dict):
        rid, target = rec["request_id"], rec["target_id"]
        if self.cfg.wake_mode in ("", "none", "off"):
            self.store.set_wake(rid, "disabled")
            log.info("wake disabled (OWNER_WEBHOOK_MODE=%s); request %s left for polling via GET /v1/pending",
                     self.cfg.wake_mode or "none", rid)
            return
        if self.cfg.wake_mode != "webhook":
            self.store.set_wake(rid, "unknown_mode")
            log.error("unknown OWNER_WEBHOOK_MODE %r; request %s not delivered", self.cfg.wake_mode, rid)
            return
        t = self.target(target)
        if not t:
            self.store.set_wake(rid, "not_configured")
            log.warning("owner webhook URL not configured for target %s; request %s left for polling", target, rid)
            return
        url, key, header, prefix = t
        base = self.cfg.public_url or "<relay-url>"
        payload = {
            "type": "caller_midcall_ask",
            "request_id": rid,
            "conversation_id": rec.get("conversation_id"),
            "question": rec.get("question"),
            "context": rec.get("context"),
            "kind": rec.get("kind"),
            "target_id": target,
            "expires_in_secs": int(self.cfg.expire_secs),
            "reply": {
                "method": "POST",
                "url": f"{base}/v1/reply",
                "auth_header": "X-Caller-Relay-Secret",
                "body": {"request_id": rid, "answer": "<answer>"},
                "cli": f"python3 reply_cli.py --request-id {rid} --answer \"<answer>\"",
            },
        }
        headers = {"Content-Type": "application/json"}
        if key:
            headers[header] = f"{prefix}{key}"
        req = urllib.request.Request(url, data=json.dumps(payload).encode(), method="POST", headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=self.cfg.wake_timeout) as resp:
                self.store.set_wake(rid, f"sent:{resp.status}")
                log.info("wake sent for %s to target %s (HTTP %s)", rid, target, resp.status)
        except urllib.error.HTTPError as e:
            self.store.set_wake(rid, f"failed:{e.code}")
            log.error("wake failed for %s to target %s (HTTP %s)", rid, target, e.code)
        except Exception as e:  # noqa: BLE001
            self.store.set_wake(rid, "failed:network")
            log.error("wake failed for %s to target %s (%s)", rid, target, type(e).__name__)


class Relay:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.store = Store(cfg.expire_secs, cfg.db_path)
        self.waker = Waker(cfg, self.store)

    def clamp_wait(self, v) -> float:
        if v is None or v == "":
            v = self.cfg.default_wait
        try:
            v = float(v)
        except (TypeError, ValueError):
            v = self.cfg.default_wait
        return max(0.0, min(v, self.cfg.max_wait))

    def result(self, st: str, r: dict | None, rid: str) -> dict:
        if st == "answered":
            return {"status": "answered", "answer": r["answer"], "request_id": rid}
        if st == "expired":
            return {"status": "expired", "request_id": rid, "instruction": EXPIRED_INSTRUCTION}
        return {"status": "pending", "request_id": rid, "instruction": PENDING_INSTRUCTION}


def make_handler(relay: Relay):
    class H(BaseHTTPRequestHandler):
        server_version = "caller-relay/1"

        def log_message(self, fmt, *args):  # keep access logs free of bodies
            log.info("%s %s", self.command, urlparse(self.path).path)

        def _send(self, code: int, obj: dict):
            body = json.dumps(obj, ensure_ascii=False).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _authed(self) -> bool:
            want = relay.cfg.secret
            got = self.headers.get("X-Caller-Relay-Secret", "")
            return bool(want) and hmac.compare_digest(got.encode(), want.encode())

        def _body(self):
            n = int(self.headers.get("Content-Length") or 0)
            if n > MAX_BODY:
                return None
            raw = self.rfile.read(n) if n else b"{}"
            try:
                d = json.loads(raw or b"{}")
            except ValueError:
                return None
            return d if isinstance(d, dict) else None

        def do_GET(self):
            path = urlparse(self.path).path
            if path == "/health":
                return self._send(200, {"ok": True})
            if not self._authed():
                return self._send(401, {"error": "unauthorized"})
            if path == "/v1/pending":
                out = []
                for r in relay.store.pending():
                    out.append({k: r.get(k) for k in ("request_id", "conversation_id", "question", "context",
                                                      "kind", "target_id", "wake")}
                               | {"age_secs": round(time.time() - r["created_at"], 1),
                                  "expires_in_secs": round(r["created_at"] + relay.cfg.expire_secs - time.time(), 1)})
                return self._send(200, {"pending": out})
            return self._send(404, {"error": "not found"})

        def do_POST(self):
            path = urlparse(self.path).path
            if not self._authed():
                return self._send(401, {"error": "unauthorized"})
            b = self._body()
            if b is None:
                return self._send(400, {"error": "invalid JSON body"})

            if path == "/v1/ask-owner":
                q = str(b.get("question") or "").strip()
                if not q:
                    return self._send(400, {"error": "question is required"})
                target = str(b.get("target_id") or "").strip() or relay.cfg.default_target
                rec = relay.store.create(conversation_id=b.get("conversation_id"), question=q,
                                         context=b.get("context"), kind=b.get("kind"), target_id=target)
                relay.waker.fire_async(rec)
                st, r = relay.store.wait(rec["request_id"], relay.clamp_wait(b.get("wait_secs")))
                return self._send(200, relay.result(st, r, rec["request_id"]))

            if path == "/v1/check-owner-reply":
                rid = str(b.get("request_id") or "").strip()
                if not rid:
                    return self._send(400, {"error": "request_id is required"})
                if relay.store.get(rid) is None:
                    return self._send(200, {"status": "expired", "request_id": rid,
                                            "instruction": EXPIRED_INSTRUCTION, "note": "unknown request_id"})
                st, r = relay.store.wait(rid, relay.clamp_wait(b.get("wait_secs")))
                return self._send(200, relay.result(st, r, rid))

            if path == "/v1/reply":
                rid = str(b.get("request_id") or "").strip()
                ans = b.get("answer")
                if not rid or ans is None or str(ans).strip() == "":
                    return self._send(400, {"error": "request_id and non-empty answer are required"})
                st, r = relay.store.reply(rid, str(ans))
                if st == "unknown":
                    return self._send(404, {"ok": False, "error": "unknown request_id"})
                if st == "expired":
                    return self._send(410, {"ok": False, "error": "request expired"})
                return self._send(200, {"ok": True, "request_id": rid,
                                        **({"note": "already answered; first answer kept"} if st == "already_answered" else {})})

            return self._send(404, {"error": "not found"})

    return H


def serve(cfg: Config, host: str, port: int) -> ThreadingHTTPServer:
    relay = Relay(cfg)
    if not cfg.secret:
        log.warning("CALLER_RELAY_SECRET is not set: every authenticated endpoint will return 401")
    srv = ThreadingHTTPServer((host, port), make_handler(relay))
    srv.daemon_threads = True
    srv.relay = relay  # type: ignore[attr-defined]
    return srv


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    host = os.environ.get("CALLER_RELAY_HOST", "127.0.0.1")
    port = int(os.environ.get("CALLER_RELAY_PORT", "8791"))
    srv = serve(Config(), host, port)
    log.info("caller-relay listening on %s:%s (owner webhook mode: %s)", host, port, srv.relay.cfg.wake_mode)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
