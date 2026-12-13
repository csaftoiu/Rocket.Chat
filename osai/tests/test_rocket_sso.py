"""Adapter and reader checks against in-process fakes. Run: python3 -m unittest discover -s osai/tests"""
import json
import os
import hashlib
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import Request, build_opener

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "sso"), str(ROOT / "public-reader"), str(ROOT / "cloudflare")]
import oauth_adapter  # noqa: E402
import start  # noqa: E402
import reader  # noqa: E402

ORIGIN = "https://chat.osaid.io"
ADA, BOB = "a" * 26, "b" * 26
open_url = build_opener(oauth_adapter.NoRedirect()).open


def serve(server):
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return f"http://127.0.0.1:{server.server_address[1]}"


def fetch(url, data=None, headers=None):
    try:
        with open_url(Request(url, data=data, headers=headers or {}), timeout=5) as response:
            return response.status, response.headers, response.read()
    except HTTPError as error:
        with error:
            return error.code, error.headers, error.read()


class Fake(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def answer(self, payload, status=200):
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class FakeMattermost(Fake):
    profile = {"id": ADA, "username": "ada", "nickname": " Ada L ", "delete_at": 0}
    grants = {}
    logouts = []
    agents = set()

    def parse_request(self):
        ok = super().parse_request()
        self.agents.add(self.headers.get("User-Agent"))
        return ok

    def do_POST(self):
        body = parse_qs(self.rfile.read(int(self.headers["Content-Length"] or 0)).decode())
        if self.path == "/oauth/access_token":
            ok = body["client_id"] == ["mm-client"] and body["code_verifier"] == ["v" * 43]
            self.answer({"access_token": "mm-token"} if ok else {}, 200 if ok else 400)
        elif self.path == "/api/v4/users/logout":
            self.logouts.append(self.headers["Authorization"])
            self.answer({})

    def do_GET(self):
        url = urlsplit(self.path)
        if url.path == "/api/v4/users/me" and self.headers["Authorization"] == "Bearer mm-token":
            self.answer(self.profile)
        elif url.path == "/plugins/org.osaidefense.sso/api/v1/grant" and self.headers["Authorization"].startswith("Basic "):
            found = self.grants.pop(parse_qs(url.query)["state"][0], None)
            self.answer(found or {}, 200 if found else 404)
        else:
            self.answer({}, 404)


class FakeConnections(Fake):
    closed = []

    def do_POST(self):
        self.closed.extend(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
        self.answer({"closed": 1})


class AdapterTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.update({
            "OSAI_ROCKET_ORIGIN": ORIGIN, "OSAI_CHAT_URL": "https://mm.osaid.io", "OSAI_AUTH_URL": "https://auth.osaid.io",
            "OSAI_CHAT_BACKEND_URL": serve(ThreadingHTTPServer(("127.0.0.1", 0), FakeMattermost)),
            "OSAI_ROCKET_WSPROXY_CONTROL_URL": serve(ThreadingHTTPServer(("127.0.0.1", 0), FakeConnections)),
            "OSAI_ROCKET_CLIENT_ID": "rc-client", "OSAI_ROCKET_CLIENT_SECRET": "rc-secret",
            "OSAI_SSO_CLIENT_ID": "mm-client", "OSAI_SSO_CLIENT_SECRET": "mm-secret", "OSAI_ROCKET_ADAPTER_PORT": "0",
            "OSAI_ROCKET_THEME_CSS": str(ROOT / "theme" / "osai.css"),
            "OSAI_ROCKET_SIGNIN_BAR": start.site_bar({"OSAI_WWW_URL": "https://osaid.io", "OSAI_FORUM_URL":
                "https://forum.osaid.io", "OSAI_CHAT_URL": "https://mm.osaid.io", "OSAI_AUTH_URL": "https://auth.osaid.io"},
                False, signed_in=False),
        })
        cls.adapter = oauth_adapter.Adapter()
        cls.base = serve(cls.adapter)

    def token(self, secret="rc-secret", verifier="v" * 43):
        form = urlencode({"grant_type": "authorization_code", "code": "mm-code", "client_id": "rc-client",
                          "client_secret": secret, "redirect_uri": ORIGIN + "/_oauth/osai", "code_verifier": verifier})
        return fetch(self.base + "/auth/osai/token", form.encode(),
                     {"Content-Type": "application/x-www-form-urlencoded"})

    def gate(self, cookie="", navigate=False, uri="/channel/general"):
        headers = {"Cookie": cookie, "X-OSAI-URI": uri, "X-OSAI-Method": "GET"}
        if navigate:
            headers["X-OSAI-Navigate"] = "navigate"
        return fetch(self.base + "/auth/osai/gate", headers=headers)[:2]

    def open_gate(self, state, subject=ADA, grant="g1"):
        FakeMattermost.grants[state] = {"grant": grant, "mm_user_id": subject}
        status, headers = self.gate(f"__Host-osai_pending={state}")
        self.assertEqual(status, 204)
        return headers["X-OSAI-Cookie-1"].split(";")[0]

    def test_authorize_forwards_silently_with_rocket_pkce(self):
        query = urlencode({"response_type": "code", "client_id": "rc-client", "redirect_uri": ORIGIN + "/_oauth/osai",
                           "state": "s1", "code_challenge": "c" * 43, "code_challenge_method": "S256",
                           "scope": "openid", "prompt": "consent"})
        status, headers, _ = fetch(f"{self.base}/auth/osai/authorize?{query}")
        target = urlsplit(headers["Location"])
        self.assertEqual((status, target.netloc, target.path), (302, "mm.osaid.io", "/oauth/authorize"))
        params = {k: v[0] for k, v in parse_qs(target.query).items()}
        self.assertEqual((params["client_id"], params["prompt"], params["code_challenge"]), ("mm-client", "none", "c" * 43))
        self.assertNotIn("scope", params)
        self.assertTrue(headers["Set-Cookie"].startswith("__Host-osai_pending=s1;"))

    def test_token_and_identity_are_one_use_and_revoke_mattermost_token(self):
        self.assertEqual(self.token(secret="wrong")[0], 400)
        status, _, body = self.token()
        self.assertEqual(status, 200)
        ticket = json.loads(body)["access_token"]
        self.assertIn("Bearer mm-token", FakeMattermost.logouts)
        status, _, body = fetch(self.base + "/auth/osai/identity", headers={"Authorization": "Bearer " + ticket})
        self.assertEqual((status, json.loads(body)), (200, {"id": ADA, "username": "ada", "name": "Ada L"}))
        self.assertEqual(fetch(self.base + "/auth/osai/identity", headers={"Authorization": "Bearer " + ticket})[0], 401)
        # Token exchange, profile and logout all name the adapter (the provider's edge refuses urllib's default).
        self.assertEqual(FakeMattermost.agents, {"OSAIDefense-RocketChat-SSO/1.0"})

    def test_reserved_and_deleted_accounts_never_sign_in(self):
        for change in ({"username": "rocket.cat"}, {"delete_at": 1}):
            FakeMattermost.profile = {**FakeMattermost.profile, **change}
            try:
                self.assertEqual(self.token()[0], 400)
            finally:
                FakeMattermost.profile = {**FakeMattermost.profile, "username": "ada", "delete_at": 0}

    def test_sign_in_trip_returns_to_exact_page_and_never_loops(self):
        page = ORIGIN + "/channel/general?msg=1"
        status, headers, _ = fetch(f"{self.base}/auth/osai/signin?" + urlencode({"return": page}))
        shared = urlsplit(headers["Location"])
        self.assertEqual((status, shared.netloc, shared.path), (302, "auth.osaid.io", "/sso/signin"))
        login = parse_qs(shared.query)["return"][0]
        self.assertEqual(parse_qs(urlsplit(login).query)["return"][0], page)
        # The page is remembered in the tab (sessionStorage), never in a cookie other tabs share.
        status, headers, body = fetch(f"{self.base}/auth/osai/login?" + urlencode({"return": page}))
        body = body.decode()
        self.assertEqual((status, headers["Set-Cookie"].split("=")[0], headers["Cache-Control"]), (200, "osai_trip", "no-store"))
        self.assertIn('<script>try{var k="osai.return";sessionStorage.removeItem(k);var to="' + page + '";'
                      r'if(2048>=to.length&&!/[\s\\\u0000-\u001f\u007f]/.test(to))'
                      'sessionStorage.setItem(k,JSON.stringify({to:to,at:Date.now()}))}catch(e){}'
                      + oauth_adapter.ONE_TRIP + '</script>', body)
        self.assertNotIn("<", oauth_adapter.ONE_TRIP)  # escaped as \u003c, which would break the script
        # From the first paint: the shared bar (signed out) and a status, styled inline, nothing to load first.
        self.assertIn('<a href="https://forum.osaid.io/">Forum &amp; Wiki</a>', body)
        self.assertIn('<a href="/auth/osai/signin" data-osai="signin">Sign in</a></div></nav>'
                      '<p id="osai-wait" role="status">Signing in…</p><script>', body)
        self.assertIn(".osai-bar {", body)
        self.assertNotRegex(body, r"<link|<script src|@import")
        # A sign-in, API or reader page, or one carrying a credential, is never stored: only the earlier one is dropped.
        for sensitive in ("/api/v1/me", "/public/general", "/AUTH/osai/signout", "/./auth/x", "/%2e/api",
                          "/home?loginCode=a", "/channel/a?x=1&RC_Token=t", "/channel/a?rc%5Fuid=u"):
            body = fetch(f"{self.base}/auth/osai/login?" + urlencode({"return": ORIGIN + sensitive}))[2].decode()
            self.assertIn('try{var k="osai.return";sessionStorage.removeItem(k);}catch(e){}(function(){', body)
            self.assertNotIn("sessionStorage.setItem(k,", body)
        # The same patterns as session.js, which refuses them again at the landing.
        script = (Path(__file__).parents[1] / "sso" / "session.js").read_text()
        for pattern in (oauth_adapter.REFUSED_PATH, oauth_adapter.REFUSED_PARAMETER):
            self.assertIn(f"/{pattern.pattern}/i;", script)        # A refused page load: a fragment only the browser holds joins the remembered page.
        body = fetch(f"{self.base}/auth/osai/login?" + urlencode({"return": page + "<", "fragment": "browser"}))[2].decode()
        self.assertIn('+location.hash', body)
        self.assertNotIn("<\"", body)
        body = fetch(f"{self.base}/auth/osai/login?" + urlencode({"return": page + "#m1", "fragment": "browser"}))[2]
        self.assertNotIn(b"location.hash", body)
        # Mattermost's login_required continues the same trip: the tab keeps its page.
        status, headers, _ = fetch(f"{self.base}/auth/osai/required")
        login = parse_qs(urlsplit(headers["Location"]).query)["return"][0]
        self.assertEqual(login, ORIGIN + "/auth/osai/login?continue=1")
        body = fetch(f"{self.base}/auth/osai/login?continue=1")[2].decode()
        self.assertNotIn('var k="osai.return"', body)
        self.assertIn(oauth_adapter.ONE_TRIP, body)
        third = fetch(f"{self.base}/auth/osai/login?" + urlencode({"return": page}), headers={"Cookie": "osai_trip=2"})
        self.assertEqual(third[0], 403)
        again = fetch(f"{self.base}/auth/osai/login?continue=1", headers={"Cookie": "osai_trip=2"})[2].decode()
        self.assertIn('href="/auth/osai/signin?continue=1"', again)
        status, headers, _ = fetch(f"{self.base}/auth/osai/signin?continue=1")
        self.assertEqual(parse_qs(urlsplit(headers["Location"]).query)["return"][0], ORIGIN + "/auth/osai/login?continue=1")
        for bad in ("https://evil.example/", "https://forum.osaid.io/", ORIGIN + "\\x", "https://u@chat.osaid.io/"):
            self.assertEqual(fetch(f"{self.base}/auth/osai/login?" + urlencode({"return": bad}))[0], 401)

    def test_gate_needs_the_trip_grant_and_refuses_earlier_rocket_sessions(self):
        back = urlencode({"return": ORIGIN + "/channel/general", "fragment": "browser"})
        status, headers = self.gate(navigate=True)
        self.assertEqual((status, headers["X-OSAI-Location"]), (401, "/auth/osai/signin?" + back))  # no shared hint
        self.assertEqual(self.gate("osai_s=h0", navigate=True)[1]["X-OSAI-Location"], "/auth/osai/login?" + back)
        self.assertEqual(self.gate(navigate=True, uri="/")[1]["X-OSAI-Location"], "/public/")  # signed-out visitor
        self.assertEqual(self.gate("osai_s=h0", navigate=True, uri="/")[1]["X-OSAI-Location"],
                         "/auth/osai/login?" + urlencode({"return": ORIGIN + "/", "fragment": "browser"}))
        status, headers, _ = fetch(f"{self.base}/auth/osai/signin?{back}")
        login = parse_qs(urlsplit(headers["Location"]).query)["return"][0]
        self.assertEqual(urlsplit(login).query, back)
        self.assertNotIn("X-OSAI-Location", self.gate()[1])
        query = urlencode({"response_type": "code", "client_id": "rc-client", "redirect_uri": ORIGIN + "/_oauth/osai",
                           "state": "s2", "code_challenge": "c" * 43, "code_challenge_method": "S256"})
        fetch(f"{self.base}/auth/osai/authorize?{query}", headers={"Cookie": "rc_uid=U2; rc_token=tok-bob"})
        FakeMattermost.grants["s2"] = {"grant": "g2", "mm_user_id": ADA}
        status, headers = self.gate("__Host-osai_pending=s2; rc_uid=U2; rc_token=tok-bob")
        self.assertEqual((status, headers["X-OSAI-User"]), (204, ADA))  # the provider user Rocket.Chat must match
        self.assertNotIn("X-OSAI-Clear-Site-Data", headers)
        self.assertEqual((headers["X-OSAI-Cookie-2"], headers["X-OSAI-Cookie-3"]),
                         ("rc_uid=; Max-Age=0; Path=/", "rc_token=; Max-Age=0; Path=/"))
        gate = headers["X-OSAI-Cookie-1"].split(";")[0]
        self.assertEqual(self.gate(f"{gate}; rc_uid=U2; rc_token=tok-bob")[0], 401)  # held before the trip
        status, headers = self.gate(f"{gate}; rc_uid=U1; rc_token=tok-ada")
        self.assertEqual((status, headers["X-OSAI-User"]), (204, ADA))
        self.assertEqual(self.gate("__Host-osai_pending=s2")[0], 401)  # a grant opens one gate only

    def test_ended_grant_or_deactivation_closes_gates_and_connections(self):
        ada, bob, other = self.open_gate("s4", ADA, "g4"), self.open_gate("s5", BOB, "g5"), self.open_gate("s6", BOB, "g6")
        FakeConnections.closed.clear()
        self.assertEqual(self.adapter.end_gates({"g4"}, set()), 1)
        key = ada.split("=", 1)[1]
        self.assertEqual(FakeConnections.closed, [hashlib.sha256(key.encode()).hexdigest()])  # only that login's
        self.assertEqual([self.gate(c)[0] for c in (ada, bob, other)], [401, 204, 204])
        self.assertEqual(self.adapter.end_gates(set(), {BOB}), 2)
        self.assertEqual([self.gate(c)[0] for c in (bob, other)], [401, 401])

    def test_cleared_shared_hint_refuses_at_once_and_a_new_trip_reopens(self):
        FakeMattermost.grants["s8"] = {"grant": "g8", "mm_user_id": ADA}
        gate = self.gate("__Host-osai_pending=s8; osai_s=h1")[1]["X-OSAI-Cookie-1"].split(";")[0]
        self.assertEqual(self.gate(f"{gate}; osai_s=h1")[0], 204)
        self.assertEqual(self.gate(gate, navigate=True)[0], 401)  # the provider signed this browser out
        self.assertEqual(self.gate(f"{gate}; osai_s=h2")[0], 401)
        FakeMattermost.grants["s9"] = {"grant": "g9", "mm_user_id": ADA}
        self.assertEqual(self.gate(f"{gate}; __Host-osai_pending=s9; osai_s=h2")[0], 204)  # relogin lands
        self.assertEqual(self.gate("__Host-osai_pending=s10")[0], 401)  # a hint alone opens nothing
        self.assertEqual(self.gate("osai_s=h2")[0], 401)

    def test_sign_out_ends_this_browser_gate(self):
        gate = self.open_gate("s7", ADA, "g7")
        status, headers, _ = fetch(f"{self.base}/auth/osai/signout?" + urlencode({"return": ORIGIN + "/home"}),
                                   headers={"Cookie": gate})
        self.assertEqual((status, urlsplit(headers["Location"]).path), (302, "/sso/signout"))
        self.assertEqual(self.gate(gate)[0], 401)


class FakeCursor(list):
    def sort(self, *_):
        return self

    def skip(self, _):
        return self

    def limit(self, _):
        return self


class FakeReader:
    room_doc = {"_id": "R1", "name": "general"}

    def enabled(self):
        return True

    def room(self, _):
        return self.room_doc

    def history(self, *_):
        return FakeCursor()


class ReaderTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        server = ThreadingHTTPServer(("127.0.0.1", 0), reader.Handler)
        server.reader = FakeReader()
        server.origin, server.chat, server.auth = ORIGIN, "https://mm.osaid.io", "https://auth.osaid.io"
        server.website, server.forum = "https://osaid.io", "https://forum.osaid.io"
        cls.base = serve(server)

    def page(self, cookie=""):
        return fetch(self.base + "/public/channels/R1", headers={"Cookie": cookie})[2].decode()

    def test_shared_bar_and_native_link(self):
        os.environ["OSAI_ROCKET_GUEST_ONLY"] = "false"
        html = self.page()
        for site in ('href="https://osaid.io/">Website', 'href="https://forum.osaid.io/">Forum &amp; Wiki',
                     'href="https://mm.osaid.io/">Mattermost', 'href="https://chat.osaid.io/" aria-current="page">'):
            self.assertIn(site, html)
        self.assertIn('href="https://auth.osaid.io/sso/signin?return=https%3A%2F%2Fchat.osaid.io%2Fpublic%2Fchannels%2FR1"',
                      html)
        self.assertIn('href="/channel/general">Open in Rocket.Chat', html)
        signed_in = self.page("x=1; osai_s=abc")
        self.assertIn(">Account<", signed_in)
        self.assertIn("/sso/signout?return=", signed_in)
        self.assertNotIn(">Sign in<", signed_in)
        os.environ["OSAI_ROCKET_GUEST_ONLY"] = "true"
        self.assertNotIn("Open in Rocket.Chat", self.page())


if __name__ == "__main__":
    unittest.main()
