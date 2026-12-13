"""Public HTML views over Rocket.Chat 8.9's room, message and upload records."""
import errno
import os
import re
import shutil
import stat
from contextlib import contextmanager
from datetime import datetime
from html import escape
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlencode, urlsplit

from pymongo import MongoClient
from pymongo.errors import PyMongoError

ID = re.compile(r"[A-Za-z0-9._-]{1,128}")
EXTENSION = re.compile(r"[A-Za-z0-9_-]{1,32}")
PAGE_SIZE = 30
MAX_OFFSET = 30_000
PUBLIC_ROOM = {"t": "c", "archived": {"$ne": True}, "encrypted": {"$ne": True}}
VISIBLE = {"_hidden": {"$ne": True}, "t": None}
ROOM_FIELDS = {"name": 1, "fname": 1, "teamId": 1, "prid": 1}
MESSAGE_FIELDS = {"msg": 1, "u.name": 1, "u.username": 1, "ts": 1, "editedAt": 1,
                  "tcount": 1, "tmid": 1, "file": 1, "files": 1}
ASSETS = Path(__file__).parent
SHARED_SESSION = re.compile(r"(?:^|;)\s*osai_s=[^;\s]")


def valid_id(value):
    return isinstance(value, str) and value not in (".", "..") and ID.fullmatch(value) is not None


def channel_url(room_id):
    return f"/public/channels/{room_id}"


class Missing(Exception):
    pass


class StorageUnavailable(Exception):
    pass


class Reader:
    def __init__(self, database, uploads, objects=None):
        self.rooms = database["rocketchat_room"]
        self.messages = database["rocketchat_message"]
        self.uploads = database["rocketchat_uploads"]
        self.settings = database["rocketchat_settings"]
        self.teams = database["rocketchat_team"]
        self.upload_dir = uploads
        self.objects = objects

    def enabled(self):
        return self.settings.find_one({"_id": "Accounts_AllowAnonymousRead", "value": True}, {"_id": 1}) is not None

    def public(self, room):
        if not room or not valid_id(room["_id"]) or not room.get("name"):
            return False
        # Discussions inherit parent privacy. Published top-level channels are
        # the reader's scope. Team channels additionally require a public team.
        if room.get("prid"):
            return False
        team = room.get("teamId")
        return not team or self.teams.find_one({"_id": team, "type": 0}, {"_id": 1}) is not None

    def room(self, room_id):
        room = self.rooms.find_one({"_id": room_id, **PUBLIC_ROOM}, ROOM_FIELDS)
        if not self.enabled() or not self.public(room):
            raise Missing
        return room

    def message(self, room_id, message_id):
        match = self.messages.find_one({"_id": message_id, "rid": room_id, **VISIBLE}, MESSAGE_FIELDS)
        if not match:
            raise Missing
        return match

    def history(self, room_id, offset, thread_id=None):
        selection = {"rid": room_id, **VISIBLE, "tmid": thread_id}
        return list(self.messages.find(selection, MESSAGE_FIELDS)
                    .sort([("ts", -1), ("_id", -1)]).skip(offset).limit(PAGE_SIZE + 1))

    def attachment(self, room_id, message_id, file_id):
        self.room(room_id)
        post = self.message(room_id, message_id)
        if post.get("tmid"):
            root = self.message(room_id, post["tmid"])
            if root.get("tmid"):
                raise Missing
        if not any(file_id == file["_id"] for file in post_files(post)):
            raise Missing
        upload = self.uploads.find_one(
            {"_id": file_id, "rid": room_id, "store": {"$in": ["FileSystem:Uploads", "AmazonS3:Uploads"]} if self.objects else "FileSystem:Uploads",
             "complete": True, "uploading": {"$ne": True}},
            {"name": 1, "extension": 1, "size": 1, "store": 1, "AmazonS3.path": 1},
        )
        if not upload:
            raise Missing
        if upload["store"] == "AmazonS3:Uploads":
            key = upload.get("AmazonS3", {}).get("path", "")
            parts = key.split("/") if isinstance(key, str) else []
            if len(parts) != 5 or parts[1:3] != ["uploads", room_id] or parts[-1] != file_id or not all(map(valid_id, parts)):
                raise Missing
            return upload, key
        extension = upload.get("extension")
        if extension and (not isinstance(extension, str) or not EXTENSION.fullmatch(extension)):
            raise Missing
        return upload, self.upload_dir / (f"{file_id}.{extension}" if extension else file_id)


def post_files(post):
    files = post.get("files") or [post.get("file")]
    return [file for file in files if isinstance(file, dict) and valid_id(file.get("_id"))]


def link(url, label, attrs=""):
    return f'<a href="{escape(url, quote=True)}"{attrs}>{escape(label)}</a>'


