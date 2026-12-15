#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
#
# Fails (exit 1, lists the offenders) when a tracked source file lacks the two licence header lines within its
# first 5 lines. Usage: tools/ci/check-spdx.sh [file...]   (no arguments: every tracked file in the repository;
# named files are resolved against the caller's cwd and must exist, otherwise the check fails)
set -euo pipefail

# ---- which files need the header ------------------------------------------------------------------------------
# Included by extension (matched on the file name) or by exact base name:
INCLUDE_EXT='go py sh js html css wxs yml yaml toml'
INCLUDE_NAME='Dockerfile go.mod'   # also Dockerfile.* and *.Dockerfile; extensionless files with a #! first line
# Excluded even if they match the include lists (full repository paths; a trailing / means a directory prefix).
# Everything not included above is simply out of scope: md, json (no comments), go.sum, package-lock.json,
# LICENSE, dotfiles, *.example, winres.json.tmpl.
EXCLUDE_PATHS=''
# ----------------------------------------------------------------------------------------------------------------

LINE1='SPDX-License-Identifier: AGPL-3.0-only'
# Copyright line: any year >= MIN_YEAR, or a range START-END with START >= MIN_YEAR and END >= START.
MIN_YEAR=2026
COPY_RE='Copyright \(c\) ([0-9]{4})(-([0-9]{4}))? Andrei Shvechkov'

caller=$PWD
cd "$(git rev-parse --show-toplevel)"
top=$(pwd -P)

selected() {
  local f=$1 base ext e p
  base=${f##*/}
  for p in $EXCLUDE_PATHS; do
    case $p in */) [[ $f == "$p"* ]] && return 1 ;; *) [[ $f == "$p" ]] && return 1 ;; esac
  done
  for e in $INCLUDE_NAME; do [[ $base == "$e" || $base == "$e".* ]] && return 0; done
  [[ $base == *.Dockerfile ]] && return 0
  if [[ $base != *.* ]]; then
    # extensionless: a script only when it starts with a shebang
    [[ $(head -c 2 -- "$f" 2>/dev/null | tr -d '\0') == '#!' ]] && return 0
    return 1
  fi
  ext=${base##*.}
  for e in $INCLUDE_EXT; do [[ $ext == "$e" ]] && return 0; done
  return 1
}

year_ok() { # head5 text -> 0 when some line carries a valid Copyright line
  local text=$1 line s e
  while IFS= read -r line; do
    if [[ $line =~ $COPY_RE ]]; then
      s=$((10#${BASH_REMATCH[1]}))
      e=${BASH_REMATCH[3]:-}
      ((s >= MIN_YEAR)) || continue
      if [[ -n $e ]]; then ((10#$e >= s)) || continue; fi
      return 0
    fi
  done <<<"$text"
  return 1
}

missing=()
if (($#)); then
  files=()
  for a in "$@"; do
    if [[ $a == /* ]]; then abs=$a; else abs=$caller/$a; fi
    abs=$(realpath -m -- "$abs")
    if [[ ! -e $abs ]]; then missing+=("$a (does not exist)"); continue; fi
    if [[ ! -f $abs ]]; then missing+=("$a (not a regular file)"); continue; fi
    if [[ $abs != "$top"/* ]]; then missing+=("$a (outside the repository)"); continue; fi
    files+=("${abs#"$top"/}")
  done
else
  mapfile -d '' -t files < <(git ls-files -z)
fi

if ((${#missing[@]})); then
  echo "check-spdx: named files cannot be checked:" >&2
  printf '  %s\n' "${missing[@]}" >&2
  exit 1
fi

bad=()
n=0
for f in "${files[@]}"; do
  [[ -f $f ]] || continue
  selected "$f" || continue
  n=$((n + 1))
  head5=$(head -n 5 -- "$f")
  if [[ $head5 != *"$LINE1"* ]] || ! year_ok "$head5"; then bad+=("$f"); fi
done

if ((${#bad[@]})); then
  echo "check-spdx: ${#bad[@]} of $n source files lack the licence header (SPDX-License-Identifier + Copyright (c) $MIN_YEAR or later Andrei Shvechkov, first 5 lines):" >&2
  printf '  %s\n' "${bad[@]}" >&2
  exit 1
fi
echo "check-spdx: $n source files carry the licence header"
