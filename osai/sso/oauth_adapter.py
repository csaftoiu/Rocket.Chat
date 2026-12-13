"""Rocket.Chat's side of the shared OSAI sign-in: a standard OAuth provider shim and the native app's access gate.

Rocket.Chat's stock Custom OAuth client (service "osai") talks to this adapter as its provider; the adapter forwards
the browser to Mattermost's /oauth/authorize with prompt=none and Rocket.Chat's own PKCE challenge, redeems the
code server-side, revokes the Mattermost token at once and hands Rocket.Chat only the immutable Mattermost id, the
username and the display name.

Gate: nginx asks /auth/osai/gate (auth_request) before every native request and WebSocket upgrade. A browser passes
only with a gate cookie bound to the Mattermost session grant of its own last sign-in trip (so to one immutable
Mattermost user); Rocket.Chat session tokens the browser held before that trip are refused under it (only digests are
kept; no token is sent anywhere). Mattermost's profile feed ends gates: an ended grant ends that browser's gate, a
deactivated user all of theirs, and the connection proxy (wsproxy/proxy.cjs) then closes exactly those gates'
open connections. Sooner still, a gate refuses requests once the browser's shared sign-in hint (osai_s, cleared by
the provider's sign-out) differs from the one its trip landed with. The adapter holds no database credential and changes nothing in Rocket.Chat.

Not established: which Rocket.Chat session belongs to the gate's Mattermost user. Rocket.Chat Community offers no
supported way for a proxy to learn that without replaying the session's own token or a privileged account.
"""

import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import parse_qs, parse_qsl, quote, unquote, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

RESERVED_USERS = {"rcadmin", "rocket.cat", "osai-sync"}
# The page a sign-in trip returns to stays in the tab that made the trip (sessionStorage), never in a cookie that
# other tabs share: session.js takes it once at Rocket.Chat's OAuth landing, at most this long after the trip began.
RETURN_KEY = "osai.return"
USER_AGENT = "OSAIDefense-RocketChat-SSO/1.0"  # every request this adapter makes (Mattermost and the connection proxy)
# Pages never remembered (session.js refuses them too, with the same patterns): sign-in, API and transport paths,
# the public reader, and any page carrying a login or session credential. Dot segments are refused outright.
REFUSED_PATH = re.compile(
    r"^\/(?:auth|oauth|_oauth|api|sockjs|websocket|__meteor__|file-upload|avatar|public)(?:[/?#]|$)", re.I)
REFUSED_PARAMETER = re.compile(r"^(?:loginCode|loginClient|resumeToken|rc_token|rc_uid)$", re.I)
# One native OAuth trip per browser at a time: Rocket.Chat keeps a single pending OAuth state in its session cookie, so
# a second tab's trip would void the first one's callback. localStorage osai.trip holds only a timestamp: "<ms>" while
# a trip runs (claimed under a Web Lock where available, so two tabs cannot both claim it; the claiming tab keeps its
# own copy in sessionStorage, so its Mattermost continuation is the same trip), "done:<ms>" once a tab
# landed signed in (session.js). A tab finding a trip under way waits, at most ONE_TRIP_WAIT_MS, with a visible
# status: if the other trip lands, it opens its own page (the gate and session.js decide who is signed in, never
# this key); if it fails or is abandoned, it runs its own trip. Without storage it runs its own trip at once.
ONE_TRIP_WAIT_MS = 12000
ONE_TRIP = (
    '(function(){var K="osai.trip",B=%d,t0=Date.now();'
    'function go(){location.replace("/oauth/osai")}'
    'function decide(){var v=localStorage.getItem(K)||"",d=v.indexOf("done:")===0,at=+(d?v.slice(5):v)||0,n=Date.now(),'
    'mine=sessionStorage.getItem(K);if(d&&at>=t0)return"joined";'
    'if(!d&&at>0&&String(at)!==mine&&n>=at&&B>n-at&&B>n-t0)return"busy";'
    'localStorage.setItem(K,String(n));sessionStorage.setItem(K,String(n));return"claimed"}'
    # The waiting tab opens /home and session.js takes it there as a landing: its own page (osai.return) under the
    # same checks, through Rocket.Chat's router once the session is confirmed.
    'function back(){try{sessionStorage.setItem("osai.joined",String(Date.now()))}catch(e){}location.replace("/home")}'
    'function show(){document.getElementById("osai-wait").textContent="Finishing your sign-in in another tab…"}'
    'function step(){var p;try{p=navigator.locks?navigator.locks.request(K,decide):Promise.resolve(decide())}'
    'catch(e){p=Promise.reject(e)}'
    'p.then(null,function(){return"claimed"}).then(function(r){if(r==="claimed")go();else if(r==="joined")back();'
    'else{show();setTimeout(step,250)}})}'
    'step()})()' % ONE_TRIP_WAIT_MS)
