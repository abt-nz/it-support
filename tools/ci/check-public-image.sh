#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
# Check that the manifest of a ghcr.io image can be read anonymously, as the MCP Registry and users read it. A package
# that ghcr.io created as private fails here with the step the owner has to take.
#
# Usage: tools/ci/check-public-image.sh ghcr.io/<owner>/<name>:<tag>
# Exit status: 0 public, 1 not public, 2 usage, 3 not checkable.
set -euo pipefail

usage='usage: check-public-image.sh ghcr.io/<owner>/<name>:<tag>'
if [[ $# -ne 1 || ! $1 =~ ^ghcr\.io/([a-z0-9._-]+)/([a-z0-9._-]+):([A-Za-z0-9._-]+)$ ]]; then
	echo "$usage" >&2
	exit 2
fi
IMAGE="$1"
OWNER="${BASH_REMATCH[1]}"
NAME="${BASH_REMATCH[2]}"
TAG="${BASH_REMATCH[3]}"

# 1 means "not public" and nothing else
body="$(mktemp)" || exit 3
trap 'rm -f -- "$body"' EXIT

not_public() {
	echo "::error::$IMAGE cannot be pulled anonymously (HTTP $1). Owner: make the package public at https://github.com/orgs/$OWNER/packages/container/$NAME/settings (Change visibility, Public), then re-run the failed jobs."
	exit 1
}

unknown() {
	echo "::error::could not check that $IMAGE is public (HTTP $1 from ghcr.io). Re-run the failed jobs."
	exit 3
}

# no credentials are sent: this is what any stranger gets
status="$(curl -sS --retry 3 --max-time 30 -o "$body" -w '%{http_code}' \
	"https://ghcr.io/token?service=ghcr.io&scope=repository:$OWNER/$NAME:pull")" || unknown "${status:-000}"
case $status in
200) ;;
401 | 403 | 404) not_public "$status" ;;
*) unknown "$status" ;;
esac
token="$(jq -r '.token // empty' "$body")" || unknown "$status"
[[ -n $token ]] || unknown "$status"

status="$(curl -sS --retry 3 --max-time 30 -o /dev/null -w '%{http_code}' --head \
	-H "Authorization: Bearer $token" \
	-H 'Accept: application/vnd.oci.image.index.v1+json, application/vnd.oci.image.manifest.v1+json, application/vnd.docker.distribution.manifest.list.v2+json, application/vnd.docker.distribution.manifest.v2+json' \
	"https://ghcr.io/v2/$OWNER/$NAME/manifests/$TAG")" || unknown "${status:-000}"
case $status in
200) echo ">> $IMAGE can be pulled anonymously" ;;
401 | 403 | 404) not_public "$status" ;;
*) unknown "$status" ;;
esac
