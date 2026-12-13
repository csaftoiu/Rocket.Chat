"""Supervise Rocket and its support processes without sharing their credentials."""
import json
import os
import re
import signal
import secrets
import ssl
import subprocess
import sys
import time
from contextlib import suppress
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

BASE = Path("/opt/osai")
APP = Path("/app/bundle/programs/server/app/app.js")  # Rocket.Chat's server application module
MONGO_ADDRESS = "localhost:27018"
MONGO_CLIENTS = {
    "MONGO_URL": "OSAI_ROCKET_MONGO_TLS_CLIENT_PEM",
    "OSAI_READER_MONGO_URL": "OSAI_READER_MONGO_TLS_CLIENT_PEM",
}
MONGO_CA = "OSAI_MONGO_TLS_CA_PEM"
UNSUPPORTED_TLS_OPTIONS = {
    "tlscafile", "tlscertificatekeyfile", "tlscertificatekeyfilepassword",
    "tlsinsecure", "tlsallowinvalidcertificates", "tlsallowinvalidhostnames",
    "tlsdisableocspendpointcheck", "tlsdisablecertificaterevocationcheck",
}


class StartupFailure(Exception):
    def __init__(self, code):
        self.code = code


def required(names):
    values = {name: os.environ[name] for name in names.split()}
    if not all(values.values()):
        raise ValueError("Empty service binding")
    return values


def mongo_tls_uri(uri, ca_path, client_path):
    target = urlsplit(uri)
    if target.scheme != "mongodb" or target.netloc.rsplit("@", 1)[-1] != MONGO_ADDRESS or target.fragment:
        raise ValueError("Invalid Mongo connection")
    options = []
    for key, value in parse_qsl(target.query, keep_blank_values=True, strict_parsing=True):
        normalized = key.casefold()
        if normalized == "directconnection" or normalized in UNSUPPORTED_TLS_OPTIONS:
            raise ValueError("Unsupported Mongo TLS URI option")
        if normalized in {"tls", "ssl"}:
            if value.casefold() != "true":
                raise ValueError("Mongo TLS must be enabled")
        else:
            options.append((key, value))
    replica_sets = [value for key, value in options if key.casefold() == "replicaset"]
    if len(replica_sets) != 1 or not replica_sets[0]:
        raise ValueError("A Mongo replica set is required")
    options.extend((("tls", "true"), ("tlsCAFile", ca_path), ("tlsCertificateKeyFile", client_path)))
    return urlunsplit(target._replace(query=urlencode(options)))


def configure_mongo_tls(directory):
    clients = MONGO_CLIENTS
    uris = required(" ".join(clients))
    pems = required(" ".join([MONGO_CA, *clients.values()]))
    ca = directory / "ca.pem"
    ca.write_text(pems[MONGO_CA])
    ca.chmod(0o600)
    certificates = set()
    for uri_name, pem_name in clients.items():
        path = directory / f"{uri_name.lower()}.pem"
        pem = pems[pem_name]
        begin, end = "-----BEGIN CERTIFICATE-----", "-----END CERTIFICATE-----"
        start = pem.index(begin)
        certificate = ssl.PEM_cert_to_DER_cert(pem[start:pem.index(end, start) + len(end)])
        if certificate in certificates:
            raise ValueError("Mongo clients require distinct certificates")
        certificates.add(certificate)
        path.write_text(pem)
        path.chmod(0o600)
        context = ssl.create_default_context(cafile=str(ca))
        context.load_cert_chain(str(path), password=b"")
        uris[uri_name] = mongo_tls_uri(uris[uri_name], ca, path)
    return uris


def access_client(directory):
    bindings = required("OSAI_MONGO_ACCESS_HOSTNAME OSAI_MONGO_ACCESS_CLIENT_ID OSAI_MONGO_ACCESS_CLIENT_SECRET")
    hostname = bindings["OSAI_MONGO_ACCESS_HOSTNAME"]
    if len(hostname) > 253 or not re.fullmatch(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]*", hostname):
        raise ValueError("Invalid Mongo Access hostname")
    argv = ["/usr/local/bin/cloudflared", "access", "tcp", "--hostname", hostname,
            "--url", "127.0.0.1:27018", "--loglevel", "disabled"]
    env = {
        "HOME": str(directory), "PATH": "", "BROWSER": "/bin/false",
        "TUNNEL_SERVICE_TOKEN_ID": bindings["OSAI_MONGO_ACCESS_CLIENT_ID"],
        "TUNNEL_SERVICE_TOKEN_SECRET": bindings["OSAI_MONGO_ACCESS_CLIENT_SECRET"],
    }
    return subprocess.Popen(argv, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, start_new_session=True)


