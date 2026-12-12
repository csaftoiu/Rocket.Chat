#!/bin/sh
# Install or update the OSAI Rocket.Chat stack: rootless Podman under system user osairocket. See osai/README.md.
# One pod: MongoDB (single-node replica set), stock Rocket.Chat, the public reader (osai/public-reader) and
# the Mattermost OAuth adapter (osai/sso). App, adapter and reader publish on loopback only; Mongo has no host port.
# Usage (as a sudo-capable admin, from a clean checkout):
#   OSAI_SSO_ENV=<0600 file from the chat operator> [OSAI_SITE_ENV=<origins file>] [OSAI_CHAT_LOOPBACK_PORT=<port>] \
#     osai/deploy/install.sh bench|prod
# OSAI_SITE_ENV defaults to osai/deploy/env/<bench|prod>.env. OSAI_CHAT_LOOPBACK_PORT: only when Mattermost runs on
# this host and OSAI_CHAT_BACKEND_URL points at its loopback port.
# Bench only: OSAI_BENCH_CA=<bench edge certificate> (Rocket.Chat must trust it for its own OAuth calls).
# Secrets are generated into /var/lib/osairocket/secrets (0600, osairocket) and never printed.
set -eu
env=${1:?bench or prod}
case "$env" in
  bench) app_port=18874 adapter_port=18875 reader_port=18876 ;;
  prod)  app_port=8874  adapter_port=8875  reader_port=8876 ;;
  *) echo "usage: $0 bench|prod" >&2; exit 2 ;;
esac
sso_env=${OSAI_SSO_ENV:?set OSAI_SSO_ENV to the file the chat operator gave you (see osai/README.md)}
here=$(cd "$(dirname "$0")" && pwd)
osai=$(cd "$here/.." && pwd)
site_env=${OSAI_SITE_ENV:-$here/env/$env.env}
. "$here/VERSIONS"
. "$site_env"  # ROOT_URL and the four site origins (no secrets)
user=osairocket
home=/var/lib/$user
# Rocket.Chat's own host and the port of the edge serving it, from ROOT_URL (https://host[:port]).
host=$(printf '%s' "$ROOT_URL" | sed -nE 's#^https://([a-z0-9.-]+)(:[0-9]+)?/?$#\1#p')
[ -n "$host" ] || { echo "ROOT_URL must be https://host[:port] in $site_env" >&2; exit 2; }
edge_port=$(printf '%s' "$ROOT_URL" | sed -nE 's#^https://[^:/]+:([0-9]+)/?$#\1#p')
edge_port=${edge_port:-443}
forward="-T,$edge_port${OSAI_CHAT_LOOPBACK_PORT:+,-T,$OSAI_CHAT_LOOPBACK_PORT}"
cd /

# System user with its own subordinate ids and a lingering systemd --user.
if ! id "$user" >/dev/null 2>&1; then
  sudo useradd --system --home-dir "$home" --create-home --shell "$(command -v nologin || echo /usr/sbin/nologin)" "$user"
fi
if ! grep -q "^$user:" /etc/subuid; then
  last=$(cut -d: -f2,3 /etc/subuid /etc/subgid | awk -F: '{e=$1+$2; if (e>m) m=e} END {print m+0}')
  start=$(( last > 100000 ? last : 100000 ))
  sudo usermod --add-subuids "$start-$((start + 65535))" --add-subgids "$start-$((start + 65535))" "$user"
fi
sudo chmod 0700 "$home"
sudo loginctl enable-linger "$user"
uid=$(id -u "$user")
for i in $(seq 1 30); do [ -d "/run/user/$uid" ] && break; sleep 1; done
asuser() { sudo -u "$user" XDG_RUNTIME_DIR="/run/user/$uid" sh -c "cd $home && $1"; }

# Settings (no secrets) and code: copied from the checkout.
sudo install -d -o "$user" -g "$user" -m 0755 "$home/deploy/$env" "$home/build"
sudo install -o "$user" -g "$user" -m 0644 "$here/env/common.env" "$here/env/sso.env" "$home/deploy/$env/"
sudo install -o "$user" -g "$user" -m 0644 "$site_env" "$home/deploy/$env/$env.env"
# Bench edge certificate: Rocket.Chat calls its own origin (OAuth token/identity) through the bench edge.
app_ca=""
if [ "$env" = bench ]; then
  sudo install -o "$user" -g "$user" -m 0644 "${OSAI_BENCH_CA:?set OSAI_BENCH_CA to the bench edge certificate}" "$home/deploy/bench/edge-ca.crt"
  app_ca="Volume=$home/deploy/bench/edge-ca.crt:/run/osai/edge-ca.crt:ro
