#!/usr/bin/env bash
set -euo pipefail

tool_dir=$(cd -- "$(dirname -- "$0")" && pwd)
service_dir=${MONGO_SERVICE_DIR:-"$HOME/.local/share/osaid-mongo"}
backup_dir=$(realpath -- "${1:?pass the protected backup input directory}")
output=${2:?pass a new .gpg output path in a protected directory}
output_dir=$(realpath -- "$(dirname -- "$output")")
output_name=$(basename -- "$output")
[[ "$output_name" == *.gpg ]]
[[ $(stat -c '%a:%u' "$output_dir") == "700:$(id -u)" ]]
output="$output_dir/$output_name"
[[ ! -e "$output" && ! -L "$output" ]]
[[ $(stat -c '%a:%u' "$backup_dir") == "700:$(id -u)" ]]
for file in backup.pem dump.yml recipient.fingerprint; do
  test ! -L "$backup_dir/$file"
  [[ $(stat -c '%a:%u' "$backup_dir/$file") == "600:$(id -u)" ]]
done

keyring="$backup_dir/keyring"
test ! -L "$keyring"
[[ $(stat -c '%a:%u' "$keyring") == "700:$(id -u)" ]]
recipient=$(cat -- "$backup_dir/recipient.fingerprint")
[[ "$recipient" =~ ^([[:xdigit:]]{40}|[[:xdigit:]]{64})$ ]]
gpg --homedir "$keyring" --batch --list-keys "$recipient" >/dev/null

umask 077
partial=$(mktemp -- "$output_dir/.mongo-backup.XXXXXXXX")
trap 'rm -f -- "$partial"' EXIT
image=$(sed -n 's/^Image=//p' "$tool_dir/osaid-mongo.container")
# The plaintext archive stays in the pipe. A failed stage leaves no backup.
source "$tool_dir/client-network.sh"
podman run --rm --pull=never "${client_network[@]}" \
  --user "$(id -u):$(id -g)" --memory 512m --cpus .5 \
  -v "$backup_dir:/run/backup:ro" -v "$service_dir/tls/ca.pem:/run/ca.pem:ro" \
  --entrypoint mongodump "$image" --host localhost --port 27018 \
  --ssl --sslCAFile /run/ca.pem --sslPEMKeyFile /run/backup/backup.pem \
  --authenticationDatabase admin --username osaid_backup --config /run/backup/dump.yml \
  --archive --gzip --oplog |
  gpg --homedir "$keyring" --batch --trust-model always --recipient "$recipient" --encrypt > "$partial"
test -s "$partial"
ln -- "$partial" "$output"
