# A rootless sibling cannot join a pod member with --network=container:.
# Join Mongo's pod when present, preserving the isolated standalone mode.
mongo_pod=$(podman inspect --type container osaid-mongo --format '{{.Pod}}')
client_network=(--network=container:osaid-mongo --userns=keep-id)
if [[ -n "$mongo_pod" ]]; then
  client_network=(--pod "$mongo_pod")
fi
