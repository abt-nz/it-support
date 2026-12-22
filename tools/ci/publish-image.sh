#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
# Release the relay image: build it, smoke it (image-smoke.sh) and push that same image as <repository>:<version>, then
# as <repository>:latest. Safe to re-run: a version tag that already exists is never rebuilt or pushed again; it is
# pulled, must carry the same revision label, and is smoked. `latest` moves only when no higher final tag exists on
# origin. The caller has already run `docker login`. Run from the repository root.
#
# Usage: tools/ci/publish-image.sh <repository> <version> <revision> <container-name>
# Exit status: 0 released, 1 failed (usage included).
set -euo pipefail

usage='usage: publish-image.sh <repository> <version> <revision> <container-name>'
REPOSITORY="${1:?$usage}"
VERSION="${2:?$usage}"
REVISION="${3:?$usage}"
CONTAINER="${4:?$usage}"
IMAGE="$REPOSITORY:$VERSION"
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# Only a "no such tag" answer means absent: any other failure (login, network) must not lead to a push.
if answer="$(docker manifest inspect "$IMAGE" 2>&1)"; then
	exists=true
elif grep -qiE 'manifest unknown|name unknown|no such manifest' <<<"$answer"; then
	exists=false
else
	echo "!! cannot tell whether $IMAGE exists:" >&2
	echo "$answer" >&2
	exit 1
fi

if [[ $exists == true ]]; then
	echo ">> $IMAGE already exists: it is not rebuilt or overwritten"
	docker pull --quiet "$IMAGE"
	found="$(docker image inspect -f '{{ index .Config.Labels "org.opencontainers.image.revision" }}' "$IMAGE")"
	if [[ $found != "$REVISION" ]]; then
		echo "!! $IMAGE was built from revision '$found', not from '$REVISION'. A released version is never overwritten." >&2
		exit 1
	fi
else
	docker build -f server/Dockerfile --build-arg "GIT_SHA=$REVISION" -t "$IMAGE" .
fi

"$here/image-smoke.sh" "$IMAGE" "$CONTAINER"

if [[ $exists == false ]]; then
	docker push --quiet "$IMAGE"
	echo ">> pushed $IMAGE"
fi

tags="$(git ls-remote --tags origin)"
latest="$(python3 "$here/release_meta.py" is-latest "$VERSION" <<<"$tags")"
if [[ $latest == true ]]; then
	docker tag "$IMAGE" "$REPOSITORY:latest"
	docker push --quiet "$REPOSITORY:latest"
	echo ">> pushed $REPOSITORY:latest"
else
	echo ">> a higher version is tagged: $REPOSITORY:latest is left as it is"
fi
