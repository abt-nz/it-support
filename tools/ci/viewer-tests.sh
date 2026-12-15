#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
# Run the viewer tests (server/src/it_support/viewer/viewer.test.js) with jsdom, so the DOM tests RUN, and fail
# when anything failed OR was skipped (a skipped DOM test means jsdom did not resolve: `npm ci` at the repo root
# first). Output is the TAP stream of `node --test`; the verdict is read from its summary lines.
#
# Usage: tools/ci/viewer-tests.sh        (from anywhere; needs node >= 20 and the root node_modules)
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
cd "$ROOT"

[[ -d node_modules/jsdom ]] || { echo "!! node_modules/jsdom is missing: run 'npm ci' in $ROOT first" >&2; exit 1; }

LOG="$(mktemp "${TMPDIR:-/tmp}/viewer-tests.XXXXXX")"
trap 'rm -f "$LOG"' EXIT

status=0
node --test --test-reporter=tap server/src/it_support/viewer/ 2>&1 | tee "$LOG" || status=$?

summary() { sed -n "s/^# $1 \([0-9][0-9]*\)\$/\1/p" "$LOG" | tail -n 1; }
tests="$(summary tests)"
pass="$(summary pass)"
fail="$(summary fail)"
skipped="$(summary skipped)"
echo ">> tests=${tests:-?} pass=${pass:-?} fail=${fail:-?} skipped=${skipped:-?}"

[[ "$status" == 0 ]] || { echo "!! node --test exited with $status" >&2; exit 1; }
[[ -n "$tests" && "$tests" -gt 0 ]] || { echo "!! no tests ran" >&2; exit 1; }
[[ "$fail" == 0 ]] || { echo "!! $fail test(s) failed" >&2; exit 1; }
[[ "$skipped" == 0 ]] || { echo "!! $skipped test(s) skipped (jsdom not resolved?)" >&2; exit 1; }
[[ "$pass" == "$tests" ]] || { echo "!! pass ($pass) differs from tests ($tests)" >&2; exit 1; }