TRIP_COOKIE = "osai_trip"
PENDING_COOKIE = "__Host-osai_pending"
GATE_COOKIE = "__Host-osai_gate"
HINT_COOKIE = "osai_s"  # the shared identity's sign-in hint (Domain=osaid.io), cleared by its sign-out
FEED_SECONDS = 15
# Rocket.Chat login tokens live one day (Accounts_LoginExpiration); a gate never outlives that.
GATE_SECONDS = 24 * 3600


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *_):
        return None


class Rejected(Exception):
    pass


def parameters(query, required, optional=()):
    result = parse_qs(query, keep_blank_values=True, max_num_fields=16)
    if not set(required) <= result.keys() or result.keys() - set(required) - set(optional):
        raise Rejected
    if any(len(values) != 1 or not values[0] for values in result.values()):
        raise Rejected
    return {key: values[0] for key, values in result.items()}


def cookies(header):
    jar = {}
    for part in (header or "").split(";"):
        name, _, value = part.strip().partition("=")
        jar.setdefault(name, value)
    return jar


def digest(token):
    return hashlib.sha256(token.encode()).hexdigest() if token else None


class Gate:
    """One browser's provider login: the Mattermost session grant behind its last sign-in trip."""

    def __init__(self, grant, mm_user_id, earlier, hint):
        self.grant, self.mm_user_id, self.expires = grant, mm_user_id, time.monotonic() + GATE_SECONDS
        self.earlier = earlier  # digests of Rocket.Chat tokens this browser held before the trip
        # Digest of the shared sign-in hint (osai_s) the trip landed with. The provider clears it on sign-out in the
        # browser, so a request without it is refused at once, before the feed ends the grant. Revocation only:
        # the hint never opens or extends a gate.
        self.hint = hint


