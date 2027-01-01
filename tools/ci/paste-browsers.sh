#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
# Paste into the real Edge and Chrome on a GitHub-hosted Windows runner: runs TestPasteIntoBrowsers and says what its
# log means. Run from the repository root. Exit 1: a paste defect, or a test that did not run whole. Exit 2: the scene
# failed twice, so there is no verdict. A failed scene is red too, so that silence never looks like success.
set -euo pipefail

if [ "${GITHUB_ACTIONS:-}" != "true" ]; then
  echo "refusing to run outside GitHub Actions: it changes browser policies of the machine" >&2
  exit 1
fi

# the welcome pages of Edge would cover the test page
MSYS2_ARG_CONV_EXCL='*' reg add 'HKLM\SOFTWARE\Policies\Microsoft\Edge' /v HideFirstRunExperience /t REG_DWORD /d 1 /f

# a browser that already runs is a candidate reader of the clipboard too
for exe in msedge.exe chrome.exe; do
  count="$(MSYS2_ARG_CONV_EXCL='*' tasklist /FI "IMAGENAME eq $exe" /NH | grep -ci "$exe" || true)"
  echo "running before the test: $exe $count"
done

tmp="${RUNNER_TEMP:?}"
tmp="$(cygpath -u "$tmp")"
cd daemon

cleanup() { rm -f helper/zz-winres.json helper/rsrc_windows_amd64.syso; }
trap cleanup EXIT
# walk needs the common controls v6 manifest: the .syso must lie in the package of the test (as in pr.yml)
sed 's/@[A-Z_]*@/it-support/g' winres/winres.json.tmpl > helper/zz-winres.json
go run github.com/tc-hib/go-winres@v0.3.3 make --arch amd64 --in helper/zz-winres.json --out helper/rsrc
test -f helper/rsrc_windows_amd64.syso

run() {
  go test ./helper -gcflags='github.com/lxn/walk=-d=variablemakehash=qn' \
    -run '^TestPasteIntoBrowsers$' -count=1 -v -timeout 25m 2>&1 | tee "$1" || true
}

# the versions and the rows, for the summary of the run
summary() {
  [ -n "${GITHUB_STEP_SUMMARY:-}" ] || return 0
  {
    echo "### Paste into browsers, attempt $2"
    echo '```'
    grep -oE '(VERDICT|PROBE) .*' "$1" || echo "no PROBE line"
    echo '```'
  } >> "$(cygpath -u "$GITHUB_STEP_SUMMARY")"
}

for attempt in 1 2; do
  log="$tmp/paste-browsers-$attempt.log"
  run "$log"
  summary "$log" "$attempt"
  if grep -q 'DEFECT:' "$log"; then
    echo "::error title=Paste defect::see the DEFECT and VERDICT lines of the log"
    exit 1
  fi
  if ! grep -q 'PRECONDITION:' "$log"; then
    break
  fi
  if [ "$attempt" = 2 ]; then
    echo "::error title=Scene failed, no verdict::see the PRECONDITION lines of the log"
    exit 2
  fi
  echo "::warning title=Scene failed::running the test once more"
done

if grep -Eq -- '--- SKIP' "$log"; then
  echo "::error::a test was skipped"
  exit 1
fi
grep -q -- '--- PASS: TestPasteIntoBrowsers ' "$log" || { echo "::error::TestPasteIntoBrowsers did not pass"; exit 1; }
for row in own_never_before own_nowindow; do
  grep -q "PROBE browser=none .* row=$row " "$log" || { echo "::error::no PROBE row $row"; exit 1; }
done
for browser in edge chrome; do
  for row in person plain password dead own_never_behind hold flag_off; do
    grep -q "PROBE browser=$browser .* row=$row " "$log" || { echo "::error::no PROBE row $row of $browser"; exit 1; }
  done
done
