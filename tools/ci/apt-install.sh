#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
#
# apt-get install for CI jobs that survives a slow mirror: apt only fails over on errors, not on slowness.
# Attempt 1 uses the runner's own sources, attempt 2 only the Ubuntu archive. In each, `update` and the download
# share one time limit; unpacking and configuring come after it and are never interrupted.
# Usage: tools/ci/apt-install.sh <package>...
# env: APT_PRIMARY_LIMIT (default 180), APT_FALLBACK_LIMIT (default 480), whole seconds per attempt
set -euo pipefail

if (($# == 0)); then
  echo "usage: tools/ci/apt-install.sh <package>..." >&2
  exit 2
fi
packages=("$@")
primary_limit=${APT_PRIMARY_LIMIT:-180}
fallback_limit=${APT_FALLBACK_LIMIT:-480}
for name in primary_limit fallback_limit; do
  if [[ ! ${!name} =~ ^[1-9][0-9]*$ ]]; then
    echo "apt-install: APT_${name^^} must be a positive integer (whole seconds), got '${!name}'" >&2
    exit 2
  fi
done

# microseconds since the epoch; EPOCHREALTIME's decimal mark depends on the locale
now_us() { echo "${EPOCHREALTIME//[!0-9]/}"; }

# apt-get within what is left until $deadline. timeout runs as root under sudo and signals its whole process group,
# so apt-get and its download methods really die and their locks are released. 124 or 137 (-k) mean out of time.
limited() {
  local left duration
  left=$((deadline - $(now_us)))
  ((left > 0)) || return 124 # timeout treats 0 as "no limit"
  printf -v duration '%d.%06d' $((left / 1000000)) $((left % 1000000))
  sudo timeout -k 5 "$duration" env DEBIAN_FRONTEND=noninteractive apt-get "$@"
}

# attempt <number> <mirror> <limit> [apt option...]: sets $outcome and logs it
# What an interrupted attempt leaves behind needs no cleanup: apt resumes or replaces partial files and checks hashes.
attempt() {
  local number=$1 mirror=$2 limit=$3 start rc=0
  shift 3
  start=$(now_us)
  deadline=$((start + limit * 1000000))
  # Error-Mode=any: by default update exits 0 when it could not fetch an index
  limited "$@" -o APT::Update::Error-Mode=any update &&
    limited "$@" install --download-only -y --no-install-recommends "${packages[@]}" || rc=$?
  case $rc in
    0) outcome=ok ;;
    124 | 137) outcome=timed-out ;;
    *) outcome=failed ;;
  esac
  echo "apt-install: attempt=$number mirror=$mirror seconds=$((($(now_us) - start) / 1000000)) outcome=$outcome"
}

# the first host of the runner's mirror list, for the log only
host=$(awk -F/ '/^[a-z]+:\/\// { sub(/[ \t].*/, "", $3); print $3; exit }' /etc/apt/apt-mirrors.txt 2>/dev/null || true)

options=() # of the attempt that succeeds; the final install uses the same sources
attempt 1 "primary${host:+:$host}" "$primary_limit"
if [[ $outcome != ok ]]; then
  first=$outcome
  work=$(mktemp -d "${TMPDIR:-/tmp}/apt-install.XXXXXX")
  trap 'rm -rf "$work"' EXIT
  mkdir "$work/sources.list.d"
  # shellcheck source=/dev/null
  codename=$(. /etc/os-release && echo "$VERSION_CODENAME")
  for suite in "$codename" "$codename-updates" "$codename-security"; do
    echo "deb [signed-by=/usr/share/keyrings/ubuntu-archive-keyring.gpg] http://archive.ubuntu.com/ubuntu" \
      "$suite main universe"
  done > "$work/archive.list"
  # List-Cleanup=false keeps the indexes of the runner's own sources
  options=(-o "Dir::Etc::sourcelist=$work/archive.list" -o "Dir::Etc::sourceparts=$work/sources.list.d"
    -o APT::Get::List-Cleanup=false)
  attempt 2 archive.ubuntu.com "$fallback_limit" "${options[@]}"
  if [[ $outcome != ok ]]; then
    if [[ $first == timed-out && $outcome == timed-out ]]; then
      echo "::error::apt-install: the package mirrors are slow: both attempts ran out of time"
    else
      echo "::error::apt-install: the packages could not be downloaded from either mirror (see the apt output above)"
    fi
    exit 1
  fi
fi

# no time limit: an interrupted dpkg leaves the system half installed
sudo env DEBIAN_FRONTEND=noninteractive apt-get "${options[@]}" install --no-download -y --no-install-recommends \
  "${packages[@]}"
