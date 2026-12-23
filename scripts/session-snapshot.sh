#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
# State of the last scheduled dependency scan, for the start of an agent session (see docs/ci.md, "Dependency scan").
# Read-only (GET requests with gh, parsed with jq). A line that starts with ⚠ needs a look.
#
# Usage: scripts/session-snapshot.sh
# Exit status: always 0.

REPO=abt-nz/it-support
WORKFLOW=dependency-scan.yml
MAX_AGE=$((48 * 3600))
# seconds since a GitHub timestamp, with or without a fraction and a zone offset
AGE='def age: capture("^(?<t>[0-9-]{10}T[0-9:]{8})([.][0-9]+)?(?<z>Z|[+-][0-9]{2}:[0-9]{2})$")
  | now - ((.t + "Z" | fromdateiso8601)
      - (if .z == "Z" then 0
         else (if .z[0:1] == "-" then -1 else 1 end) * ((.z[1:3] | tonumber) * 3600 + (.z[4:6] | tonumber) * 60)
         end))
  | floor;'
FAILED='.jobs[] | select(.conclusion != "success" and .conclusion != "skipped")'
# the annotation titles of tools/ci/vuln_scan.py and install-scanner.sh
TITLES='.[] | .title | select(. == "Vulnerability found" or . == "Exception expired" or . == "Could not check")'

unknown() {
	echo "dependency scan: state unknown ($1)"
	exit 0
}
warn() {
	echo "⚠ dependency scan: $1"
	exit 0
}
get() { timeout 10 gh api "repos/$REPO/$1" 2>/dev/null; }
# field <json> <filter>: one non-empty value, or failure
field() {
	local value
	value=$(jq -r "$AGE $2" <<<"$1" 2>/dev/null) && [[ -n $value && $value != null ]] && printf '%s\n' "$value"
}

command -v gh >/dev/null || unknown "gh is not installed"
command -v jq >/dev/null || unknown "jq is not installed"

workflow=$(get "actions/workflows/$WORKFLOW") || unknown "gh api failed"
state=$(field "$workflow" '.state') || unknown "unexpected answer"
[[ $state == active ]] || warn "the workflow is $state"

runs=$(get "actions/workflows/$WORKFLOW/runs?event=schedule&branch=main&status=completed&per_page=1") ||
	unknown "gh api failed"
count=$(field "$runs" '.workflow_runs | arrays | length') || unknown "unexpected answer"
if [[ $count == 0 ]]; then
	age=$(field "$workflow" '.created_at | age') || unknown "unexpected answer"
	((age <= MAX_AGE)) || warn "no scheduled run yet"
	echo "dependency scan: no scheduled run yet"
	exit 0
fi

age=$(field "$runs" '.workflow_runs[0].created_at | age') || unknown "unexpected answer"
((age <= MAX_AGE)) || warn "the last scheduled run is $((age / 3600)) h old"
created=$(field "$runs" '.workflow_runs[0].created_at') || unknown "unexpected answer"
conclusion=$(field "$runs" '.workflow_runs[0].conclusion') || unknown "unexpected answer"
if [[ $conclusion == success ]]; then
	echo "dependency scan: ok, $created"
	exit 0
fi

url=$(field "$runs" '.workflow_runs[0].html_url')
run=$(field "$runs" '.workflow_runs[0].id')
what='' failed=''
if jobs=$(get "actions/runs/$run/jobs?per_page=100"); then
	failed=$(field "$jobs" "[$FAILED | .name] | unique | join(\", \")")
	titles='' complete=1
	for job in $(field "$jobs" "$FAILED | .id"); do
		if notes=$(get "check-runs/$job/annotations"); then
			titles+=$(field "$notes" "$TITLES")$'\n'
		else
			complete=''
		fi
	done
	[[ -z $complete ]] || what=$(printf '%s' "$titles" | sed '/^$/d' | sort -u | paste -sd, - | sed 's/,/, /g')
fi
warn "${what:-$conclusion}${failed:+ in $failed}, $created $url"
