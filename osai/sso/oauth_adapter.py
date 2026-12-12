"""One-time identity exchange for Rocket.Chat's native Custom OAuth client."""

import base64
import hashlib
import hmac
import json
import os
import secrets
import sqlite3
import sys
import threading
import time
from contextlib import nullcontext
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


try:
    from pymongo.errors import PyMongoError as ProfileStorageError
except ImportError:
    class ProfileStorageError(Exception):
        pass


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *_):
        return None


class Rejected(Exception):
    pass


class ProfileSync:
    def __init__(self, adapter):
        self.adapter = adapter
        self.lock = threading.Lock()
        self.user = os.environ["OSAI_ROCKET_SYNC_USER"]
        self.password = os.environ["OSAI_ROCKET_SYNC_PASSWORD"]
        self.auth = {}
        mongo_url = os.environ.get("OSAI_ADAPTER_MONGO_URL")
        if mongo_url:
            from pymongo import MongoClient
            self.mongo = MongoClient(mongo_url, timeoutMS=5000).get_default_database()
            self.mongo.profiles.create_index("user_id", unique=True)
            self.db = None
        else:
            self.mongo = None
            self.db = sqlite3.connect(
                os.path.join(os.environ["OSAI_ADAPTER_STATE_DIR"], "profiles.sqlite3"),
                check_same_thread=False,
            )
            with self.db:
                self.db.execute(
                    """CREATE TABLE IF NOT EXISTS profiles (
                        subject TEXT PRIMARY KEY, user_id TEXT UNIQUE NOT NULL,
                        username TEXT NOT NULL, name TEXT NOT NULL, active INTEGER NOT NULL
                    )"""
                )
                self.db.execute("CREATE TABLE IF NOT EXISTS feed (cursor INTEGER NOT NULL)")
                if not self.db.execute("SELECT cursor FROM feed").fetchone():
                    self.db.execute("INSERT INTO feed VALUES (0)")

    def rocket_call(self, method, data, headers):
        request = Request(
            self.adapter.rocket + "/api/v1/" + method,
            data=json.dumps(data).encode(),
            headers={"Content-Type": "application/json", **headers},
        )
        with self.adapter.opener.open(request, timeout=5) as response:
            result = json.load(response)
        if not result.get("success") and result.get("status") != "success":
            raise ValueError(f"Rocket.Chat rejected {method}")
        return result

    def update_rocket(self, method, data):
        if not self.auth:
            login = self.rocket_call("login", {"user": self.user, "password": self.password}, {})
            self.auth = {
                "X-User-Id": login["data"]["userId"],
                "X-Auth-Token": login["data"]["authToken"],
            }
        headers = self.auth
        if method == "users.update":
            headers = {
                **self.auth,
                "X-2fa-Method": "password",
                "X-2fa-Code": hashlib.sha256(self.password.encode()).hexdigest(),
            }
        try:
            self.rocket_call(method, data, headers)
        except HTTPError as error:
            if error.code == 401:
                self.auth = {}
            raise

    def update_known(self, subject, username, name, active):
        current = self.known(subject)
        if not current:
            return
        user_id, old_username, old_name, was_active = current
        if bool(was_active) != active:
            self.update_rocket("users.setActiveStatus", {"userId": user_id, "activeStatus": active})
        if active and (username, name) != (old_username, old_name):
            self.update_rocket(
                "users.update", {"userId": user_id, "data": {"username": username, "name": name}}
            )
        values = (username if active else old_username, name if active else old_name, active)
        if self.mongo is not None:
            self.mongo.profiles.update_one({"_id": subject}, {"$set": dict(zip(("username", "name", "active"), values))})
        else:
            self.db.execute("UPDATE profiles SET username = ?, name = ?, active = ? WHERE subject = ?", (*values, subject))

    def known(self, subject):
        if self.mongo is not None:
            profile = self.mongo.profiles.find_one({"_id": subject})
            return tuple(profile[key] for key in ("user_id", "username", "name", "active")) if profile else None
        return self.db.execute(
            "SELECT user_id, username, name, active FROM profiles WHERE subject = ?", (subject,),
        ).fetchone()

    def set_cursor(self, cursor):
        if self.mongo is not None:
            self.mongo.feed.update_one({"_id": "cursor"}, {"$set": {"value": cursor}}, upsert=True)
        else:
            self.db.execute("UPDATE feed SET cursor = ?", (cursor,))

    def before_login(self, subject, username, name):
        with self.lock, (self.db or nullcontext()):
            self.update_known(subject, username, name, True)

    def bind(self, subject, user_id, username, name):
        with self.lock, (self.db or nullcontext()):
            current = self.known(subject)
            if current and current[0] != user_id:
                raise Rejected
            if not current:
                self.set_cursor(0)
                if self.mongo is not None:
                    self.mongo.profiles.insert_one({
                        "_id": subject, "user_id": user_id, "username": username, "name": name, "active": True,
                    })
                else:
                    self.db.execute("INSERT INTO profiles VALUES (?, ?, ?, ?, 1)", (subject, user_id, username, name))

    def pull(self):
        with self.lock, (self.db or nullcontext()):
            if self.mongo is not None:
                cursor = (self.mongo.feed.find_one({"_id": "cursor"}) or {"value": 0})["value"]
            else:
                cursor = self.db.execute("SELECT cursor FROM feed").fetchone()[0]
            authorization = base64.b64encode(
                f"{self.adapter.mattermost_id}:{self.adapter.mattermost_secret}".encode()
            ).decode()
            request = Request(
                f"{self.adapter.backend}/plugins/org.osaidefense.sso/api/v1/profiles?since={cursor}",
                headers={"Authorization": "Basic " + authorization},
            )
            with self.adapter.opener.open(request, timeout=5) as response:
                feed = json.load(response)
            next_cursor = feed["cursor"]
            if type(next_cursor) is not int or next_cursor < cursor:
                raise ValueError("Invalid Mattermost profile cursor")
            failed = False
            for profile in feed["users"]:
                try:
                    username = profile["username"]
                    if not username or username.casefold() in RESERVED_USERS:
                        continue
                    self.update_known(
                        profile["mm_user_id"], username, profile["display_name"], profile["active"]
                    )
                except (OSError, ValueError, KeyError, ProfileStorageError) as error:
                    failed = True
                    print(f"Rocket.Chat profile update failed ({type(error).__name__})", file=sys.stderr)
            if not failed:
                self.set_cursor(next_cursor)

    def run(self):
        while True:
            time.sleep(60)
            try:
                self.pull()
            except (OSError, ValueError, KeyError, ProfileStorageError) as error:
                print(f"Mattermost profile sync failed ({type(error).__name__})", file=sys.stderr)