def bootstrap_admin(users):
    """The active rcadmin from private bootstrap (README), if present. Stock Rocket.Chat makes the first account
    created on a workspace without one an admin (server/lib/auth/startup.ts) and, at each start, the oldest
    account (server/startup/initialData.ts): sign-in must never open before rcadmin exists."""
    return users.find_one({"username": "rcadmin", "type": "user", "active": True, "roles": "admin"}, {"_id": 1})


def check_mongo_route(uri, sign_in):
    from pymongo import MongoClient
    from pymongo.errors import PyMongoError

    try:
        # Validate discovery before allowing any application client to follow it.
        with MongoClient(uri, connect=False, directConnection=True, timeoutMS=15000) as client:
            info = client.admin.command("hello")
            users = client.get_default_database().users
            users.find_one({}, {"_id": 1})
            admin = bootstrap_admin(users) if sign_in else True
    except PyMongoError as error:
        raise StartupFailure(22 if error.timeout else 23) from None
    if (info.get("hosts") != [MONGO_ADDRESS] or info.get("me") != MONGO_ADDRESS
            or info.get("primary") != MONGO_ADDRESS or info.get("passives") or info.get("arbiters")):
        raise StartupFailure(24)
    if not admin:
        raise StartupFailure(32)


def stop_children(children):
    for child in children:
        with suppress(ProcessLookupError):
            os.killpg(child.pid, signal.SIGTERM)
    deadline = time.monotonic() + 8
    for child in children:
        with suppress(subprocess.TimeoutExpired):
            child.wait(timeout=max(0, deadline - time.monotonic()))
    for child in children:
        with suppress(ProcessLookupError):
            os.killpg(child.pid, signal.SIGKILL)
        child.wait()


def custom_scripts(public):
    """Rocket's stock custom scripts: load the shared session and bar script with this deployment's origins."""
    data = {"chat": public["OSAI_CHAT_URL"], "auth": public["OSAI_AUTH_URL"], "www": public["OSAI_WWW_URL"],
            "forum": public["OSAI_FORUM_URL"]}
    loader = (
        "if (!document.getElementById('osai-session')) {"
        " const s = document.createElement('script'); s.id = 'osai-session'; s.src = '/osai-theme/session.js';"
        f" Object.assign(s.dataset, {json.dumps(data)}); document.head.append(s);"
        " } else { window.osaiRocketSession?.check(); }\n"
    )
    scripts = BASE / "scripts"
    return {
        "OVERWRITE_SETTING_Custom_Script_Logged_Out": loader + (scripts / "custom-script-logged-out.js").read_text(),
        "OVERWRITE_SETTING_Custom_Script_Logged_In": loader + (scripts / "custom-script-logged-in.js").read_text(),
        "OVERWRITE_SETTING_Custom_Script_On_Logout": (scripts / "custom-script-on-logout.js").read_text(),
    }


def site_bar(public, guest_only, signed_in=True):
    """The shared site bar, served inside Rocket.Chat's first HTML so it shows from the first paint; session.js
    takes it over. Every native page passed the provider gate, so its account slot is the signed-in one; the
    adapter's sign-in page shows the signed-out one."""
    if guest_only:
        return ""
    sites = [(public["OSAI_WWW_URL"] + "/", "Website", ""), (public["OSAI_FORUM_URL"] + "/", "Forum &amp; Wiki", ""),
             (public["OSAI_CHAT_URL"] + "/", "Mattermost", ""), ("/", "Rocket.Chat", ' aria-current="page"')]
    account = [(public["OSAI_AUTH_URL"] + "/sso/account", "Account", ""),
               ("/auth/osai/signout", "Sign out", ' data-osai="signout"')] if signed_in else [
               ("/auth/osai/signin", "Sign in", ' data-osai="signin"')]
    links = lambda items: "".join(f'<a href="{href}"{extra}>{label}</a>' for href, label, extra in items)
    bar = (f'<nav class="osai-bar" aria-label="OSAI Defense sites"><div>{links(sites)}</div>'
           f"<div>{links(account)}</div></nav>")
    if re.search(r"['$\\]", bar):  # it goes into a single-quoted nginx string
        raise ValueError("Unexpected character in a site origin")
    return bar


