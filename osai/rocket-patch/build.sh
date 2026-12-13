#!/bin/sh
# Builds the Rocket.Chat 8.9.2 Meteor bundle (server and web.browser client) with provider-identity.patch and writes
# it to <out dir>/bundle.tar.gz. image.sh then builds the runtime image from it with Rocket.Chat's own Debian recipe.
#
# Usage: build.sh <Rocket.Chat checkout at UPSTREAM_COMMIT> <out dir>
# Runs in an official Node image with Podman; nothing is installed on the host. BUILD_MEMORY / BUILD_CPUS cap it.
set -eu
UPSTREAM_COMMIT=d82ae0babbdc21e2e49cbe00f6b20c9c9690dbc9 # tag 8.9.2
# node:24.22.1-bookworm, the Node version of the 8.9.2 images
NODE_IMAGE=docker.io/library/node@sha256:0925478b811e8890f5508ad2a75135933310effd45492696ecf7c111c8339d02
METEOR_RELEASE=3.5.2 # apps/meteor/.meteor/release at the tag

src=$(cd "$1" && pwd)
out=$(mkdir -p "$2" && cd "$2" && pwd)
here=$(cd "$(dirname "$0")" && pwd)
[ "$(git -C "$src" rev-parse HEAD)" = "$UPSTREAM_COMMIT" ] || { echo "checkout is not $UPSTREAM_COMMIT" >&2; exit 1; }
[ -z "$(git -C "$src" status --porcelain)" ] || { echo "checkout is not clean" >&2; exit 1; }

work=$(mktemp -d "${TMPDIR:-$out}/rocket-build.XXXXXX")
git -C "$src" worktree add --detach "$work/src" "$UPSTREAM_COMMIT" >/dev/null
# The container's root owns what it writes; rootless Podman maps it back for removal.
trap 'podman unshare rm -rf "$work"; git -C "$src" worktree prune' EXIT
git -C "$work/src" apply --index "$here/provider-identity.patch"
mkdir "$work/home" "$work/dist"

# The checkout's .git at its own path: the worktree points there, and the version plugin reads git log.
# The same steps as upstream CI (.github/actions/meteor-build): yarn install, package build, meteor build.
podman run --rm --memory "${BUILD_MEMORY:-24g}" --cpus "${BUILD_CPUS:-16}" \
	-v "$work/src:/src" -v "$work/home:/home/build" -v "$work/dist:/dist" -v "$src/.git:$src/.git:ro" \
	-e HOME=/home/build -e METEOR_RELEASE="$METEOR_RELEASE" -e NODE_OPTIONS=--max-old-space-size=14336 \
	-e METEOR_ALLOW_SUPERUSER=1 \
	-w /src "$NODE_IMAGE" sh -euc '
		corepack enable
		yarn install --immutable
		yarn build
		curl -fsSL "https://install.meteor.com/?release=$METEOR_RELEASE" | sh
		export PATH="$HOME/.meteor:$PATH"
		cd apps/meteor
		METEOR_DISABLE_OPTIMISTIC_CACHING=1 meteor build --server-only --directory /dist
	'
podman unshare tar -C "$work/dist" -czf "$out/bundle.tar.gz" bundle
sha256sum "$out/bundle.tar.gz"