RESERVED_USERS = {"rcadmin", "rocket.cat", "osai-sync"}


class Adapter(ThreadingHTTPServer):
    def __init__(self):
        self.origin = os.environ["OSAI_ROCKET_ORIGIN"].rstrip("/")
        self.chat = os.environ["OSAI_CHAT_URL"].rstrip("/")
        self.auth = (os.environ.get("OSAI_AUTH_URL") or self.chat).rstrip("/")
        self.backend = os.environ["OSAI_CHAT_BACKEND_URL"].rstrip("/")
        self.client_id = os.environ["OSAI_ROCKET_CLIENT_ID"]
        self.secret = os.environ["OSAI_ROCKET_CLIENT_SECRET"].encode()
        self.mattermost_id = os.environ["OSAI_SSO_CLIENT_ID"]
        self.mattermost_secret = os.environ["OSAI_SSO_CLIENT_SECRET"]
        self.redirect_uri = self.origin + "/_oauth/osai"
        self.rocket = os.environ["OSAI_ROCKET_BACKEND_URL"].rstrip("/")
        self.allowed_origins = {
            self.origin, self.chat,
            os.environ["OSAI_FORUM_ORIGIN"].rstrip("/"),
            os.environ["OSAI_WWW_ORIGIN"].rstrip("/"),
        }
        self.lock = threading.Lock()
        self.tickets = {}
        self.identities_by_code = {}
        self.flows = {}
        self.opener = build_opener(NoRedirect())
        self.profiles = ProfileSync(self)
        listen = os.environ.get("OSAI_ROCKET_ADAPTER_HOST", "127.0.0.1")
        super().__init__((listen, int(os.environ["OSAI_ROCKET_ADAPTER_PORT"])), Handler)

    def call_chat(self, path, *, token=None, data=None, method=None):
        headers = {"Accept": "application/json"}
        if token:
            headers["Authorization"] = "Bearer " + token
        if data is not None:
            data = urlencode(data).encode()
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        request = Request(self.backend + path, data=data, headers=headers, method=method)
        with self.opener.open(request, timeout=5) as response:
            if path == "/api/v4/users/logout":
                return None
            body = response.read(65537)
            if len(body) > 65536:
                raise ValueError("Mattermost response exceeds limit")
            return json.loads(body)

    def start_browser(self, target):
        now = time.monotonic()
        key = secrets.token_urlsafe(32)
        with self.lock:
            self.flows = {
                key: flow for key, flow in self.flows.items() if flow[0] > now
            }
            if len(self.flows) >= 1024:
                raise Rejected
            self.flows[key] = (now + 300, target)
        return key

    def complete_browser(self, key):
        with self.lock:
            flow = self.flows.pop(key, None)
        if not flow or flow[0] <= time.monotonic():
            raise Rejected
        return flow[1]

    def native_redirect(self, path, cookie=None):
        headers = {
            "Host": urlsplit(self.origin).netloc,
            "X-Forwarded-Proto": "https",
        }
        if cookie:
            headers["Cookie"] = "oauth=" + cookie
        try:
            self.opener.open(Request(self.rocket + path, headers=headers), timeout=15).close()
        except HTTPError as response:
            with response:
                target = response.headers.get("Location")
                if response.code != 302 or not target:
                    raise Rejected from None
                return target, response.headers.get_all("Set-Cookie", [])
        raise Rejected

    def native_session(self, code):
        request = Request(
            self.rocket + "/api/v1/loginCode.redeem",
            data=json.dumps({"code": code}).encode(),
            headers={"Content-Type": "application/json"},
        )
        with self.opener.open(request, timeout=5) as response:
            result = json.load(response)
        user_id, token = result.get("userId"), result.get("loginToken")
        if not result.get("success") or not user_id or not token:
            raise Rejected
        return user_id, token

    def issue_identity(self, params):
        response = self.call_chat(
            "/oauth/access_token",
            data={**params, "client_id": self.mattermost_id, "client_secret": self.mattermost_secret},
        )
        token = response["access_token"]
        if not isinstance(token, str) or not token:
            raise ValueError("Mattermost returned no access token")
        try:
            profile = self.call_chat("/api/v4/users/me", token=token)
        finally:
            self.call_chat("/api/v4/users/logout", token=token, method="POST")

        subject, username, nickname = (
            profile["id"],
            profile["username"],
            profile["nickname"],
        )
        if (
            profile["delete_at"] != 0
            or not isinstance(subject, str)
            or not subject
            or not isinstance(username, str)
            or not username
            or username.casefold() in RESERVED_USERS
            or not isinstance(nickname, str)
        ):
            raise Rejected

        name = nickname.strip() or username
        self.profiles.before_login(subject, username, name)
        now = time.monotonic()
        ticket = secrets.token_urlsafe(32)
        with self.lock:
            self.tickets = {
                key: ticket for key, ticket in self.tickets.items() if ticket[0] > now
            }
            if len(self.tickets) >= 1024:
                raise ValueError("Too many pending Rocket.Chat identities")
            self.tickets[ticket] = (
                now + 60,
                {"id": subject, "username": username, "name": name},
            )
            self.identities_by_code = {
                key: identity for key, identity in self.identities_by_code.items() if identity[0] > now
            }
            self.identities_by_code[params["code"]] = (now + 60, subject, username, name)
        return ticket

    def bind_native_user(self, mattermost_code, native_user_id):
        with self.lock:
            identity = self.identities_by_code.pop(mattermost_code, None)
        if not identity or identity[0] <= time.monotonic():
            raise Rejected
        _, subject, username, name = identity
        self.profiles.bind(subject, native_user_id, username, name)

    def redeem_identity(self, ticket):
        with self.lock:
            pending = self.tickets.pop(ticket, None)
        if not pending or pending[0] <= time.monotonic():
            raise Rejected
        return pending[1]