Environment=NODE_EXTRA_CA_CERTS=/run/osai/edge-ca.crt"
fi
for d in sso public-reader; do
  sudo rm -rf "$home/build/$d"
  sudo cp -r "$osai/$d" "$home/build/$d"
  sudo chown -R "$user:$user" "$home/build/$d"
done

# Secrets: created once, kept on later installs.
s="$home/secrets"
sudo install -d -o "$user" -g "$user" -m 0700 "$s"
newsecret() { openssl rand -hex 24; }
secret_file() { sudo install -o "$user" -g "$user" -m 0600 /dev/stdin "$1"; }
mongo="$s/$env-mongo.env"    # install-time only: Mongo passwords
app="$s/$env-app.env"        # Rocket.Chat: Mongo URL, bootstrap admin
reader="$s/$env-reader.env"  # public reader: read-only Mongo URL
if ! sudo test -e "$mongo"; then
  root_pw=$(newsecret) app_pw=$(newsecret) reader_pw=$(newsecret) admin_pw=$(newsecret)
  printf 'ROOT_PW=%s\nAPP_PW=%s\nREADER_PW=%s\n' "$root_pw" "$app_pw" "$reader_pw" | secret_file "$mongo"
  printf 'MONGO_URL=mongodb://rocketchat:%s@127.0.0.1:27017/rocketchat?replicaSet=rs0&authSource=rocketchat\nADMIN_USERNAME=rcadmin\nADMIN_NAME=OSAI Rocket.Chat admin\nADMIN_PASS=%s\n' "$app_pw" "$admin_pw" | secret_file "$app"
  printf 'OSAI_READER_MONGO_URL=mongodb://osaireader:%s@127.0.0.1:27017/rocketchat?replicaSet=rs0&authSource=rocketchat&readPreference=primary\n' "$reader_pw" | secret_file "$reader"
  unset root_pw app_pw reader_pw admin_pw
fi
keyfile="osairocket-$env-mongo-keyfile"
if ! asuser "podman secret exists $keyfile"; then
  openssl rand -base64 756 | asuser "podman secret create $keyfile - >/dev/null"
fi
# Rocket.Chat <-> adapter client pair and the profile-sync user: Rocket-only credentials, created once.
client="$s/$env-client.env"
if ! sudo test -e "$client"; then
  printf 'OSAI_ROCKET_CLIENT_ID=%s\nOSAI_ROCKET_CLIENT_SECRET=%s\nOSAI_ROCKET_SYNC_USER=osai-sync\nOSAI_ROCKET_SYNC_PASSWORD=%s\n' \
    "$(openssl rand -hex 16)" "$(newsecret)" "$(newsecret)" | secret_file "$client"
fi
# The app's OAuth client settings (secret values), rebuilt from the pair on every install.
app_sso="$s/$env-app-sso.env"
{ sudo sed -n -e 's/^OSAI_ROCKET_CLIENT_ID=/Accounts_OAuth_Custom_Osai_id=/p' -e 's/^OSAI_ROCKET_CLIENT_SECRET=/Accounts_OAuth_Custom_Osai_secret=/p' "$client"
  # Bootstrap reads underscore keys. Rocket's settings registry overwrites by the exact stored ID.
  printf '%s\n' "Accounts_OAuth_Custom_Osai_url=$ROOT_URL" \
    "OVERWRITE_SETTING_Accounts_OAuth_Custom-Osai-url=$ROOT_URL" "OVERWRITE_SETTING_Site_Url=$ROOT_URL"; } | secret_file "$app_sso"
# Mattermost client credentials (from the chat operator) stay in the adapter only.
adapter="$s/$env-adapter.env"
secret_file "$adapter" < "$sso_env"

# Quadlet units.
q="$home/.config/containers/systemd"
sudo install -d -o "$user" -g "$user" -m 0755 "$home/.config" "$home/.config/containers" "$q"
put() { sudo install -o "$user" -g "$user" -m 0644 /dev/stdin "$q/$1"; }
put "osairocket-$env.pod" <<EOF
# OSAI Rocket.Chat ($env): app 127.0.0.1:$app_port, adapter :$adapter_port, reader :$reader_port; Mongo stays inside.
# Rocket.Chat calls its own public origin server-side (OAuth token/identity): the name resolves to the pod's
# loopback and pasta forwards that port to the host's edge (-T $edge_port). A co-hosted Mattermost is reached
# on the host's loopback the same way (OSAI_CHAT_LOOPBACK_PORT).
[Unit]
Description=OSAI Rocket.Chat $env pod

