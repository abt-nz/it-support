#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
# Release the relay image: build it, smoke it (image-smoke.sh) and push that same image as <repository>:<version>, then
# as <repository>:latest. Safe to re-run: a version tag that already exists is never rebuilt or pushed again; it is
# pulled, must carry the same revision label, and is smoked. `latest` moves only when no higher final tag exists on
# origin. Whether the version exists is read from ghcr.io by HTTP status: 200 exists, 404 absent, anything else stops
# before a build or a push. The caller has already run `docker login`, and sets GITHUB_ACTOR and GITHUB_TOKEN (the
# same credentials) for that request. Run from the repository root.
#
# Usage: tools/ci/publish-image.sh ghcr.io/<owner>/<name> <version> <revision> <container-name>
# Exit status: 0 released, 1 failed (usage included).
set -euo pipefail

usage='usage: publish-image.sh ghcr.io/<owner>/<name> <version> <revision> <container-name>'
REPOSITORY="${1:?$usage}"
VERSION="${2:?$usage}"
REVISION="${3:?$usage}"
CONTAINER="${4:?$usage}"
IMAGE="$REPOSITORY:$VERSION"
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

[[ $REPOSITORY =~ ^ghcr\.io/([a-z0-9._-]+/[a-z0-9._-]+)$ ]] || { echo "$usage" >&2; exit 1; }
REPOSITORY_PATH="${BASH_REMATCH[1]}"
: "${GITHUB_ACTOR:?GITHUB_ACTOR is not set}" "${GITHUB_TOKEN:?GITHUB_TOKEN is not set}"

body="$(mktemp)"
trap 'rm -f -- "$body"' EXIT

# The HTTP status is the answer, not the text of `docker manifest inspect`: that says "no such manifest" for a refused
# request too, and a re-run would then overwrite a released image.
cannot_tell() { # <HTTP status> <what was asked> [response-body-file]
	echo "!! cannot tell whether $IMAGE exists: HTTP $1 from the ghcr.io $2 request. Nothing was built or pushed." >&2
	if [[ -n ${3:-} ]]; then
		echo "   response: $(head -c 2000 -- "$3" | tr '\r\n' '  ')" >&2
	fi
	case $1 in
	401 | 403)
		echo "!! ghcr.io refused this job. Give this repository the Write role in the package settings (Manage Actions" \
			"access). If the package was never pushed, push any image to it once under another tag first. Then re-run" \
			"the failed jobs." >&2
		;;
	*) echo "!! Re-run the failed jobs." >&2 ;;
	esac
	exit 1
}

# The scope is the one `docker push` asks for, so ghcr.io grants it also for a package that does not exist yet.
# Credentials and the token reach curl on stdin (printf is a builtin): they are never on a command line.
status="$(printf 'user = "%s:%s"\n' "$GITHUB_ACTOR" "$GITHUB_TOKEN" |
	curl -sS --config - --retry 3 --max-time 30 -o "$body" -w '%{http_code}' \
		"https://ghcr.io/token?service=ghcr.io&scope=repository:$REPOSITORY_PATH:pull,push")" ||
	cannot_tell "${status:-000}" token
[[ $status == 200 ]] || cannot_tell "$status" token "$body"
# a 200 body holds the token: it is never printed
token="$(jq -r '.token // empty' "$body")" || cannot_tell "$status" token
[[ -n $token ]] || cannot_tell "$status" token

status="$(printf 'header = "Authorization: Bearer %s"\n' "$token" |
	curl -sS --config - --retry 3 --max-time 30 -o "$body" -w '%{http_code}' \
		-H 'Accept: application/vnd.oci.image.index.v1+json, application/vnd.oci.image.manifest.v1+json, application/vnd.docker.distribution.manifest.list.v2+json, application/vnd.docker.distribution.manifest.v2+json' \
		"https://ghcr.io/v2/$REPOSITORY_PATH/manifests/$VERSION")" || cannot_tell "${status:-000}" manifest
case $status in
200) exists=true ;;
404) exists=false ;;
*) cannot_tell "$status" manifest "$body" ;;
esac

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
