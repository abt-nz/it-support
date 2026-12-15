#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
# Fails when server/uv.lock is out of sync with server/pyproject.toml, or when server/requirements.lock.txt (runtime,
# the relay image) or server/requirements-test.lock.txt (runtime + test extra, CI) is not what uv.lock exports. Refresh:
#   cd server && uv lock && cd .. && tools/ci/check-lock.sh --write
# Needs uv (pinned below; installed with pip when absent).
set -euo pipefail
cd "$(dirname "$0")/../.."

UV_VERSION=0.12.9
command -v uv >/dev/null || python -m pip install --quiet "uv==$UV_VERSION"

# Two exports of the one uv.lock: runtime only (the relay image) and runtime + the test extra (CI, a superset).
export_lock() { # out-file [uv export args]
	local out=$1; shift
	uv export --frozen --no-header --project server --no-emit-project --format requirements-txt "$@" -o "$out" >/dev/null
}

if [[ "${1:-}" == --write ]]; then
	uv lock --project server
	export_lock server/requirements.lock.txt
	export_lock server/requirements-test.lock.txt --extra test
	exit 0
fi

uv lock --check --project server ||
	{ echo "::error::server/uv.lock is out of sync with server/pyproject.toml: run tools/ci/check-lock.sh --write"; exit 1; }
tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT
export_lock "$tmp/runtime.txt"
export_lock "$tmp/test.txt" --extra test
diff -u server/requirements.lock.txt "$tmp/runtime.txt" && diff -u server/requirements-test.lock.txt "$tmp/test.txt" ||
	{ echo "::error::a server/requirements*.lock.txt export is stale against uv.lock: run tools/ci/check-lock.sh --write"; exit 1; }
