#!/bin/sh
# Builds the patched Rocket.Chat runtime image from build.sh's bundle with Rocket.Chat's own Debian recipe
# (apps/meteor/.docker/Dockerfile.debian at the pinned tag), its base images pinned by digest. Debian (glibc) is
# what Meteor's uws DDP transport needs; the stock Alpine image cannot load it. Native modules are rebuilt by the
# recipe on the runtime base.
#
# Usage: image.sh <Rocket.Chat checkout at UPSTREAM_COMMIT> <bundle.tar.gz> <image tag>
set -eu
UPSTREAM_COMMIT=d82ae0babbdc21e2e49cbe00f6b20c9c9690dbc9 # tag 8.9.2
# 24.22.1-trixie-slim (Debian 13, glibc 2.41). The recipe names bookworm-slim, but its glibc 2.36 cannot load the
# uWebSockets.js that Meteor 3.5.2 ships (needs 2.38); the recipe's other steps are unchanged.
NODE_SLIM=docker.io/library/node@sha256:c8c4a7483bb04544293c82a3eecc3081c37ff5dfedcaf819d60e6e4aaad35b12
DENO=docker.io/denoland/deno@sha256:20b510f4547d0efa1284a249ad4f37a40f46f67aa97c1a33a1e99ede19665af0 # bin-1.37.1

src=$(cd "$1" && pwd)
work=$(mktemp -d "${TMPDIR:-/var/tmp}/rocket-image.XXXXXX")
trap 'podman unshare rm -rf "$work"' EXIT
mkdir "$work/context"
tar -C "$work/context" -xzf "$2"
for part in main.js programs/server/app/app.js programs/web.browser/program.json; do
	[ -e "$work/context/bundle/$part" ] || { echo "bundle lacks $part" >&2; exit 1; }
done
grep -q OSAI_PROVIDER_IDENTITY "$work/context/bundle/programs/server/app/app.js" || { echo "bundle is not patched" >&2; exit 1; }

recipe=$(git -C "$src" show "$UPSTREAM_COMMIT:apps/meteor/.docker/Dockerfile.debian")
pinned=$(printf '%s\n' "$recipe" \
	| sed -e "s|^FROM denoland/deno:bin-\${DENO_VERSION} as deno\$|FROM $DENO as deno|" \
	      -e "s|^FROM node:24.22.1-bookworm-slim\$|FROM $NODE_SLIM|")
[ "$(printf '%s\n' "$pinned" | grep -c '^FROM .*@sha256:')" = 2 ] || { echo "recipe base images changed" >&2; exit 1; }
printf '%s\n' "$pinned" > "$work/Dockerfile"
podman build -q -t "$3" -f "$work/Dockerfile" "$work/context"