class Adapter(ThreadingHTTPServer):
    def __init__(self):
        self.origin = os.environ["OSAI_ROCKET_ORIGIN"].rstrip("/")
        self.chat = os.environ["OSAI_CHAT_URL"].rstrip("/")
        self.auth = os.environ["OSAI_AUTH_URL"].rstrip("/")
        self.backend = os.environ["OSAI_CHAT_BACKEND_URL"].rstrip("/")
        self.client_id = os.environ["OSAI_ROCKET_CLIENT_ID"]
        self.secret = os.environ["OSAI_ROCKET_CLIENT_SECRET"].encode()
        self.mattermost_id = os.environ["OSAI_SSO_CLIENT_ID"]
        self.mattermost_secret = os.environ["OSAI_SSO_CLIENT_SECRET"]
        self.connections = os.environ.get("OSAI_ROCKET_WSPROXY_CONTROL_URL")
        # Private bootstrap: the Worker admits only its fixed operator REST calls carrying the bootstrap token.
        self.bootstrap = os.environ.get("OSAI_ROCKET_PRIVATE_BOOTSTRAP") == "true"
        self.redirect_uri = self.origin + "/_oauth/osai"
        # The sign-in page: the shared bar (signed out) and theme inline, so its first paint is the bar and a status.
        theme = Path(os.environ["OSAI_ROCKET_THEME_CSS"]).read_text()
        if re.search(r"</", theme):
            raise ValueError("Unexpected markup in the theme")
        self.signin_page = (
            '<!doctype html><meta charset="utf-8"><meta name="color-scheme" content="light">'
            '<meta name="viewport" content="width=device-width, initial-scale=1"><title>Signing in</title>'
            '<noscript><meta http-equiv="refresh" content="0;url=/oauth/osai"></noscript>'
            f'<style>{theme}body{{margin:0;background:var(--osai-ivory)}}#osai-wait{{margin:0;'
            'padding:calc(var(--osai-bar-h) + 1rem) clamp(1.1rem,0.6rem + 2.4vw,2.5rem) 0;'
            'color:var(--osai-navy-900);font:600 .875rem/1.55 var(--osai-sans)}</style>'
            f'<body>{os.environ["OSAI_ROCKET_SIGNIN_BAR"]}<p id="osai-wait" role="status">Signing in…</p>')
        self.lock = threading.Lock()
        self.tickets = {}
        self.gates = {}
        self.trips = {}  # OAuth state -> (expiry, digests of the Rocket.Chat tokens presented when the trip began)
        self.ready = threading.Event()
        self.opener = build_opener(NoRedirect())
        super().__init__((os.environ.get("OSAI_ROCKET_ADAPTER_HOST", "127.0.0.1"),
                          int(os.environ["OSAI_ROCKET_ADAPTER_PORT"])), Handler)

    def fetch_json(self, url, headers, data=None, method=None, missing=()):
        # Names this client truthfully: the provider's edge refuses urllib's default identifier (Cloudflare 1010).
        headers = {"Accept": "application/json", "User-Agent": USER_AGENT, **headers}
        if isinstance(data, dict):
            data = urlencode(data).encode()
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        try:
            with self.opener.open(Request(url, data=data, headers=headers, method=method), timeout=5) as response:
                body = response.read(65537)
        except HTTPError as error:
            error.close()
            if error.code in missing:
                return None
            raise
        if len(body) > 65536:
            raise ValueError("Response exceeds limit")
        return json.loads(body) if body.strip() else {}

    def call_chat(self, path, *, token=None, data=None, method=None, missing=()):
        if token:
            headers = {"Authorization": "Bearer " + token}
        elif data is None:
            basic = f"{self.mattermost_id}:{self.mattermost_secret}".encode()
            headers = {"Authorization": "Basic " + base64.b64encode(basic).decode()}
        else:
            headers = {}
        return self.fetch_json(self.backend + path, headers, data, method, missing)

    def issue_identity(self, params):
        token = self.call_chat("/oauth/access_token", data={
            **params, "client_id": self.mattermost_id, "client_secret": self.mattermost_secret,
        })["access_token"]
        if not isinstance(token, str) or not token:
            raise ValueError("Mattermost returned no access token")
        try:
            profile = self.call_chat("/api/v4/users/me", token=token)
        finally:
            # The Mattermost token is a full chat session: never keep it.
            self.call_chat("/api/v4/users/logout", token=token, method="POST")
        subject, username, nickname = profile["id"], profile["username"], profile["nickname"]
        if (profile["delete_at"] != 0 or not isinstance(subject, str) or not subject
                or not isinstance(username, str) or not username or username.casefold() in RESERVED_USERS
                or not isinstance(nickname, str)):
            raise Rejected
        identity = {"id": subject, "username": username, "name": nickname.strip() or username}
        ticket = secrets.token_urlsafe(32)
        now = time.monotonic()
        with self.lock:
            self.tickets = {key: value for key, value in self.tickets.items() if value[0] > now}
            if len(self.tickets) >= 1024:
                raise ValueError("Too many pending Rocket.Chat identities")
            self.tickets[ticket] = (now + 60, identity)
        return ticket

    def redeem_identity(self, ticket):
        with self.lock:
            pending = self.tickets.pop(ticket, None)
        if not pending or pending[0] <= time.monotonic():
            raise Rejected
        return pending[1]

    def begin_trip(self, state, earlier):
        now = time.monotonic()
        with self.lock:
            self.trips = {key: value for key, value in self.trips.items() if value[0] > now}
            if len(self.trips) >= 4096:
                raise ValueError("Too many pending sign-in trips")
            self.trips[state] = (now + 600, earlier)

    def open_gate(self, state, hint):
        """The grant Mattermost recorded for this browser's prompt=none authorization (single use)."""
        found = self.call_chat("/plugins/org.osaidefense.sso/api/v1/grant?" + urlencode({"state": state}),
                               missing=(404,))
        if found is None:
            return None
        grant, subject = found["grant"], found["mm_user_id"]
        if not isinstance(grant, str) or not grant or not isinstance(subject, str) or not subject:
            raise ValueError("Invalid Mattermost grant")
        key = secrets.token_urlsafe(32)
        now = time.monotonic()
        with self.lock:
            earlier = self.trips.pop(state, (0, frozenset()))[1]
            self.gates = {k: gate for k, gate in self.gates.items() if gate.expires > now}
            if len(self.gates) >= 65536:
                raise ValueError("Too many Rocket.Chat gates")
            self.gates[key] = Gate(grant, subject, earlier, hint)
        return key, subject

    def gate(self, key):
        with self.lock:
            gate = self.gates.get(key)
        return gate if gate and gate.expires > time.monotonic() else None

    def end_gates(self, grants=frozenset(), users=frozenset(), keys=frozenset()):
        with self.lock:
            ended = [key for key, gate in self.gates.items()
                     if key in keys or gate.grant in grants or gate.mm_user_id in users]
        if ended and self.connections:
            # Close exactly these logins' open connections (every other browser's stay up) before forgetting them,
            # so a failed notice is retried with the next feed read.
            self.fetch_json(self.connections + "/close", {"Content-Type": "application/json"},
                            json.dumps([digest(key) for key in ended]).encode(), "POST")
        with self.lock:
            for key in ended:
                self.gates.pop(key, None)
        return len(ended)

    def follow_feed(self):
        since = int(time.time() * 1000)
        while True:
            try:
                feed = self.call_chat(f"/plugins/org.osaidefense.sso/api/v1/profiles?since={since}")
                cursor = feed["cursor"]
                if type(cursor) is not int or cursor < since:
                    raise ValueError("Invalid Mattermost profile feed")
                self.end_gates({item["grant"] for item in feed["ended_sessions"]},
                               {item["mm_user_id"] for item in feed["users"] if item["active"] is not True})
                since = cursor
                self.ready.set()
            except (OSError, ValueError, KeyError, TypeError) as error:
                status = f" {error.code}" if isinstance(error, HTTPError) else ""  # the status only, never the body
                print(f"Mattermost profile feed failed ({type(error).__name__}{status})", file=sys.stderr)
            time.sleep(FEED_SECONDS)


