"""Supervise the four processes without sharing their credentials."""
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

BASE = Path("/opt/osai")


def required(names):
    values = {name: os.environ[name] for name in names.split()}
    if not all(values.values()):
        raise ValueError("Empty service binding")
    return values


def main():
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
    adapter = public | required(
        "OSAI_ROCKET_CLIENT_ID OSAI_ROCKET_CLIENT_SECRET OSAI_SSO_CLIENT_ID OSAI_SSO_CLIENT_SECRET "
        "OSAI_ADAPTER_MONGO_URL OSAI_ROCKET_SYNC_USER OSAI_ROCKET_SYNC_PASSWORD"
    ) | {
        "OSAI_ROCKET_ORIGIN": origin,
        "OSAI_FORUM_ORIGIN": public["OSAI_FORUM_URL"],
        "OSAI_WWW_ORIGIN": public["OSAI_WWW_URL"],
        "OSAI_CHAT_BACKEND_URL": os.environ.get("OSAI_CHAT_BACKEND_URL", public["OSAI_CHAT_URL"]),
        "OSAI_ROCKET_BACKEND_URL": "http://127.0.0.1:3000",
        "OSAI_ROCKET_ADAPTER_HOST": "127.0.0.1",
        "OSAI_ROCKET_ADAPTER_PORT": "3200",
    }
    reader = public | required(
        "OSAI_UPLOAD_BUCKET OSAI_UPLOAD_ENDPOINT OSAI_UPLOAD_REGION "
        "OSAI_READER_MONGO_URL OSAI_READER_UPLOAD_ACCESS_KEY OSAI_READER_UPLOAD_SECRET_KEY"
    )
    rocket = public | required("MONGO_URL") | {
        "Accounts_OAuth_Custom_Osai_url": origin,
        "Accounts_OAuth_Custom_Osai_id": adapter["OSAI_ROCKET_CLIENT_ID"],
        "Accounts_OAuth_Custom_Osai_secret": adapter["OSAI_ROCKET_CLIENT_SECRET"],
        "Accounts_OAuth_Custom_Osai_merge_users": "false",
        "OVERWRITE_SETTING_Accounts_OAuth_Custom-Osai-merge_users": "false",
        "OVERWRITE_SETTING_Site_Url": origin,
        "OVERWRITE_SETTING_Accounts_OAuth_Custom-Osai-url": origin,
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
    if os.environ.get("OSAI_ROCKET_PRIVATE_BOOTSTRAP") == "true":
        rocket["RC_DISABLE_STATISTICS_REPORTING"] = "true"
    for name in ("ADMIN_USERNAME", "ADMIN_NAME", "ADMIN_PASS", "NODE_EXTRA_CA_CERTS"):
        if name in os.environ:
            rocket[name] = os.environ[name]
    commands = [
        (["docker-entrypoint.sh", "node", "main.js"], rocket),
        ([sys.executable, "-u", str(BASE / "adapter.py")], adapter),
        ([sys.executable, "-u", str(BASE / "reader" / "reader.py")], reader),
        (["nginx", "-c", str(BASE / "nginx.conf"), "-g", "daemon off;"], public),
    ]
    children = []

    def stop(*_):
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    try:
        children.extend(subprocess.Popen(argv, env=environment) for argv, environment in commands)
        while all(child.poll() is None for child in children):
            time.sleep(0.25)
        return 1
    finally:
        for child in children:
            if child.poll() is None:
                child.terminate()
        deadline = time.monotonic() + 8
        for child in children:
            try:
                child.wait(timeout=max(0, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (ValueError, KeyError, OSError):
        sys.exit("Missing or invalid Rocket runtime configuration")
