#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
# The python job of .github/workflows/pr.yml: preflight, then pytest over server/tests where a SKIPPED test fails the job
# unless it is on the allow-list below. A skip is how a missing tool (ffmpeg, wixl, go) or a missing dependency
# silently turns a check green, so the tools and imports are required up front and the only skips tolerated are the
# two environment-dependent ones that cannot be avoided on a runner.
#
# Usage: tools/ci/python-tests.sh [pytest args...]      env: PY (default python)
set -euo pipefail
cd "$(dirname "$0")/../.."

PY="${PY:-python}"

# --- preflight: the environment must be complete, nothing may be skipped for lack of it -------------------------
"$PY" -c 'import fastapi, cryptography, websockets, PIL, httpx, jsonschema' ||
	{ echo "::error::the Python environment lacks a dependency (fastapi, cryptography, websockets, PIL, httpx, jsonschema)"; exit 1; }
for tool in ffmpeg ffprobe go wixl tesseract pwsh; do
	command -v "$tool" >/dev/null || { echo "::error::$tool is missing: its tests would be skipped, not run"; exit 1; }
done
# support_find_text: the real-OCR test needs the eng and rus language packs and the DejaVu Sans font
langs="$(tesseract --list-langs 2>/dev/null || true)"
for lang in eng rus; do
	grep -qx "$lang" <<<"$langs" ||
		{ echo "::error::tesseract language pack '$lang' is missing (tesseract-ocr-$lang): the real-OCR test would be skipped"; exit 1; }
done
font_ok=0
for f in /usr/share/fonts/truetype/dejavu/DejaVuSans.ttf /usr/share/fonts/dejavu/DejaVuSans.ttf /usr/share/fonts/TTF/DejaVuSans.ttf; do
	[[ -f "$f" ]] && font_ok=1
done
[[ "$font_ok" == 1 ]] || { echo "::error::the DejaVu Sans font is missing (fonts-dejavu-core): the real-OCR test would be skipped"; exit 1; }

# --- skips that stay allowed: file and reason, matched exactly -------------------------------------------------
ALLOWED_SKIPS=(
	# POSIX ACLs depend on the filesystem under the runner
	'^server/tests/vendor/test_safe_fs_bounded\.py:[0-9]+: filesystem takes no POSIX ACL here$'
	# the two contract tests that rely on directory modes are meaningless as root
	'^server/tests/contract/test_contract_safety\.py:[0-9]+: root ignores directory modes$'
)

log="$(mktemp)"
trap 'rm -f "$log"' EXIT
set +e
"$PY" -m pytest server/tests -q -rs -p no:cacheprovider "$@" 2>&1 | tee "$log"
rc=${PIPESTATUS[0]}
set -e
[[ "$rc" == 0 ]] || exit "$rc"

bad=0
while IFS= read -r line; do
	# "SKIPPED [2] path:line: reason"
	entry="${line#SKIPPED \[*\] }"
	ok=0
	for re in "${ALLOWED_SKIPS[@]}"; do
		if [[ "$entry" =~ $re ]]; then ok=1; break; fi
	done
	if [[ "$ok" == 0 ]]; then
		echo "::error::skipped test not on the allow-list: $entry"
		bad=1
	fi
done < <(grep -E '^SKIPPED \[' "$log" || true)
[[ "$bad" == 0 ]] || exit 1
echo "no unexpected skips"
