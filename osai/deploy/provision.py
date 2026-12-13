#!/usr/bin/env python3
"""Configure Rocket.Chat after start: OSAI look (custom CSS, sidebar footer, home page, logo, favicon),
the stock login scripts from osai/sso, and the profile-sync service user.

Usage (install.sh runs it):
  sudo cat <secrets>/<env>-app.env <secrets>/<env>-client.env | python3 -I provision.py <app url> <env file> <theme dir> <sso dir>
  python3 -I provision.py --profile-sync-only <https origin> < <protected env map>
Reads ADMIN_USERNAME/ADMIN_PASS and OSAI_ROCKET_SYNC_USER/_PASSWORD from stdin.
Private mode also requires OSAI_ROCKET_BOOTSTRAP_TOKEN; the legacy mode reads site origins from its env file.
"""
import hashlib
import html
import os
import json
import sys
import urllib.error
import urllib.parse
import urllib.request
import uuid


def main():
    profile_sync_only = sys.argv[1:2] == ["--profile-sync-only"]
    base, *site_args = sys.argv[2:] if profile_sync_only else sys.argv[1:]
    base = base.rstrip("/")
    secrets = dict(l.split("=", 1) for l in sys.stdin.read().splitlines() if "=" in l)
    auth = {}
    open_request = urllib.request.urlopen
    if profile_sync_only:
        target = urllib.parse.urlsplit(base)
        if (target.path or target.query or target.fragment or target.username is not None
                or not target.hostname or (target.scheme != "https"
                and (target.scheme, target.hostname) != ("http", "127.0.0.1"))):
            raise SystemExit("Private provisioning requires an HTTPS origin or an isolated loopback fixture")
        if secrets["ADMIN_USERNAME"].casefold() == secrets["OSAI_ROCKET_SYNC_USER"].casefold():
            raise SystemExit("The administrator and sync usernames must be distinct")

        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *args, **kwargs):
                return None

        open_request = urllib.request.build_opener(NoRedirect).open
        auth["X-OSAI-Rocket-Bootstrap"] = secrets["OSAI_ROCKET_BOOTSTRAP_TOKEN"]

    def call(path, body=None, files=None, fields=None, method="POST", missing_ok=False):
        headers, data = dict(auth), None
        if files:
            boundary = uuid.uuid4().hex
            data = b"".join(
                f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"; filename="{fn}"\r\nContent-Type: {ct}\r\n\r\n'.encode() + c + b"\r\n"
                for k, (fn, c, ct) in files.items()) + b"".join(
                f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode()
                for k, v in (fields or {}).items()) + f"--{boundary}--\r\n".encode()
            headers["Content-Type"] = f"multipart/form-data; boundary={boundary}"
        elif body is not None:
            data, headers["Content-Type"] = json.dumps(body).encode(), "application/json"
        req = urllib.request.Request(base + "/api/v1/" + path, data=data, method=method, headers=headers)
        try:
            with open_request(req) as r:
                raw = r.read()
                return json.loads(raw) if raw.strip() else {}
        except urllib.error.HTTPError as e:
            if missing_ok and e.code in (400, 404):
                return None
            raise SystemExit(f"{method} {path.split('?')[0]}: HTTP {e.code}")

    me = call("login", {"user": secrets["ADMIN_USERNAME"], "password": secrets["ADMIN_PASS"]})["data"]
    # Admin writes ask for a second factor; rcadmin has none, so Rocket's stock fallback is its password's SHA-256.
    auth.update({"X-User-Id": me["userId"], "X-Auth-Token": me["authToken"], "x-2fa-method": "password",
                 "x-2fa-code": hashlib.sha256(secrets["ADMIN_PASS"].encode()).hexdigest()})
    try:
        if not profile_sync_only:
            env_file, theme, sso = site_args
            origins = dict(l.split("=", 1) for l in open(env_file).read().splitlines() if "=" in l and not l.startswith("#"))
            www, forum, chat = (html.escape(origins[k].rstrip("/"), quote=True) for k in ("OSAI_WWW_URL", "OSAI_FORUM_URL", "OSAI_CHAT_URL"))
            # The agreed four-site navigation, as on the other three sites.
            links = (f'<a href="{www}/">Website</a><a href="{forum}/">Forum &amp; Wiki</a>'
                     f'<a href="{chat}/">Mattermost</a><a href="/home">Rocket.Chat</a>')
            settings = {
                "theme-custom-css": open(f"{theme}/osai.css").read(),
                "Layout_Sidenav_Footer": (
                    f'<div class="osai-sidenav"><a class="osai-brand" href="{www}/"><img src="/osai-theme/favicon.svg" alt="">OSAI Defense</a>'
                    f"<nav>{links}</nav></div>"),
                "Layout_Home_Body": (
                    '<div class="osai-home"><h2>OSAI Defense on Rocket.Chat</h2>'
                    "<p>Public channels can be read without an account. To post, sign in with your OSAI Defense account: "
                    "the same account as the website, the forum &amp; wiki, and Mattermost.</p>"
                    f'<div class="osai-links"><a href="/public/" target="_blank" rel="noopener">Read public channels</a><a href="/channel/general">Open #general</a><a href="/directory/channels">All channels</a>{links}</div></div>'),
                "Layout_Home_Custom_Block_Visible": True,
            }
            # Stock custom scripts (Layout > Custom Scripts) owned by osai/sso.
            for key, name in (("Custom_Script_Logged_In", "logged-in"), ("Custom_Script_Logged_Out", "logged-out"),
                              ("Custom_Script_On_Logout", "on-logout")):
                path = f"{sso}/custom-script-{name}.js"
                settings[key] = open(path).read() if os.path.exists(path) else "//Add your script"
            for key, value in settings.items():
                call(f"settings/{key}", {"value": value})
            svg = open(f"{theme}/assets/favicon.svg", "rb").read()
            for asset in ("logo", "favicon"):
                call("assets.setAsset", files={"asset": ("osai.svg", svg, "image/svg+xml")}, fields={"assetName": asset})
        # Profile-sync service user: built-in bot role (custom roles are Premium-only), which gets exactly the two
        # permissions the sync needs. The adapter only touches users it linked to a Mattermost account.
        sync_user, sync_pw = secrets["OSAI_ROCKET_SYNC_USER"], secrets["OSAI_ROCKET_SYNC_PASSWORD"]
        info = call("users.info?username=" + urllib.parse.quote(sync_user), method="GET", missing_ok=True)
        def verify_bot_holder(expected_id, required=False):
            result = call("roles.getUsersInRole?role=bot&count=2", method="GET")
            holders = result.get("users")
            total = result.get("total")
            if not isinstance(holders, list) or type(total) is not int:
                raise SystemExit("Cannot verify all holders of the bot role")
            if total > 1:
                raise SystemExit("The bot role is already held by another account; no profile permissions granted")
            if total != len(holders):
                raise SystemExit("Cannot verify all holders of the bot role")
            if holders and (not expected_id or holders[0].get("_id") != expected_id):
                raise SystemExit("The bot role is already held by another account; no profile permissions granted")
            if required and total != 1:
                raise SystemExit("The sync account does not hold the bot role")

        sync_id = info["user"]["_id"] if info else None
        if profile_sync_only:
            verify_bot_holder(sync_id)
        if info:  # created on an earlier install; its password never changes (stock forbids password edits here)
            call("users.update", {"userId": sync_id, "data": {"roles": ["bot"], "active": True}})
        else:
            created = call("users.create", {"username": sync_user, "name": "OSAI profile sync",
                                           "email": f"{sync_user}@osai-sync.invalid", "password": sync_pw,
                                           "roles": ["bot"], "verified": True, "joinDefaultChannels": False,
                                           "requirePasswordChange": False, "sendWelcomeEmail": False})
            sync_id = created["user"]["_id"]
        if profile_sync_only:
            verify_bot_holder(sync_id, required=True)
        perms = {p["_id"]: p["roles"] for p in call("permissions.listAll", method="GET")["update"]}
        needed = ("edit-other-user-info", "edit-other-user-active-status")
        call("permissions.update", {"permissions": [
            {"_id": p, "roles": sorted(set(perms[p]) | {"bot"})} for p in needed]})
        print("provisioned")
    finally:
        call("logout")


if __name__ == "__main__":
    main()