[Pod]
PodName=osairocket-$env
Network=pasta:$forward
PublishPort=127.0.0.1:$app_port:3000
PublishPort=127.0.0.1:$adapter_port:3200
PublishPort=127.0.0.1:$reader_port:3100
PodmanArgs=--add-host=$host:127.0.0.1

[Install]
WantedBy=default.target
EOF
put "osairocket-$env-mongo.container" <<EOF
[Unit]
Description=OSAI Rocket.Chat $env MongoDB

[Container]
ContainerName=osairocket-$env-mongo
Image=$MONGO_IMAGE
Pod=osairocket-$env.pod
Exec=--replSet rs0 --bind_ip 127.0.0.1 --keyFile /run/secrets/keyfile --wiredTigerCacheSizeGB 1
Secret=$keyfile,target=/run/secrets/keyfile,uid=1000,gid=1000,mode=0400
Volume=osairocket-$env-mongo:/data/db
PodmanArgs=--memory=2g --cpus=2

[Service]
Restart=always

[Install]
WantedBy=default.target
EOF
put "osairocket-$env-app.container" <<EOF
[Unit]
Description=OSAI Rocket.Chat $env (stock)
Requires=osairocket-$env-mongo.service
After=osairocket-$env-mongo.service

[Container]
ContainerName=osairocket-$env-app
Image=$RC_IMAGE
Pod=osairocket-$env.pod
EnvironmentFile=$home/deploy/$env/common.env
EnvironmentFile=$home/deploy/$env/$env.env
EnvironmentFile=$home/deploy/$env/sso.env
EnvironmentFile=$app
EnvironmentFile=$app_sso
$app_ca
Volume=osairocket-$env-uploads:/app/uploads
PodmanArgs=--memory=4g --cpus=4

[Service]
Restart=always
TimeoutStartSec=600

[Install]
WantedBy=default.target
EOF
put "osairocket-$env-adapter.container" <<EOF
# Mattermost OAuth adapter (osai/sso): stdlib Python, code mounted read-only, state on its own volume.
[Unit]
Description=OSAI Rocket.Chat $env Mattermost OAuth adapter
Requires=osairocket-$env-app.service
After=osairocket-$env-app.service

[Container]
ContainerName=osairocket-$env-adapter
Image=$PY_IMAGE
Pod=osairocket-$env.pod
Exec=python -I /app/oauth_adapter.py
Volume=$home/build/sso:/app:ro
Volume=osairocket-$env-adapter:/data
EnvironmentFile=$adapter
EnvironmentFile=$client
# Listen on the pod interface: rootless pasta forwards published ports there, not to loopback.
Environment=OSAI_ADAPTER_STATE_DIR=/data OSAI_ROCKET_ADAPTER_HOST=0.0.0.0 OSAI_ROCKET_ADAPTER_PORT=3200 OSAI_ROCKET_BACKEND_URL=http://127.0.0.1:3000
Environment=OSAI_ROCKET_ORIGIN=$OSAI_ROCKET_URL OSAI_FORUM_ORIGIN=$OSAI_FORUM_URL OSAI_WWW_ORIGIN=$OSAI_WWW_URL
Environment=OSAI_AUTH_URL=${OSAI_AUTH_URL:-}
PodmanArgs=--memory=256m --cpus=1

[Service]
Restart=always

[Install]
WantedBy=default.target
EOF
# Public reader: built locally from its Containerfile, which pins its own base image.
tag=$(sudo sh -c "cd $home/build && find public-reader -type f | LC_ALL=C sort | xargs sha256sum" | sha256sum | cut -c1-12)
asuser "podman build -q -t localhost/osairocket-reader:$tag build/public-reader >/dev/null"
put "osairocket-$env-reader.container" <<EOF
[Unit]
Description=OSAI Rocket.Chat $env public reader
Requires=osairocket-$env-mongo.service
After=osairocket-$env-mongo.service

[Container]
ContainerName=osairocket-$env-reader
Image=localhost/osairocket-reader:$tag
Pod=osairocket-$env.pod
EnvironmentFile=$home/deploy/$env/$env.env
EnvironmentFile=$reader
Volume=osairocket-$env-uploads:/uploads:ro
PodmanArgs=--memory=512m --cpus=1

