#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
# Create the GitHub release of a tag, with the CHANGELOG.md section of that version as its notes. A release that already
# exists is left as it is (safe to re-run). Needs `gh` with GH_TOKEN (contents: write). No files are attached.
#
# Usage: tools/ci/github-release.sh <tag>
# Exit status: 0 the release exists now, 1 failed (usage included).
set -euo pipefail

TAG="${1:?usage: github-release.sh <tag>}"
VERSION="${TAG#v}"
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

if gh release view "$TAG" >/dev/null 2>&1; then
	echo ">> the release $TAG already exists: left as it is"
	exit 0
fi

notes="$(mktemp)"
trap 'rm -f -- "$notes"' EXIT
python3 "$here/release_meta.py" notes "$VERSION" >"$notes"
gh release create "$TAG" --verify-tag --title "it-support $VERSION" --notes-file "$notes"