def article(room_id, post, thread_link=False):
    author = post.get("u", {})
    name = escape(author.get("name") or author.get("username") or "")
    when = post.get("ts")
    time = f'<time datetime="{when.isoformat()}">{when:%Y-%m-%d %H:%M} UTC</time>' if isinstance(when, datetime) else ""
    edit = "<small>Edited</small>" if post.get("editedAt") else ""
    body = escape(post.get("msg") or "")
    url = channel_url(room_id)
    files = "".join(
        f'<li>{link(url + "/files/" + post["_id"] + "/" + file["_id"], file.get("name") or "Download attachment")}</li>'
        for file in post_files(post)
    )
    files = f'<ul class="files">{files}</ul>' if files else ""
    thread = link(f'{url}/threads/{post["_id"]}', "View thread") if thread_link and post.get("tcount") else ""
    return (
        f'<article id="post-{escape(post["_id"], quote=True)}"><p class="post-meta">'
        f'<strong>{name}</strong>{time}{edit}</p><p class="content">{body}</p>{files}{thread}</article>'
    )


class Handler(BaseHTTPRequestHandler):
    def setup(self):
        self.request.settimeout(10)
        super().setup()

    def do_GET(self):
        self.respond()

    def do_HEAD(self):
        self.respond()

    def log_message(self, _format, *_args):
        # The return URL may contain user-originated query parameters.
        pass

    def response_headers(self, status, content_type, size):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(size))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy",
                         "default-src 'none'; style-src 'self'; font-src 'self'; script-src 'self'; base-uri 'none'; frame-ancestors 'none'")

    def send(self, body, content_type="text/html; charset=utf-8", status=HTTPStatus.OK):
        self.response_headers(status, content_type, len(body))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def send_error(self, code, message=None, explain=None):
        self.send(HTTPStatus(code).phrase.encode(), "text/plain; charset=utf-8", code)

    def respond(self):
        try:
            self.route()
        except (Missing, ValueError, FileNotFoundError):
            self.send_error(404)
        except (PyMongoError, StorageUnavailable):
            self.send_error(503)
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            pass

    def route(self):
        request = urlsplit(self.path)
        path = request.path
        if path in ("/public/reader.css", "/public/return.js"):
            name = path.rsplit("/", 1)[1]
            kind = "text/css" if name.endswith(".css") else "text/javascript"
            self.send((ASSETS / name).read_bytes(), kind)
            return
        if not self.server.reader.enabled():
            raise Missing
        if path in ("/public", "/public/"):
            self.index()
            return
        parts = path.split("/")
        if parts[:3] != ["", "public", "channels"] or len(parts) < 4 or not valid_id(parts[3]):
            raise Missing
        room_id = parts[3]
        if len(parts) == 7 and parts[4] == "files" and all(map(valid_id, parts[5:])):
            self.download(room_id, *parts[5:])
            return
        thread_id = None
        if len(parts) == 6 and parts[4] == "threads" and valid_id(parts[5]):
            thread_id = parts[5]
        elif len(parts) != 4:
            raise Missing
        values = parse_qs(request.query)
        offset = int(values.get("offset", ["0"])[0])
        if not 0 <= offset <= MAX_OFFSET:
            raise Missing
        self.channel(room_id, thread_id, path, offset)

    def index(self):
        reader = self.server.reader
        rooms = [room for room in reader.rooms.find(PUBLIC_ROOM, ROOM_FIELDS).sort("name", 1) if reader.public(room)]
        links = "".join(f'<li>{link(channel_url(room["_id"]), room.get("fname") or room["name"])}</li>' for room in rooms)
        self.page("Public Rocket.Chat channels", f'<ul class="channels">{links}</ul>' if links else "<p>No public channels.</p>")

    def channel(self, room_id, thread_id, path, offset):
        reader = self.server.reader
        room = reader.room(room_id)
        title = room.get("fname") or room["name"]
        native = f'/channel/{quote(room["name"], safe="")}'
        if thread_id:
            root = reader.message(room_id, thread_id)
            if root.get("tmid") or not root.get("tcount"):
                raise Missing
            back = link(channel_url(room_id), "Back to channel")
            body = f"{back}{article(room_id, root)}"
            title = f"{title} · Thread"
            native += f"/thread/{thread_id}"
        else:
            body = ""
        posts = reader.history(room_id, offset, thread_id)
        body += "".join(article(room_id, post, thread_link=not thread_id) for post in reversed(posts[:PAGE_SIZE]))
        if not posts and not thread_id:
            body += "<p>No messages in this channel.</p>"
        pages = []
        if offset:
            pages.append(link(f"{path}?offset={max(0, offset - PAGE_SIZE)}", "Newer messages"))
        if len(posts) > PAGE_SIZE and offset + PAGE_SIZE <= MAX_OFFSET:
            pages.append(link(f"{path}?offset={offset + PAGE_SIZE}", "Older messages"))
        if pages:
            body += f'<nav class="pages" aria-label="Pagination">{"".join(pages)}</nav>'
        reader.room(room_id)
        self.page(title, body, native)

    def download(self, room_id, message_id, file_id):
        reader = self.server.reader
        upload, location = reader.attachment(room_id, message_id, file_id)
        use_object = upload["store"] == "AmazonS3:Uploads"
        source = reader.objects.open(location, self.command == "HEAD") if use_object else open_local_upload(location)
        with source as (file, size):
            if size != upload.get("size"):
                raise Missing
            # Recheck after opening the file, before sending headers or bytes.
            if reader.attachment(room_id, message_id, file_id) != (upload, location):
                raise Missing
            name = quote(upload.get("name") or "attachment", safe="")
            self.response_headers(HTTPStatus.OK, "application/octet-stream", size)
            self.send_header("Content-Disposition", f"attachment; filename*=UTF-8''{name}")
            self.end_headers()
            if self.command != "HEAD":
                shutil.copyfileobj(file, self.wfile)

    def page(self, title, body, native=None):
        server = self.server
        current = server.origin + urlsplit(self.path)._replace(scheme="", netloc="", fragment="").geturl()
        args = urlencode({"return": current})
        # osai_s (Domain of the shared identity) only says which links to offer; it grants nothing.
        if SHARED_SESSION.search(self.headers.get("Cookie", "")):
            account = (link(f"{server.auth}/sso/account", "Account")
                       + link(f"{server.auth}/sso/signout?{args}", "Sign out", " data-sso"))
        else:
            account = link(f"{server.auth}/sso/signin?{args}", "Sign in", " data-sso")
        sites = "".join(link(url, label, ' aria-current="page"' if label == "Rocket.Chat" else "") for url, label in (
            (f"{server.website}/", "Website"), (f"{server.forum}/", "Forum & Wiki"),
            (f"{server.chat}/", "Mattermost"), (f"{server.origin}/", "Rocket.Chat")))
        actions = [] if native is None else [link("/public/", "All public channels")]
        if native and os.environ.get("OSAI_ROCKET_GUEST_ONLY") != "true":
            actions.append(link(native, "Open in Rocket.Chat"))
        actions = f'<p class="actions">{"".join(actions)}</p>' if actions else ""
        self.send(f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{escape(title)} · OSAI Defense</title><link rel="stylesheet" href="/public/reader.css">
<script src="/public/return.js" defer></script></head><body>
<header><nav aria-label="OSAI Defense sites"><div>{sites}</div><div>{account}</div></nav></header>
<main><h1>{escape(title)}</h1>{actions}{body}</main></body></html>""".encode())


@contextmanager
def open_local_upload(path):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as error:
        if error.errno in (errno.ENOENT, errno.ELOOP, errno.ENOTDIR):
            raise Missing from error
        raise
    with os.fdopen(fd, "rb") as file:
        info = os.fstat(file.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise Missing
        yield file, info.st_size


class PrivateObjects:
    def __init__(self, bucket):
        import boto3
        from botocore.config import Config
        from botocore.exceptions import BotoCoreError, ClientError

        self.bucket = bucket
        self.client_error = ClientError
        self.core_error = BotoCoreError
        self.client = boto3.client(
            "s3", endpoint_url=os.environ["OSAI_UPLOAD_ENDPOINT"], region_name=os.environ["OSAI_UPLOAD_REGION"],
            aws_access_key_id=os.environ["OSAI_READER_UPLOAD_ACCESS_KEY"],
            aws_secret_access_key=os.environ["OSAI_READER_UPLOAD_SECRET_KEY"],
            config=Config(connect_timeout=3, read_timeout=8, retries={"total_max_attempts": 2},
                          s3={"addressing_style": "path"}, response_checksum_validation="when_required"),
        )

    @contextmanager
    def open(self, key, head):
        args = {"Bucket": self.bucket, "Key": key}
        try:
            result = self.client.head_object(**args) if head else self.client.get_object(**args)
        except self.client_error as error:
            if error.response["ResponseMetadata"]["HTTPStatusCode"] == 404:
                raise Missing from None
            raise StorageUnavailable from None
        except self.core_error:
            raise StorageUnavailable from None
        body = result.get("Body")
        try:
            yield body, result["ContentLength"]
        finally:
            if body is not None:
                body.close()


def main():
    client = MongoClient(os.environ["OSAI_READER_MONGO_URL"], timeoutMS=5000, tz_aware=True)
    database = client.get_default_database()
    origins = {name: os.environ[f"OSAI_{name}_URL"].rstrip("/") for name in ("ROCKET", "CHAT", "WWW", "FORUM")}
    origins["AUTH"] = (os.environ.get("OSAI_AUTH_URL") or origins["CHAT"]).rstrip("/")
    for origin in origins.values():
        parsed = urlsplit(origin)
        if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.path or parsed.query or parsed.fragment:
            raise ValueError("The OSAI origin must be an HTTPS origin")
    server = ThreadingHTTPServer(("0.0.0.0", 3100), Handler)
    bucket = os.environ.get("OSAI_UPLOAD_BUCKET")
    server.reader = Reader(database, Path("/uploads"), PrivateObjects(bucket) if bucket else None)
    server.origin = origins["ROCKET"]
    server.chat = origins["CHAT"]
    server.auth = origins["AUTH"]
    server.website = origins["WWW"]
    server.forum = origins["FORUM"]
    server.serve_forever()


if __name__ == "__main__":
    main()
