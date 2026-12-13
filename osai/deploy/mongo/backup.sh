#!/usr/bin/env bash
set -euo pipefail

tool_dir=$(cd -- "$(dirname -- "$0")" && pwd)
service_dir=${MONGO_SERVICE_DIR:-"$HOME/.local/share/osaid-mongo"}
backup_dir=$(realpath -- "${1:?pass the protected backup input directory}")
[[ $(stat -c '%a:%u' "$backup_dir") == "700:$(id -u)" ]]
for file in backup.pem dump.yml; do
  test ! -L "$backup_dir/$file"
  [[ $(stat -c '%a:%u' "$backup_dir/$file") == "600:$(id -u)" ]]
done

image=$(sed -n 's/^Image=//p' "$tool_dir/osaid-mongo.container")
# Stdout is a compressed, unencrypted archive. Pipe it to encryption directly.
podman run --rm --pull=never --network=container:osaid-mongo --userns=keep-id \
  --user "$(id -u):$(id -g)" --memory 512m --cpus .5 \
  -v "$backup_dir:/run/backup:ro" -v "$service_dir/tls/ca.pem:/run/ca.pem:ro" \
  --entrypoint mongodump "$image" --host localhost --port 27018 \
  --ssl --sslCAFile /run/ca.pem --sslPEMKeyFile /run/backup/backup.pem \
  --authenticationDatabase admin --username osaid_backup --config /run/backup/dump.yml \
  --archive --gzip --oplog
