#!/usr/bin/env bash
set -euo pipefail

tool_dir=$(cd -- "$(dirname -- "$0")" && pwd)
service_dir=${MONGO_SERVICE_DIR:-"$HOME/.local/share/osaid-mongo"}
operator_dir=$(realpath -- "${1:?pass the protected operator input directory}")
member=${MONGO_MEMBER:-localhost:27018}
[[ "$member" =~ ^[a-zA-Z0-9][a-zA-Z0-9.-]*:27018$ ]]
[[ $(stat -c '%a:%u' "$operator_dir") == "700:$(id -u)" ]]
for file in operator.pem operator.password rocket.password adapter.password reader.password backup.password; do
  test ! -L "$operator_dir/$file"
  [[ $(stat -c '%a:%u' "$operator_dir/$file") == "600:$(id -u)" ]]
done

# --pull=never requires the reviewed image to have been staged already.
image=$(sed -n 's/^Image=//p' "$tool_dir/osaid-mongo.container")
source "$tool_dir/client-network.sh"
podman run --rm --pull=never "${client_network[@]}" \
  --user "$(id -u):$(id -g)" --memory 512m --cpus .5 \
  -v "$operator_dir:/run/operator:ro" \
  -v "$service_dir/tls/ca.pem:/run/ca.pem:ro" \
  -v "$tool_dir/bootstrap.js:/run/bootstrap.js:ro" \
  --env "MONGO_MEMBER=$member" --entrypoint mongosh "$image" \
  --norc --quiet --host localhost --port 27018 --tls --tlsCAFile /run/ca.pem \
  --tlsCertificateKeyFile /run/operator/operator.pem /run/bootstrap.js
