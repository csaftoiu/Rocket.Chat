#!/bin/sh
# Builds Rocket.Chat 8.9.2 with provider-identity.patch and writes the patched server application module
# (app.js and its source map) to OUT. The image then replaces only that module in the pinned stock image
# (cloudflare/Dockerfile): packages, native modules and the client bundle stay the stock ones.
#
# Usage: build.sh <Rocket.Chat checkout at UPSTREAM_COMMIT> <out dir>
# Runs the build in an official Node image with Podman; nothing is installed on the host.
set -eu
UPSTREAM_COMMIT=d82ae0babbdc21e2e49cbe00f6b20c9c9690dbc9 # tag 8.9.2
NODE_IMAGE=docker.io/library/node:24.22.1-bookworm # the Node version of the stock 8.9.2 image
METEOR_RELEASE=3.5.2

src=$(cd "$1" && pwd)
out=$(mkdir -p "$2" && cd "$2" && pwd)
here=$(cd "$(dirname "$0")" && pwd)
[ "$(git -C "$src" rev-parse HEAD)" = "$UPSTREAM_COMMIT" ] || { echo "checkout is not $UPSTREAM_COMMIT" >&2; exit 1; }
[ -z "$(git -C "$src" status --porcelain)" ] || { echo "checkout is not clean" >&2; exit 1; }

work=$(mktemp -d "${TMPDIR:-$out}/rocket-build.XXXXXX")
git -C "$src" worktree add --detach "$work/src" "$UPSTREAM_COMMIT" >/dev/null
trap 'git -C "$src" worktree remove --force "$work/src"; rm -rf "$work"' EXIT
git -C "$work/src" apply --index "$here/provider-identity.patch"
mkdir "$work/home" "$work/dist"

podman run --rm --memory "${BUILD_MEMORY:-24g}" --cpus "${BUILD_CPUS:-16}" \
	-v "$work/src:/src" -v "$work/home:/home/build" -v "$work/dist:/dist" \
	-e HOME=/home/build -e METEOR_RELEASE="$METEOR_RELEASE" -e NODE_OPTIONS=--max-old-space-size=14336 \
	-w /src "$NODE_IMAGE" sh -euc '
		corepack enable
		yarn install --immutable
		yarn build
		curl -fsSL "https://install.meteor.com/?release=$METEOR_RELEASE" | sh
		export PATH="$HOME/.meteor:$PATH"
		cd apps/meteor
		METEOR_DISABLE_OPTIMISTIC_CACHING=1 meteor build --server-only --directory /dist
	'
cp "$work/dist/bundle/programs/server/app/app.js" "$work/dist/bundle/programs/server/app/app.js.map" "$out/"
sha256sum "$out/app.js" "$out/app.js.map"