def parameters(query, required, optional=()):
    result = parse_qs(query, keep_blank_values=True, max_num_fields=16)
    if not set(required) <= result.keys() or result.keys() - set(required) - set(optional):
        raise Rejected
    if any(len(values) != 1 or not values[0] for values in result.values()):
        raise Rejected
    return {key: values[0] for key, values in result.items()}


class Handler(BaseHTTPRequestHandler):
    FLOW_COOKIE = "__Host-osai-rocket-flow"
    COOKIE_FLAGS = "; Path=/; Secure; HttpOnly; SameSite=Lax"

    def cookie(self, name):
        cookies = SimpleCookie(self.headers.get("Cookie", ""))
        return cookies[name].coded_value if name in cookies else None

    def redirect(self, target, cookies=()):
        self.send_response(302)
        self.send_header("Location", target)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        for cookie in cookies:
            self.send_header("Set-Cookie", cookie)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def return_target(self, query):
        target = parameters(query, ("return",))["return"]
        if any(ord(c) < 33 or ord(c) == 127 for c in target) or "\\" in target:
            raise Rejected
        url = urlsplit(target)
        if f"{url.scheme}://{url.netloc}" not in self.server.allowed_origins:
            raise Rejected
        return target

    def browser_page(self, values, script, cookies=()):
        nonce = secrets.token_urlsafe(18)
        values_json = json.dumps(values).replace("<", "\\u003c")
        body = (
            '<!doctype html><meta charset="utf-8"><title>OSAI Defense</title>'
            '<p id="status">Completing Rocket.Chat session…</p>'
            f'<script nonce="{nonce}">const data = {values_json};{script}</script>'
        ).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header(
            "Content-Security-Policy",
            f"default-src 'none'; script-src 'nonce-{nonce}'; connect-src 'self'; frame-ancestors 'none'",
        )
        for cookie in cookies:
            self.send_header("Set-Cookie", cookie)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def start_native(self, target):
        key = self.server.start_browser(target)
        location, cookies = self.server.native_redirect("/oauth/osai")
        parsed = urlsplit(location)
        if (
            f"{parsed.scheme}://{parsed.netloc}" != self.server.origin
            or parsed.path != "/auth/osai/authorize"
        ):
            raise Rejected
        self.redirect(location, [*cookies, f"{self.FLOW_COOKIE}={key}; Max-Age=300{self.COOKIE_FLAGS}"])

    def finish_native(self, target, mattermost_code):
        redirect, cookies = self.server.native_redirect(self.path, self.cookie("oauth"))
        parsed = urlsplit(redirect)
        if f"{parsed.scheme}://{parsed.netloc}" != self.server.origin or parsed.path != "/home":
            raise Rejected
        code = parameters(parsed.query, ("loginCode",))["loginCode"]
        user_id, token = self.server.native_session(code)
        self.server.bind_native_user(mattermost_code, user_id)
        self.browser_page(
            {"userId": user_id, "token": token, "target": target},
            """
            const storage = window.localStorage;
            storage.setItem('Meteor.userId', data.userId);
            storage.setItem('Meteor.loginToken', data.token);
            storage.removeItem('Meteor.loginTokenExpires');
            location.replace(data.target);
            """,
            [*cookies, f"{self.FLOW_COOKIE}=; Max-Age=0{self.COOKIE_FLAGS}"],
        )

    def logout_native(self, target):
        self.browser_page(
            {"target": target},
            """
            (async () => {
                for (const storage of [window.localStorage, window.sessionStorage]) {
                    const userId = storage.getItem('Meteor.userId');
                    const token = storage.getItem('Meteor.loginToken');
                    if (userId && token) {
                        const response = await fetch('/api/v1/logout', {
                            method: 'POST',
                            headers: {'X-User-Id': userId, 'X-Auth-Token': token}
                        });
                        if (!response.ok && response.status !== 401) throw new Error();
                    }
                    for (const key of ['Meteor.userId', 'Meteor.loginToken', 'Meteor.loginTokenExpires']) {
                        storage.removeItem(key);
                    }
                }
                location.replace(data.target);
            })().catch(() => {
                document.querySelector('#status').textContent = 'Rocket.Chat sign-out failed. Reload to retry.';
            });
            """,
        )

    # Request lines and upstream exception bodies may contain OAuth credentials.
    def log_message(self, *_):
        pass

    def finish_response(self, status, payload=None, location=None):
        self.send_response(status)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        if location:
            self.send_header("Location", location)
        body = b""
        if payload is not None:
            body = json.dumps(payload).encode()
            self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body:
            self.wfile.write(body)

    def do_GET(self):
        target = urlsplit(self.path)
        try:
            if target.path == "/auth/osai/login":
                self.start_native(self.return_target(target.query))
                return
            if target.path == "/auth/osai/signout":
                destination = self.return_target(target.query)
                self.redirect(self.server.auth + "/sso/signout?" + urlencode({"return": destination}))
                return
            if target.path == "/auth/osai/logout":
                self.logout_native(self.return_target(target.query))
                return
            if target.path == "/oauth/osai":
                destination = self.return_target(target.query) if target.query else self.server.origin + "/home"
                self.redirect(self.server.auth + "/sso/signin?" + urlencode({"return": destination}))
                return
            if target.path == "/_oauth/osai":
                params = parameters(target.query, ("code", "state"))
                self.finish_native(
                    self.server.complete_browser(self.cookie(self.FLOW_COOKIE)), params["code"]
                )
                return
            if target.path == "/auth/osai/authorize":
                params = parameters(
                    target.query,
                    ("response_type", "client_id", "redirect_uri", "state"),
                    ("code_challenge", "code_challenge_method", "scope"),
                )
                if (
                    params["response_type"] != "code"
                    or params["client_id"] != self.server.client_id
                    or params["redirect_uri"] != self.server.redirect_uri
                    or params.get("code_challenge_method") != "S256"
                    or not params.get("code_challenge")
                ):
                    raise Rejected
                params.pop("scope", None)
                params["client_id"] = self.server.mattermost_id
                self.finish_response(
                    302, location=self.server.chat + "/oauth/authorize?" + urlencode(params)
                )
                return
            if target.path == "/auth/osai/identity" and not target.query:
                auth = self.headers.get("Authorization", "")
                if not auth.startswith("Bearer "):
                    raise Rejected
                self.finish_response(200, self.server.redeem_identity(auth[7:]))
                return
            self.finish_response(404)
        except (ValueError, Rejected):
            self.finish_response(401, {"error": "invalid_request"})
        except (OSError, ProfileStorageError) as error:
            print(f"Rocket.Chat browser handshake failed ({type(error).__name__})", file=sys.stderr)
            self.finish_response(502, {"error": "temporarily_unavailable"})

    def do_POST(self):
        if self.path != "/auth/osai/token":
            self.finish_response(404)
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if (
                not 0 < length <= 8192
                or self.headers.get_content_type() != "application/x-www-form-urlencoded"
                or self.headers.get("Transfer-Encoding")
            ):
                raise Rejected
            params = parameters(
                self.rfile.read(length).decode(),
                ("grant_type", "code", "client_id", "client_secret", "redirect_uri", "code_verifier"),
            )
            if (
                params["grant_type"] != "authorization_code"
                or params["client_id"] != self.server.client_id
                or not hmac.compare_digest(params["client_secret"].encode(), self.server.secret)
                or params["redirect_uri"] != self.server.redirect_uri
            ):
                raise Rejected
        except (ValueError, Rejected):
            self.finish_response(400, {"error": "invalid_request"})
            return
        try:
            ticket = self.server.issue_identity(params)
        except Rejected:
            self.finish_response(400, {"error": "invalid_grant"})
            return
        except (OSError, ValueError, KeyError, TypeError, ProfileStorageError) as error:
            print(f"Mattermost identity exchange failed ({type(error).__name__})", file=sys.stderr)
            self.finish_response(502, {"error": "temporarily_unavailable"})
            return
        self.finish_response(
            200, {"access_token": ticket, "token_type": "Bearer", "expires_in": 60}
        )


if __name__ == "__main__":
    with Adapter() as adapter:
        threading.Thread(target=adapter.profiles.run, daemon=True).start()
        adapter.serve_forever()
