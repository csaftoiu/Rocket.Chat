#!/usr/bin/env python3
"""Seed the Rocket.Chat bench with synthetic content (idempotent: skips if the seed marker exists).

Usage on the bench host: sudo cat /var/lib/osairocket/secrets/bench-app.env | python3 -I seed_bench.py http://127.0.0.1:18874
Reads ADMIN_PASS from stdin; never prints it.
"""
import json
import sys
import urllib.request
import uuid

MARKER = "OSAI bench seed v1"


def main():
    base = sys.argv[1].rstrip("/")
    env = dict(l.split("=", 1) for l in sys.stdin.read().splitlines() if "=" in l)
    auth = {}

    def call(method, path, body=None, files=None):
        headers = dict(auth)
        data = None
        if files:
            boundary = uuid.uuid4().hex
            parts = []
            for name, (fname, content, ctype) in files.items():
                parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"; filename="{fname}"\r\n'
                             f"Content-Type: {ctype}\r\n\r\n".encode() + content + b"\r\n")
            for k, v in (body or {}).items():
                parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode())
            data = b"".join(parts) + f"--{boundary}--\r\n".encode()
            headers["Content-Type"] = f"multipart/form-data; boundary={boundary}"
        elif body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(base + "/api/v1/" + path, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req) as r:
                raw = r.read()
                return json.loads(raw) if raw.strip() else {}
        except urllib.error.HTTPError as e:
            raise SystemExit(f"{method} {path}: HTTP {e.code} {e.read()[:300]!r}")

    me = call("POST", "login", {"user": env["ADMIN_USERNAME"], "password": env["ADMIN_PASS"]})["data"]
    auth.update({"X-User-Id": me["userId"], "X-Auth-Token": me["authToken"]})
    try:
        hist = call("GET", "channels.history?roomId=GENERAL&count=100")["messages"]
        if any(m.get("msg") == MARKER for m in hist):
            print("already seeded")
            return
        def post(rid, text, tmid=None):
            msg = {"rid": rid, "msg": text}
            if tmid:
                msg["tmid"] = tmid
            return call("POST", "chat.sendMessage", {"message": msg})["message"]["_id"]

        def upload(rid, fname, content, ctype, text):
            f = call("POST", f"rooms.media/{rid}", files={"file": (fname, content, ctype)})["file"]
            call("POST", f"rooms.mediaConfirm/{rid}/{f['_id']}", {"msg": text})

        post("GENERAL", MARKER)
        post("GENERAL", "Welcome to the OSAI Defense Rocket.Chat bench. This channel is public: anyone can read it.")
        root = post("GENERAL", "Thread root: what should the open-model policy tracker cover next?")
        post("GENERAL", "Thread reply: state-level bills on model weights.", tmid=root)
        post("GENERAL", "Thread reply: export-control rulemaking.", tmid=root)
        upload("GENERAL", "public-note.txt", b"Public attachment for the OSAI bench.\n", "text/plain", "A public attachment")
        gone = post("GENERAL", "This message will be deleted.")
        call("POST", "chat.delete", {"roomId": "GENERAL", "msgId": gone})

        rid = call("POST", "groups.create", {"name": "osai-private-bench"})["group"]["_id"]
        post(rid, "Private: only members may read this.")
        upload(rid, "private-note.txt", b"Private attachment: must never be public.\n", "text/plain", "A private attachment")
        print("seeded")
    finally:
        call("POST", "logout")


if __name__ == "__main__":
    main()
