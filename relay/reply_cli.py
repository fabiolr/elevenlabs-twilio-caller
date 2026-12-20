#!/usr/bin/env python3
"""Answer (or list) pending mid-call questions on the caller relay.

  python3 reply_cli.py --request-id rq_xxx --answer "123456"
  python3 reply_cli.py --list

Env: CALLER_RELAY_URL (default http://127.0.0.1:8791), CALLER_RELAY_SECRET (required; never printed).
"""
import argparse, json, os, sys, urllib.error, urllib.request


def call(method, path, body=None):
    base = os.environ.get("CALLER_RELAY_URL", "http://127.0.0.1:8791").rstrip("/")
    secret = os.environ.get("CALLER_RELAY_SECRET", "")
    if not secret:
        sys.exit("CALLER_RELAY_SECRET is not set")
    req = urllib.request.Request(base + path, method=method,
                                 data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Content-Type": "application/json", "X-Caller-Relay-Secret": secret})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read() or b"{}")
        except ValueError:
            return e.code, {"error": e.reason}
    except Exception as e:  # noqa: BLE001
        return 0, {"error": f"{type(e).__name__}: {e}"}


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--request-id")
    p.add_argument("--answer")
    p.add_argument("--list", action="store_true", help="List open mid-call questions")
    a = p.parse_args()
    if a.list:
        st, d = call("GET", "/v1/pending")
    else:
        if not a.request_id or a.answer is None:
            p.error("--request-id and --answer are required (or use --list)")
        st, d = call("POST", "/v1/reply", {"request_id": a.request_id, "answer": a.answer})
    print(json.dumps({"http": st, **d}, ensure_ascii=False, indent=2))
    sys.exit(0 if st == 200 else 1)


if __name__ == "__main__":
    main()