[Service]
Restart=always

[Install]
WantedBy=default.target
EOF

# Restart the whole pod so port and network changes apply (brief outage; installs are deliberate).
asuser "systemctl --user daemon-reload && systemctl --user restart osairocket-$env-pod.service && systemctl --user start osairocket-$env-mongo.service"

# Replica set and users, idempotent. Scripts go in on stdin, run as a file (the REPL would echo them),
# so no password reaches a command line or the output.
mongosh() { asuser "podman exec -i osairocket-$env-mongo mongosh --quiet --nodb /dev/stdin"; }
for i in $(seq 1 60); do
  if printf 'try { if (connect("mongodb://127.0.0.1:27017/admin?directConnection=true").runCommand({ping: 1}).ok === 1) print("ping ok"); } catch (e) {}\n' | mongosh 2>/dev/null | grep -qx 'ping ok'; then break; fi
  sleep 2
done
script=$(cat <<'EOF'
const a = connect("mongodb://127.0.0.1:27017/admin?directConnection=true");
let authed = false; try { authed = !!a.auth("root", ROOT_PW).ok; } catch (e) {}
const primary = () => a.hello().isWritablePrimary;
if (!authed) {
  // First run: no users yet, so the localhost exception allows initiating the set and creating root.
  const r = a.adminCommand({replSetInitiate: {_id: "rs0", members: [{_id: 0, host: "127.0.0.1:27017"}]}});
  if (!r.ok && r.code !== 23 /* AlreadyInitialized */) throw new Error("replSetInitiate failed: " + r.codeName);
}
for (let i = 0; i < 60 && !primary(); i++) sleep(1000);
if (!primary()) throw new Error("replica set has no primary");
if (!authed) { a.createUser({user: "root", pwd: ROOT_PW, roles: ["root"]}); a.auth("root", ROOT_PW); }
const rc = a.getSiblingDB("rocketchat");
const appRoles = [{role: "readWrite", db: "rocketchat"}, {role: "dbAdmin", db: "rocketchat"}, {role: "clusterMonitor", db: "admin"}];
if (rc.getUser("rocketchat")) rc.updateUser("rocketchat", {pwd: APP_PW, roles: appRoles}); else rc.createUser({user: "rocketchat", pwd: APP_PW, roles: appRoles});
const readable = ["rocketchat_room", "rocketchat_message", "rocketchat_uploads", "rocketchat_settings", "rocketchat_team"];
const privs = readable.map(c => ({resource: {db: "rocketchat", collection: c}, actions: ["find"]}));
if (rc.getRole("osaiReader")) rc.updateRole("osaiReader", {privileges: privs, roles: []}); else rc.createRole({role: "osaiReader", privileges: privs, roles: []});
if (rc.getUser("osaireader")) rc.updateUser("osaireader", {pwd: READER_PW, roles: ["osaiReader"]}); else rc.createUser({user: "osaireader", pwd: READER_PW, roles: ["osaiReader"]});
print("mongo ready");
EOF
)
{ sudo sed -E "s/^([A-Z_]+)=(.*)$/const \1 = '\2';/" "$mongo"; printf '%s\n' "$script"; } | mongosh | grep -x 'mongo ready'

asuser "systemctl --user restart osairocket-$env-app.service osairocket-$env-reader.service"
up=""
for i in $(seq 1 120); do
  if curl -fsS "http://127.0.0.1:$app_port/api/info" 2>/dev/null | grep -q '"success":true'; then up=1; break; fi
  sleep 5
done
[ -n "$up" ] || { echo "osairocket-$env did not answer /api/info within 10 minutes" >&2; exit 1; }

# Look, sync user and login scripts (needs the app up), then the adapter (needs the sync user).
sudo cat "$app" "$client" | python3 -I "$here/provision.py" "http://127.0.0.1:$app_port" "$site_env" "$osai/theme" "$osai/sso"
asuser "systemctl --user restart osairocket-$env-adapter.service"
for i in $(seq 1 30); do
  if [ "$(curl -s -o /dev/null -w '%{http_code}' "http://127.0.0.1:$adapter_port/auth/osai/login")" != 000 ]; then
    echo "osairocket-$env up: app 127.0.0.1:$app_port, adapter :$adapter_port, reader :$reader_port"; exit 0
  fi
  sleep 2
done
echo "adapter did not answer on 127.0.0.1:$adapter_port" >&2
exit 1