def start(mongo, directory):
    guest_only = os.environ.get("OSAI_ROCKET_GUEST_ONLY") == "true"
    public = {}
    for file in ("common.env", "sso.env", "osaid.env"):
        for line in (BASE / "settings" / file).read_text().splitlines():
            if line and not line.startswith("#"):
                key, value = line.split("=", 1)
                public[key] = value
    for name in ("PATH", "HOME", "OSAI_ROCKET_URL", "OSAI_CHAT_URL", "OSAI_AUTH_URL", "OSAI_WWW_URL", "OSAI_FORUM_URL"):
        if name in os.environ:
            public[name] = os.environ[name]
    origin = public["OSAI_ROCKET_URL"]
    public["ROOT_URL"] = origin
    if not guest_only:
        # Rocket and the adapter are each other's only OAuth peers inside this container: a fresh pair per start.
        adapter = public | required("OSAI_SSO_CLIENT_ID OSAI_SSO_CLIENT_SECRET") | {
            "OSAI_ROCKET_CLIENT_ID": secrets.token_urlsafe(18),
            "OSAI_ROCKET_CLIENT_SECRET": secrets.token_urlsafe(32),
            "OSAI_ROCKET_ORIGIN": origin,
            "OSAI_FORUM_ORIGIN": public["OSAI_FORUM_URL"],
            "OSAI_WWW_ORIGIN": public["OSAI_WWW_URL"],
            "OSAI_CHAT_BACKEND_URL": os.environ.get("OSAI_CHAT_BACKEND_URL", public["OSAI_CHAT_URL"]),
            "OSAI_ROCKET_ADAPTER_HOST": "127.0.0.1",
            "OSAI_ROCKET_ADAPTER_PORT": "3200",
            "OSAI_ROCKET_WSPROXY_CONTROL_URL": "http://127.0.0.1:3301",
            # Its sign-in page shows the shared bar and theme from the first paint, with nothing to load first.
            "OSAI_ROCKET_SIGNIN_BAR": site_bar(public, False, signed_in=False),
            "OSAI_ROCKET_THEME_CSS": str(BASE / "theme" / "osai.css"),
        }
        connections = {"PATH": public["PATH"], "OSAI_ROCKET_WSPROXY_PORT": "3300",
                       "OSAI_ROCKET_WSPROXY_CONTROL_PORT": "3301"}
    reader = public | required(
        "OSAI_UPLOAD_BUCKET OSAI_UPLOAD_ENDPOINT OSAI_UPLOAD_REGION "
        "OSAI_READER_UPLOAD_ACCESS_KEY OSAI_READER_UPLOAD_SECRET_KEY"
    ) | {"OSAI_READER_MONGO_URL": mongo["OSAI_READER_MONGO_URL"]}
    rocket = public | {
        "MONGO_URL": mongo["MONGO_URL"],
        # The Worker sets X-Forwarded-For to the visitor's address; Rocket's per-address limits then apply per visitor.
        "HTTP_FORWARDED_COUNT": "1",
        "OVERWRITE_SETTING_theme-custom-css": (BASE / "theme" / "osai.css").read_text(),
        "OVERWRITE_SETTING_Site_Url": origin,
        "OVERWRITE_SETTING_FileUpload_Storage_Type": "AmazonS3",
        "OVERWRITE_SETTING_FileUpload_S3_Bucket": reader["OSAI_UPLOAD_BUCKET"],
        "OVERWRITE_SETTING_FileUpload_S3_BucketURL": reader["OSAI_UPLOAD_ENDPOINT"],
        "OVERWRITE_SETTING_FileUpload_S3_Region": reader["OSAI_UPLOAD_REGION"],
        "OVERWRITE_SETTING_FileUpload_S3_ForcePathStyle": "true",
        "OVERWRITE_SETTING_FileUpload_S3_Acl": "",
        "OVERWRITE_SETTING_FileUpload_S3_Proxy_Uploads": "true",
        "AWS_ACCESS_KEY_ID": os.environ["OSAI_UPLOAD_ACCESS_KEY"],
        "AWS_SECRET_ACCESS_KEY": os.environ["OSAI_UPLOAD_SECRET_KEY"],
        "AWS_REQUEST_CHECKSUM_CALCULATION": "WHEN_REQUIRED",
        "AWS_RESPONSE_CHECKSUM_VALIDATION": "WHEN_REQUIRED",
    }
    if guest_only:
        for key in list(rocket):
            if key.startswith("Accounts_OAuth_Custom_Osai"):
                del rocket[key]
        rocket["OVERWRITE_SETTING_Accounts_OAuth_Custom-Osai"] = "false"
        reader["OSAI_ROCKET_GUEST_ONLY"] = "true"
    else:
        # Stock merging matches only a user already linked to the same Mattermost id (username AND
        # services.osai.id), so it never takes over another account; it refreshes the display name at each sign-in.
        rocket.update({
            "OVERWRITE_SETTING_Accounts_OAuth_Custom-Osai": "true",
            "Accounts_OAuth_Custom_Osai_url": origin,
            "Accounts_OAuth_Custom_Osai_id": adapter["OSAI_ROCKET_CLIENT_ID"],
            "Accounts_OAuth_Custom_Osai_secret": adapter["OSAI_ROCKET_CLIENT_SECRET"],
            "OVERWRITE_SETTING_Accounts_OAuth_Custom-Osai-id": adapter["OSAI_ROCKET_CLIENT_ID"],
            "OVERWRITE_SETTING_Accounts_OAuth_Custom-Osai-secret": adapter["OSAI_ROCKET_CLIENT_SECRET"],
            "Accounts_OAuth_Custom_Osai_merge_users": "true",
            "OVERWRITE_SETTING_Accounts_OAuth_Custom-Osai-merge_users": "true",
            "OVERWRITE_SETTING_Accounts_OAuth_Custom-Osai-url": origin,
            # The adapter's gate holds a provider login for at most as long as a Rocket.Chat login token lives.
            "OVERWRITE_SETTING_Accounts_LoginExpiration": "1",
            # The patched server (rocket-patch/) accepts a login or login token only for the provider user the
            # gate vouches for in X-OSAI-Provider-User. Logins over the WebSocket see that header only with
            # Meteor's uws transport (glibc image from rocket-patch/image.sh); SockJS drops it.
            "OSAI_PROVIDER_IDENTITY": "required",
            "DDP_TRANSPORT": "uws",
            # The patched server's osai token exchange and identity read go straight to the adapter (127.0.0.1:3200,
            # above), not out through the public origin (rocket-patch/provider-identity.patch, customOAuth.ts).
            "OSAI_ROCKET_LOOPBACK_OAUTH": "true",
            **custom_scripts(public),
        })
    if os.environ.get("OSAI_ROCKET_PRIVATE_BOOTSTRAP") == "true":
        rocket["RC_DISABLE_STATISTICS_REPORTING"] = "true"
        if not guest_only:
            adapter["OSAI_ROCKET_PRIVATE_BOOTSTRAP"] = "true"
            del rocket["OSAI_PROVIDER_IDENTITY"]
    if rocket.get("OSAI_PROVIDER_IDENTITY") and not all(
            marker in APP.read_bytes() for marker in (b"OSAI_PROVIDER_IDENTITY", b"OSAI_ROCKET_LOOPBACK_OAUTH")):
        # Sign-in on a stock server would accept any account's token, and an older patch would send the token
        # exchange out through the public origin: never start either.
        raise ValueError("Sign-in needs the provider-identity Rocket.Chat build")
    for name in ("ADMIN_USERNAME", "ADMIN_NAME", "ADMIN_PASS", "NODE_EXTRA_CA_CERTS"):
        if name in os.environ:
            rocket[name] = os.environ[name]
    edge = Path(directory) / "nginx.conf"
    edge.write_text((BASE / "nginx.conf").read_text().replace("@OSAI_SITE_BAR@", site_bar(public, guest_only)))
    commands = [
        # Node directly, not the image's docker-entrypoint.sh: on Debian its /bin/sh (dash) drops the hyphenated
        # OVERWRITE_SETTING_* names, and the entrypoint only executes this command anyway.
        (["node", "--dns-result-order=ipv4first", "main.js"], rocket, 27),
        ([sys.executable, "-u", str(BASE / "reader" / "reader.py")], reader, 28),
        (
            ["nginx", "-e", "/dev/null", "-p", str(directory) + "/", "-c", str(edge), "-g", "daemon off;"],
            public,
            29,
        ),
    ]
    if not guest_only:
        commands.insert(1, ([sys.executable, "-u", str(BASE / "adapter.py")], adapter, 30))
        commands.insert(2, (["node", str(BASE / "wsproxy" / "proxy.cjs")], connections, 31))
    children = []

    def stop(*_):
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    try:
        try:
            tunnel = access_client(directory)
        except OSError:
            raise StartupFailure(21) from None
        children.append(tunnel)
        try:
            check_mongo_route(mongo["MONGO_URL"], sign_in=bool(rocket.get("OSAI_PROVIDER_IDENTITY")))
        except StartupFailure:
            if tunnel.poll() is not None:
                raise StartupFailure(25) from None
            raise
        if tunnel.poll() is not None:
            return 25
        streams = {"stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL} if guest_only else {}
        for argv, environment, _ in commands:
            try:
                children.append(subprocess.Popen(argv, env=environment, start_new_session=True, **streams))
            except OSError:
                raise StartupFailure(26) from None
        codes = [25, *(code for _, _, code in commands)]
        while True:
            for child, code in zip(children, codes):
                if child.poll() is not None:
                    return code
            time.sleep(0.25)
    finally:
        stop_children(children)


if __name__ == "__main__":
    try:
        with TemporaryDirectory(prefix="osai-mongo-") as directory:
            status = start(configure_mongo_tls(Path(directory)), Path(directory))
    except StartupFailure as error:
        status = error.code
    except (ValueError, KeyError, OSError):
        status = 20
    if status:
        print(f"Rocket startup stage {status}", file=sys.stderr)
    sys.exit(status)
