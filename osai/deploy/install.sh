#!/bin/sh
# Install or update the OSAI Rocket.Chat stack on mgmweb: rootless Podman under system user osairocket,
# MongoDB (single-node replica set) + stock Rocket.Chat (+ the public reader once present) in one pod.
# App and reader publish on loopback only; Mongo has no host port.
# Usage (as ds, from a clean checkout of origin/main for prod): osai/deploy/install.sh bench|prod
# Secrets are generated into /var/lib/osairocket/secrets (0600, osairocket) and never printed.
set -eu
env=${1:?bench or prod}
case "$env" in
  bench) app_port=18874 reader_port=18876 edge_port=18443 ;;
  prod)  app_port=8874  reader_port=8876  edge_port=443 ;;
  *) echo "usage: $0 bench|prod" >&2; exit 2 ;;
esac
here=$(cd "$(dirname "$0")" && pwd)
. "$here/VERSIONS"
user=osairocket
home=/var/lib/$user
host=osai-defense-rocket.zapto.org
cd /

# System user with its own subordinate ids and a lingering systemd --user.
if ! id "$user" >/dev/null 2>&1; then
  sudo useradd --system --home-dir "$home" --create-home --shell /usr/bin/nologin "$user"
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

# Settings (no secrets): copied from the checkout.
sudo install -d -o "$user" -g "$user" -m 0755 "$home/deploy/$env"
sudo install -o "$user" -g "$user" -m 0644 "$here/env/common.env" "$here/env/$env.env" "$home/deploy/$env/"

# Secrets: created once, kept on later installs.
s="$home/secrets"
sudo install -d -o "$user" -g "$user" -m 0700 "$s"
mongo="$s/$env-mongo.env"    # install-time only: Mongo passwords
app="$s/$env-app.env"        # Rocket.Chat container
reader="$s/$env-reader.env"  # public reader container
newsecret() { openssl rand -hex 24; }
if ! sudo test -e "$mongo"; then
  root_pw=$(newsecret) app_pw=$(newsecret) reader_pw=$(newsecret) admin_pw=$(newsecret)
  printf 'ROOT_PW=%s\nAPP_PW=%s\nREADER_PW=%s\n' "$root_pw" "$app_pw" "$reader_pw" \
    | sudo install -o "$user" -g "$user" -m 0600 /dev/stdin "$mongo"
  printf 'MONGO_URL=mongodb://rocketchat:%s@127.0.0.1:27017/rocketchat?replicaSet=rs0&authSource=rocketchat\nADMIN_USERNAME=rcadmin\nADMIN_NAME=OSAI Rocket.Chat admin\nADMIN_PASS=%s\n' "$app_pw" "$admin_pw" \
    | sudo install -o "$user" -g "$user" -m 0600 /dev/stdin "$app"
  printf 'OSAI_READER_MONGO_URL=mongodb://osaireader:%s@127.0.0.1:27017/rocketchat?replicaSet=rs0&authSource=rocketchat&readPreference=primary\n' "$reader_pw" \
    | sudo install -o "$user" -g "$user" -m 0600 /dev/stdin "$reader"
  unset root_pw app_pw reader_pw admin_pw
fi
keyfile="osairocket-$env-mongo-keyfile"
if ! asuser "podman secret exists $keyfile"; then
  openssl rand -base64 756 | asuser "podman secret create $keyfile - >/dev/null"
fi
# Optional SSO settings with secret values, provided by the SSO owner's flow.
sso="$s/$env-sso.env"
sso_line=""
if sudo test -e "$sso"; then sso_line="EnvironmentFile=$sso"; fi

# Quadlet units.
q="$home/.config/containers/systemd"
sudo install -d -o "$user" -g "$user" -m 0755 "$home/.config" "$home/.config/containers" "$q"
put() { sudo install -o "$user" -g "$user" -m 0644 /dev/stdin "$q/$1"; }
put "osairocket-$env.pod" <<EOF
# OSAI Rocket.Chat ($env): app on 127.0.0.1:$app_port, reader on 127.0.0.1:$reader_port; Mongo stays inside the pod.
# Rocket.Chat calls its own public origin server-side (OAuth token/identity): the name resolves to the pod's
# loopback and pasta forwards that port to the host's edge (-T $edge_port).
[Unit]
Description=OSAI Rocket.Chat $env pod

[Pod]
PodName=osairocket-$env
Network=pasta:-T,$edge_port
PublishPort=127.0.0.1:$app_port:3000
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
EnvironmentFile=$app
$sso_line
Volume=osairocket-$env-uploads:/app/uploads
PodmanArgs=--memory=4g --cpus=4

[Service]
Restart=always
TimeoutStartSec=600

[Install]
WantedBy=default.target
EOF

# Public reader (osai/public-reader): built locally from its Containerfile, which pins its own base image.
src=$(cd "$here/.." && pwd)/public-reader
if [ -f "$src/Containerfile" ]; then
  tag=$(cd "$src" && find . -type f | LC_ALL=C sort | xargs sha256sum | sha256sum | cut -c1-12)
  sudo rm -rf "$home/build/public-reader"
  sudo install -d -o "$user" -g "$user" -m 0755 "$home/build"
  sudo cp -r "$src" "$home/build/public-reader"
  sudo chown -R "$user:$user" "$home/build/public-reader"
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
fi

asuser "systemctl --user daemon-reload && systemctl --user start osairocket-$env-mongo.service"

# Replica set and users, idempotent. Scripts go in on stdin so no password reaches a command line.
# Run a script from stdin as a file (not the REPL, which would echo it).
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

asuser "systemctl --user restart osairocket-$env-app.service"
if [ -f "$src/Containerfile" ]; then asuser "systemctl --user restart osairocket-$env-reader.service"; fi
for i in $(seq 1 120); do
  if curl -fsS "http://127.0.0.1:$app_port/api/info" 2>/dev/null | grep -q '"success":true'; then
    echo "osairocket-$env up on 127.0.0.1:$app_port"; exit 0
  fi
  sleep 5
done
echo "osairocket-$env did not answer /api/info within 10 minutes" >&2
exit 1