class Handler(BaseHTTPRequestHandler):
    COOKIE_FLAGS = "; Path=/; Secure; SameSite=Lax"

    # Request lines and upstream exception bodies may contain OAuth credentials.
    def log_message(self, *_):
        pass

    def reply(self, status, payload=None, location=None, cookies=(), headers=(), html=None):
        body = json.dumps(payload).encode() if payload is not None else (html or "").encode()
        self.send_response(status)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        if location:
            self.send_header("Location", location)
        for cookie in cookies:
            self.send_header("Set-Cookie", cookie)
        for name, value in headers:
            self.send_header(name, value)
        if body:
            self.send_header("Content-Type", "application/json" if payload is not None else "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def return_target(self, value):
        if not value:
            return self.server.origin + "/home"
        if len(value) > 2048 or any(ord(c) < 33 or ord(c) == 127 for c in value) or "\\" in value:
            raise Rejected
        url = urlsplit(value)
        if url.username is not None or url.password is not None or f"{url.scheme}://{url.netloc}" != self.server.origin:
            raise Rejected
        return value

    def query_return(self, query):
        return self.return_target(parameters(query, ("return",))["return"] if query else "")

    def gate(self, jar):
        """nginx auth_request: 204 lets the request through; 401 refuses it, with X-OSAI-Location for page loads."""
        server = self.server
        if server.bootstrap:
            return self.reply(204)
        gate = server.gate(jar.get(GATE_COOKIE))
        if gate is not None and gate.hint and digest(jar.get(HINT_COOKIE)) != gate.hint:
            gate = None  # signed out of the shared session in this browser
        if gate is None and jar.get(PENDING_COOKIE):
            opened = server.open_gate(unquote(jar[PENDING_COOKIE]), digest(jar.get(HINT_COOKIE)))
            if opened:
                key, subject = opened
                # The landing of a sign-in trip. Expiring Rocket.Chat's session cookies (local storage is untouched)
                # lets the page load and redeem the trip's login; the earlier token stays refused under this gate.
                expired = "=; Max-Age=0; Path=/"
                return self.reply(204, headers=(
                    ("X-OSAI-User", subject),
                    ("X-OSAI-Cookie-1", f"{GATE_COOKIE}={key}; HttpOnly{self.COOKIE_FLAGS}"),
                    ("X-OSAI-Cookie-2", "rc_uid" + expired), ("X-OSAI-Cookie-3", "rc_token" + expired)))
        if gate is not None and digest(jar.get("rc_token")) in gate.earlier:
            gate = None  # a Rocket.Chat session from before this provider login
        if gate is not None:
            # nginx passes it to Rocket.Chat as X-OSAI-Provider-User: the only provider user the request may act as.
            return self.reply(204, headers=(("X-OSAI-User", gate.mm_user_id),))
        location = ()
        if self.headers.get("X-OSAI-Navigate") == "navigate" and self.headers.get("X-OSAI-Method") == "GET":
            target = server.origin + self.headers.get("X-OSAI-URI", "/")
            # Without the shared hint a silent trip is unlikely to succeed and costs Rocket.Chat's per-address OAuth
            # budget: go to the shared sign-in, which continues at once for a signed-in browser (and sets the hint).
            # The bare origin (every site's "Rocket.Chat" link) shows a signed-out visitor the public reader, as before.
            if not jar.get(HINT_COOKIE) and self.headers.get("X-OSAI-URI") == "/":
                location = (("X-OSAI-Location", "/public/"),)
            else:
                route = "/auth/osai/login?" if jar.get(HINT_COOKIE) else "/auth/osai/signin?"
                location = (("X-OSAI-Location", route + urlencode({"return": target, "fragment": "browser"})),)
        self.reply(401, headers=location)

    def do_GET(self):
        target = urlsplit(self.path)
        server = self.server
        jar = cookies(self.headers.get("Cookie"))
        try:
            if target.path == "/auth/osai/gate" and not target.query:
                self.gate(jar)
            elif target.path == "/auth/osai/signin":
                # The one shared sign-in page, which comes back through /auth/osai/login to the exact page.
                query = parameters(target.query, (), ("return", "fragment", "continue")) if target.query else {}
                if query.get("continue") == "1":
                    back = {"continue": "1"}  # the same trip again: the tab keeps the page it began from
                else:
                    back = {"return": self.return_target(query.get("return", ""))}
                    if query.get("fragment") == "browser":
                        back["fragment"] = "browser"  # a refused page load's fragment, which the redirects carry
                login = f"{server.origin}/auth/osai/login?" + urlencode(back)
                self.reply(302, location=f"{server.auth}/sso/signin?" + urlencode({"return": login}),
                           cookies=(f"{TRIP_COOKIE}=; Max-Age=0{self.COOKIE_FLAGS}",))
            elif target.path == "/auth/osai/signout":
                # This browser's gate ends now; the shared sign-out then ends the provider session everywhere.
                destination = self.query_return(target.query)
                try:
                    server.end_gates(keys={jar.get(GATE_COOKIE)})
                except OSError:
                    print("Rocket.Chat connection close failed", file=sys.stderr)  # the feed ends it shortly
                self.reply(302, location=f"{server.auth}/sso/signout?" + urlencode({"return": destination}),
                           cookies=(f"{GATE_COOKIE}=; Max-Age=0; HttpOnly{self.COOKIE_FLAGS}",))
            elif target.path == "/auth/osai/required":
                # Mattermost answered prompt=none with login_required: show the shared sign-in, then continue this
                # tab's trip (its page stays as remembered).
                login = f"{server.origin}/auth/osai/login?continue=1"
                self.reply(302, location=f"{server.auth}/sso/signin?" + urlencode({"return": login}),
                           cookies=(f"{TRIP_COOKIE}=; Max-Age=0{self.COOKIE_FLAGS}",))
            elif target.path == "/auth/osai/login":
                # Remember the page in this tab for the logged-in script, then run Rocket.Chat's own OAuth login. At
                # most two automatic trips a minute: a third means sign-in cannot complete, and it never loops.
                query = parameters(target.query, (), ("return", "fragment", "continue")) if target.query else {}
                again = query.get("continue") == "1"
                destination = None if again else self.return_target(query.get("return", ""))
                trips = jar.get(TRIP_COOKIE)
                if trips == "2":
                    retry = "/auth/osai/signin?" + urlencode({"continue": "1"} if again else {"return": destination})
                    self.reply(403, html=(
                        '<!doctype html><meta charset="utf-8"><title>Sign-in incomplete</title>'
                        "<p>Rocket.Chat could not complete your OSAI Defense sign-in. "
                        f'<a href="{retry.replace("&", "&amp;")}">Sign in again</a></p>'))
                    return
                counted = (f"{TRIP_COOKIE}={'2' if trips == '1' else '1'}; Max-Age=60{self.COOKIE_FLAGS}",)
                # Every trip passes this page (the site background only, plus a status line while another tab's trip
                # finishes, ONE_TRIP). A refused page load may carry a fragment only the
                # browser holds, which Rocket.Chat's own login drops: it joins the remembered page here. A new trip
                # first drops any earlier page (so a failed write leaves none), then stores only a safe one.
                remember = ""
                if not again:
                    url = urlsplit(destination)
                    safe = not (REFUSED_PATH.match(url.path) or re.search(r"/(?:\.|%2e)", url.path, re.I)
                                or any(REFUSED_PARAMETER.match(k) for k, _ in parse_qsl(url.query, True)))
                    store = ""
                    if safe:
                        hash_too = query.get("fragment") == "browser" and "#" not in destination
                        page = json.dumps(destination) + ("+location.hash" if hash_too else "")
                        store = (rf"var to={page};if(2048>=to.length&&!/[\s\\\u0000-\u001f\u007f]/.test(to))"
                                 f"sessionStorage.setItem(k,JSON.stringify({{to:to,at:Date.now()}}))")
                    remember = f"try{{var k={json.dumps(RETURN_KEY)};sessionStorage.removeItem(k);{store}}}catch(e){{}}"
                carry = (remember + ONE_TRIP).replace("<", "\\u003c")
                self.reply(200, cookies=counted, html=server.signin_page + f'<script>{carry}</script>')
            elif target.path == "/auth/osai/authorize":
                params = parameters(target.query, ("response_type", "client_id", "redirect_uri", "state"),
                                    ("code_challenge", "code_challenge_method", "scope", "prompt"))
                if (params["response_type"] != "code" or params["client_id"] != server.client_id
                        or params["redirect_uri"] != server.redirect_uri
                        or params.get("code_challenge_method") != "S256" or not params.get("code_challenge")):
                    raise Rejected
                params.pop("scope", None)
                # Never show a page here: no active shared session comes back as error=login_required.
                params["prompt"] = "none"
                params["client_id"] = server.mattermost_id
                server.begin_trip(params["state"], frozenset(filter(None, (digest(jar.get("rc_token")),))))
                self.reply(302, location=f"{server.chat}/oauth/authorize?" + urlencode(params), cookies=(
                    f"{PENDING_COOKIE}={quote(params['state'], safe='')}; Max-Age=600; HttpOnly{self.COOKIE_FLAGS}",))
            elif target.path == "/auth/osai/identity" and not target.query:
                auth = self.headers.get("Authorization", "")
                if not auth.startswith("Bearer "):
                    raise Rejected
                self.reply(200, server.redeem_identity(auth[7:]))
            elif target.path == "/auth/osai/ready" and not target.query:
                # Native routes open only once gates can be ended: the first profile feed read since start.
                self.reply(200 if server.ready.is_set() else 503)
            else:
                self.reply(404)
        except (ValueError, Rejected):
            self.reply(401, {"error": "invalid_request"})
        except (OSError, KeyError, TypeError) as error:
            print(f"Rocket.Chat gate check failed ({type(error).__name__})", file=sys.stderr)
            self.reply(503)

    def do_POST(self):
        if self.path != "/auth/osai/token":
            self.reply(404)
            return
        server = self.server
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if (not 0 < length <= 8192 or self.headers.get_content_type() != "application/x-www-form-urlencoded"
                    or self.headers.get("Transfer-Encoding")):
                raise Rejected
            params = parameters(self.rfile.read(length).decode(),
                                ("grant_type", "code", "client_id", "client_secret", "redirect_uri", "code_verifier"))
            if (params["grant_type"] != "authorization_code" or params["client_id"] != server.client_id
                    or not hmac.compare_digest(params["client_secret"].encode(), server.secret)
                    or params["redirect_uri"] != server.redirect_uri):
                raise Rejected
        except (ValueError, Rejected):
            self.reply(400, {"error": "invalid_request"})
            return
        try:
            ticket = server.issue_identity(params)
        except Rejected:
            self.reply(400, {"error": "invalid_grant"})
            return
        except (OSError, ValueError, KeyError, TypeError) as error:
            print(f"Mattermost identity exchange failed ({type(error).__name__})", file=sys.stderr)
            self.reply(502, {"error": "temporarily_unavailable"})
            return
        self.reply(200, {"access_token": ticket, "token_type": "Bearer", "expires_in": 60})


def main():
    with Adapter() as adapter:
        threading.Thread(target=adapter.follow_feed, daemon=True).start()
        adapter.serve_forever()


if __name__ == "__main__":
    main()
