#!/usr/bin/env python3
"""Configure Rocket.Chat after start: OSAI look (custom CSS, sidebar footer, home page, logo, favicon),
the stock login scripts from osai/sso, and the profile-sync service user.

Usage (install.sh runs it):
  sudo cat <secrets>/<env>-app.env <secrets>/<env>-client.env | python3 -I provision.py <app url> <env file> <theme dir> <sso dir>
Reads ADMIN_USERNAME/ADMIN_PASS and OSAI_ROCKET_SYNC_USER/_PASSWORD from stdin (never printed);
site origins from the env file.
"""
import os
import html
import json
import sys
import urllib.error
import urllib.parse
import urllib.request
import uuid


def main():
    base, env_file, theme, sso = sys.argv[1].rstrip("/"), sys.argv[2], sys.argv[3], sys.argv[4]
    secrets = dict(l.split("=", 1) for l in sys.stdin.read().splitlines() if "=" in l)
    origins = dict(l.split("=", 1) for l in open(env_file).read().splitlines() if "=" in l and not l.startswith("#"))
    www, forum, chat = (html.escape(origins[k].rstrip("/"), quote=True) for k in ("OSAI_WWW_URL", "OSAI_FORUM_URL", "OSAI_CHAT_URL"))
    auth = {}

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
            with urllib.request.urlopen(req) as r:
                raw = r.read()
                return json.loads(raw) if raw.strip() else {}
        except urllib.error.HTTPError as e:
            if missing_ok and e.code in (400, 404):
                return None
            raise SystemExit(f"{method} {path.split('?')[0]}: HTTP {e.code} {e.read()[:300]!r}")

    me = call("login", {"user": secrets["ADMIN_USERNAME"], "password": secrets["ADMIN_PASS"]})["data"]
    auth.update({"X-User-Id": me["userId"], "X-Auth-Token": me["authToken"]})
    try:
        links = f'<a href="{www}/">Website</a><a href="{forum}/">Forum &amp; wiki</a><a href="{chat}/">Chat</a>'
        settings = {
            "theme-custom-css": open(f"{theme}/osai.css").read(),
            "Layout_Sidenav_Footer": (
                f'<div class="osai-sidenav"><a class="osai-brand" href="{www}/"><img src="/osai-theme/favicon.svg" alt="">OSAI Defense</a>'
                f"<nav>{links}</nav></div>"),
            "Layout_Home_Body": (
                '<div class="osai-home"><h2>OSAI Defense on Rocket.Chat</h2>'
                "<p>Public channels can be read without an account. To post, sign in with your OSAI Defense account: "
                "the same account as the website, the forum &amp; wiki, and chat.</p>"
                f'<div class="osai-links"><a href="/channel/general">Open #general</a><a href="/directory/channels">All channels</a>{links}</div></div>'),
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
        if info:  # created on an earlier install; its password never changes (stock forbids password edits here)
            call("users.update", {"userId": info["user"]["_id"], "data": {"roles": ["bot"], "active": True}})
        else:
            call("users.create", {"username": sync_user, "name": "OSAI profile sync", "email": f"{sync_user}@osai-sync.invalid",
                                  "password": sync_pw, "roles": ["bot"], "verified": True, "joinDefaultChannels": False,
                                  "requirePasswordChange": False, "sendWelcomeEmail": False})
        perms = {p["_id"]: p["roles"] for p in call("permissions.listAll", method="GET")["update"]}
        needed = ("edit-other-user-info", "edit-other-user-active-status")
        call("permissions.update", {"permissions": [
            {"_id": p, "roles": sorted(set(perms[p]) | {"bot"})} for p in needed]})
        # OSAI admin: the user linked to OSAI_ADMIN_MM_ID (found by install.sh); add admin, keep its other roles.
        admin_id = secrets.get("OSAI_ADMIN_RC_ID", "")
        if admin_id:
            user = call("users.info?userId=" + urllib.parse.quote(admin_id), method="GET")["user"]
            if user["username"] in ("rcadmin", "rocket.cat", sync_user):
                raise SystemExit("OSAI admin is linked to a reserved account")
            if "admin" not in user["roles"]:
                call("users.update", {"userId": admin_id, "data": {"roles": sorted(set(user["roles"]) | {"admin"})}})
            print("OSAI admin:", user["username"])
        else:
            print("OSAI admin not signed in yet; rerun install after their first sign-in")
        print("provisioned")
    finally:
        call("logout")


if __name__ == "__main__":
    main()
