"""Supervise the four processes without sharing their credentials."""
import os
import signal
import ssl
import subprocess
import sys
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

BASE = Path("/opt/osai")
MONGO_CLIENTS = {
    "MONGO_URL": "OSAI_ROCKET_MONGO_TLS_CLIENT_PEM",
    "OSAI_ADAPTER_MONGO_URL": "OSAI_ADAPTER_MONGO_TLS_CLIENT_PEM",
    "OSAI_READER_MONGO_URL": "OSAI_READER_MONGO_TLS_CLIENT_PEM",
}
MONGO_CA = "OSAI_MONGO_TLS_CA_PEM"
UNSUPPORTED_TLS_OPTIONS = {
    "tlscafile", "tlscertificatekeyfile", "tlscertificatekeyfilepassword",
    "tlsinsecure", "tlsallowinvalidcertificates", "tlsallowinvalidhostnames",
    "tlsdisableocspendpointcheck", "tlsdisablecertificaterevocationcheck",
}


def required(names):
    values = {name: os.environ[name] for name in names.split()}
    if not all(values.values()):
        raise ValueError("Empty service binding")
    return values


def mongo_tls_uri(uri, ca_path, client_path):
    target = urlsplit(uri)
    if target.scheme not in {"mongodb", "mongodb+srv"} or not target.netloc or target.fragment:
        raise ValueError("Invalid Mongo connection")
    options = []
    for key, value in parse_qsl(target.query, keep_blank_values=True, strict_parsing=True):
        normalized = key.casefold()
        if normalized in UNSUPPORTED_TLS_OPTIONS:
            raise ValueError("Unsupported Mongo TLS URI option")
        if normalized in {"tls", "ssl"}:
            if value.casefold() != "true":
                raise ValueError("Mongo TLS must be enabled")
        else:
            options.append((key, value))
    options.extend((("tls", "true"), ("tlsCAFile", ca_path), ("tlsCertificateKeyFile", client_path)))
    return urlunsplit(target._replace(query=urlencode(options)))


def configure_mongo_tls(directory):
    uris = required(" ".join(MONGO_CLIENTS))
    ca_and_clients = [MONGO_CA, *MONGO_CLIENTS.values()]
    if not any(key in os.environ for key in ca_and_clients):
        return uris

    pems = required(" ".join(ca_and_clients))
    ca = directory / "ca.pem"
    ca.write_text(pems[MONGO_CA])
    ca.chmod(0o600)
    certificates = set()
    for uri_name, pem_name in MONGO_CLIENTS.items():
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


def start(mongo):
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
        "OSAI_ROCKET_SYNC_USER OSAI_ROCKET_SYNC_PASSWORD"
    ) | {
        "OSAI_ADAPTER_MONGO_URL": mongo["OSAI_ADAPTER_MONGO_URL"],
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
        "OSAI_READER_UPLOAD_ACCESS_KEY OSAI_READER_UPLOAD_SECRET_KEY"
    ) | {"OSAI_READER_MONGO_URL": mongo["OSAI_READER_MONGO_URL"]}
    rocket = public | {
        "MONGO_URL": mongo["MONGO_URL"],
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
        with TemporaryDirectory(prefix="osai-mongo-") as directory:
            sys.exit(start(configure_mongo_tls(Path(directory))))
    except (ValueError, KeyError, OSError):
        sys.exit("Missing or invalid Rocket runtime configuration")
