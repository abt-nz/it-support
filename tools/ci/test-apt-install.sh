#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
#
# Behavioural tests for tools/ci/apt-install.sh: puts stub sudo and apt-get first on PATH, keeps the real timeout
# with limits of 1-2 s and asserts exit status, output and the calls made. No network, no root.
# Usage: tools/ci/test-apt-install.sh
# The single-quoted conditions are evaluated later by ok().
# shellcheck disable=SC2016,SC2034
set -uo pipefail

SRC=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
ROOT=$(mktemp -d "${TMPDIR:-/tmp}/apt-install-test.XXXXXX")
trap 'rm -rf "$ROOT"' EXIT

BIN=$ROOT/bin
export STUB_ROOT=$ROOT TEST_PID=$$
export LOG=$ROOT/apt.log SUDO_LOG=$ROOT/sudo.log PIDS=$ROOT/pids
# shellcheck source=/dev/null
CODENAME=$(. /etc/os-release 2>/dev/null && echo "${VERSION_CODENAME:-}")
PKGS=(wixl msitools libgtk-3-dev g++ 'xvfb=2:21.1-1')
fails=0 total=0 OUT='' ERR='' RC=0

ok() {
  total=$((total + 1))
  if ! eval "$2"; then
    fails=$((fails + 1))
    echo "FAIL: $1"
    printf '  rc=%s\n  out=%s\n  err=%s\n  calls:\n' "$RC" "$OUT" "$ERR"
    cut -f1-4,6 "$LOG" | sed 's/^/    /'
  fi
}

# ---- stubs ------------------------------------------------------------------------------------------------------
mkdir -p "$BIN" "$ROOT/tmp"
# like the real sudo, drops DEBIAN_FRONTEND; never touches anything outside the test directory
cat > "$BIN/sudo" <<'STUB'
#!/usr/bin/env bash
argv=$(printf '%s ' "$@" | tr '\t\n' '  ')
echo "$argv" >> "$SUDO_LOG"
unset DEBIAN_FRONTEND
export SUDO_ARGV=$argv
case ${1##*/} in
  timeout | env | apt-get | sh | bash | cat | test | ls | grep | -*) ;;
  rm | mkdir | cp | mv | tee | chmod | install | ln | touch)
    for a in "${@:2}"; do
      if [[ $a == /* && $a != "$STUB_ROOT"/* && $a != /dev/null ]]; then
        [[ ${1##*/} != tee ]] || cat > /dev/null
        exit 0
      fi
    done ;;
  *) exit 0 ;;
esac
[[ $1 != -* ]] || exit 1
exec "$@"
STUB
# behaviour per call: STUB_<P|F>_<UPDATE|DOWNLOAD> and STUB_INSTALL = "<seconds> <status>", or "warn" for update
cat > "$BIN/apt-get" <<'STUB'
#!/usr/bin/env bash
mirror=P phase=other list='' parts=unset strict=''
for a in "$@"; do
  case $a in
    update) phase=UPDATE ;;
    --download-only) phase=DOWNLOAD ;;
    --no-download) phase=INSTALL ;;
    *Dir::Etc::[Ss]ource[Ll]ist=*) mirror=F list=${a#*=} ;;
    *Dir::Etc::[Ss]ource[Pp]arts=*) parts=${a#*=} ;;
    *APT::Update::Error-Mode=any) strict=1 ;;
  esac
done
under=no p=$PPID
while [[ $p -gt 1 && $p -ne $TEST_PID ]]; do
  [[ $(cat "/proc/$p/comm") != timeout ]] || under=yes
  p=$(awk '/^PPid:/ { print $2 }' "/proc/$p/status")
done
printf '%s\t%s\t%s\t%s\t%s\t %s \n' "$mirror" "$phase" "$under" "${DEBIAN_FRONTEND:-unset}" \
  "${SUDO_ARGV:-none}" "$*" >> "$LOG"
if [[ $mirror == F ]]; then
  # keep what apt was given: the sources file and the number of files in the parts directory
  cp "$list" "$STUB_ROOT/sources.$phase" 2>/dev/null
  n=0
  [[ ! -d $parts ]] || n=$(find "$parts" -type f \( -name '*.list' -o -name '*.sources' \) | wc -l)
  echo "$phase list=$list parts=$parts files=$n" >> "$STUB_ROOT/fallback.log"
fi
case $phase in
  INSTALL) spec=${STUB_INSTALL:-0 0} ;;
  UPDATE | DOWNLOAD) v=STUB_${mirror}_$phase; spec=${!v:-0 0} ;;
  *) exit 0 ;;
esac
if [[ $spec == warn ]]; then
  if [[ -n $strict ]]; then echo 'E: Failed to fetch InRelease' >&2; exit 100; fi
  echo 'W: Failed to fetch InRelease  Connection failed' >&2
  echo 'W: Some index files failed to download. They have been ignored, or old ones used instead.' >&2
  exit 0
fi
read -r secs status <<< "$spec"
echo "$$" >> "$PIDS"
# the sleep is a recorded child, like a download method of apt-get: it has to die with it
if [[ $secs != 0 ]]; then sleep "$secs" & echo $! >> "$PIDS"; wait $!; fi
echo "$mirror $phase" >> "$STUB_ROOT/finished.log"
[[ $status == 0 ]] || echo "E: stub $phase failed" >&2
exit "$status"
STUB
chmod +x "$BIN/sudo" "$BIN/apt-get"

# ---- helpers ----------------------------------------------------------------------------------------------------
# run [VAR=value ...] -- [package ...]
run() {
  local envs=()
  while [[ $1 != -- ]]; do envs+=("$1"); shift; done
  shift
  : > "$LOG"; : > "$SUDO_LOG"; : > "$PIDS"
  : > "$ROOT/finished.log"; : > "$ROOT/fallback.log"
  rm -f "$ROOT"/sources.*
  env -u DEBIAN_FRONTEND PATH="$BIN:$PATH" TMPDIR="$ROOT/tmp" APT_PRIMARY_LIMIT=5 APT_FALLBACK_LIMIT=5 \
    "${envs[@]}" "$SRC/apt-install.sh" "$@" < /dev/null > "$ROOT/out" 2> "$ROOT/err"
  RC=$?
  OUT=$(cat "$ROOT/out") ERR=$(cat "$ROOT/err")
  cat "$LOG" "$SUDO_LOG" >> "$ROOT/all-calls"
  cat "$ROOT"/sources.* >> "$ROOT/all-sources" 2>/dev/null
}
# the calls made, as "P:UPDATE P:DOWNLOAD ..."
seq_of() { awk -F'\t' '$2 != "other" { printf "%s%s:%s", s, $1, $2; s = " " }' "$LOG"; }
# attempt <1|2> <outcome>: exactly one well-formed line for that attempt
attempt() {
  local mirror='primary(:[^ ]+)?'
  [[ $1 == 1 ]] || mirror='archive\.ubuntu\.com'
  [[ $(grep -c "^apt-install: attempt=$1 " "$ROOT/out") == 1 ]] &&
    grep -qE "^apt-install: attempt=$1 mirror=$mirror seconds=[0-9]+ outcome=$2\$" "$ROOT/out"
}
attempts() { [[ $(grep -c '^apt-install: attempt=' "$ROOT/out") == "$1" ]]; }
error_line() { grep -h '^::error::' "$ROOT/out" "$ROOT/err"; }
# update and download run under timeout inside sudo; the install runs under no timeout at all
limits_placed() {
  awk -F'\t' '
    $5 == "none" { bad = 1 }
    $2 == "UPDATE" || $2 == "DOWNLOAD" { if ($3 != "yes" || " " $5 !~ /[ \/]timeout /) bad = 1 }
    $2 == "INSTALL" { if ($3 != "no" || " " $5 ~ /[ \/]timeout /) bad = 1 }
    END { exit bad }' "$LOG"
}
noninteractive() { awk -F'\t' '$4 != "noninteractive" { bad = 1 } END { exit bad || NR == 0 }' "$LOG"; }
no_sudo_options() { ! grep -q '^-' "$SUDO_LOG"; }
all_dead() { local p; while read -r p; do ! kill -0 "$p" 2>/dev/null || return 1; done < "$PIDS"; }
# the package list reaches every download and install call whole
whole_list() {
  local phase args p n=0
  while IFS=$'\t' read -r _ phase _ _ _ args; do
    [[ $phase == DOWNLOAD || $phase == INSTALL ]] || continue
    n=$((n + 1))
    for p in "${PKGS[@]}"; do [[ $args == *" $p "* ]] || return 1; done
    [[ $args == *' -y '* && $args == *' --no-install-recommends '* ]] || return 1
  done < "$LOG"
  ((n >= 2))
}
own_sources_kept() { ! grep -qiE 'Dir::Etc::source| -c ' <(awk -F'\t' '$1 == "P" { print $6 }' "$LOG"); }
# every call of attempt 2, the install included, uses one sources file and no parts of the runner
second_source_used() {
  local f=$ROOT/fallback.log
  grep -q '^UPDATE ' "$f" && grep -q '^DOWNLOAD ' "$f" &&
    [[ $(cut -d' ' -f2- "$f" | sort -u | wc -l) == 1 ]] &&
    grep -qE ' list=[^ ]+ parts=[^ ]* files=0$' "$f" &&
    ! grep -qE 'parts=(unset|/etc/apt)' "$f"
}
good_sources() {
  local f=$ROOT/sources.UPDATE s
  [[ -s $f ]] || return 1
  local body
  body=$(grep -vE '^[[:space:]]*(#|$)' "$f")
  [[ $body == *http://archive.ubuntu.com/ubuntu* && $body != *azure* ]] || return 1
  grep -qiE 'signed-by.*ubuntu-archive-keyring' <<< "$body" || return 1
  grep -qw main <<< "$body" && grep -qw universe <<< "$body" || return 1
  [[ -z $CODENAME ]] && return 0
  for s in "$CODENAME" "$CODENAME-updates" "$CODENAME-security"; do
    grep -qE "(^|[[:space:]])$s([[:space:]]|\$)" <<< "$body" || return 1
  done
}

# ---- attempt 1 works --------------------------------------------------------------------------------------------
run -- "${PKGS[@]}"
ok 'ok: exit 0' '[[ $RC == 0 ]]'
ok 'ok: update, download, install last' '[[ $(seq_of) == "P:UPDATE P:DOWNLOAD P:INSTALL" ]]'
ok 'ok: one log line' 'attempt 1 ok && attempts 1'
ok 'ok: runner sources unchanged' own_sources_kept
ok 'ok: limits on update and download only' limits_placed
ok 'ok: noninteractive reaches apt through sudo' noninteractive
ok 'ok: sudo without options' no_sudo_options
ok 'ok: package list whole' whole_list
ok 'ok: no error annotation' '! error_line > /dev/null'

# ---- attempt 1 is too slow --------------------------------------------------------------------------------------
run APT_PRIMARY_LIMIT=1 STUB_P_UPDATE='8 0' -- "${PKGS[@]}"
ok 'slow update: exit 0' '[[ $RC == 0 ]]'
ok 'slow update: second mirror' '[[ $(seq_of) == "P:UPDATE F:UPDATE F:DOWNLOAD F:INSTALL" ]]'
ok 'slow update: log lines' 'attempt 1 timed-out && attempt 2 ok && attempts 2'
ok 'slow update: apt-get was killed' 'all_dead && ! grep -q "^P UPDATE" "$ROOT/finished.log"'

run APT_PRIMARY_LIMIT=1 STUB_P_DOWNLOAD='8 0' -- "${PKGS[@]}"
ok 'slow download: exit 0' '[[ $RC == 0 ]]'
ok 'slow download: second mirror, install last' \
  '[[ $(seq_of) == "P:UPDATE P:DOWNLOAD F:UPDATE F:DOWNLOAD F:INSTALL" ]]'
ok 'slow download: log lines' 'attempt 1 timed-out && attempt 2 ok && attempts 2'
ok 'slow download: apt-get was killed' 'all_dead && ! grep -q "^P DOWNLOAD" "$ROOT/finished.log"'
ok 'slow download: install uses the second source' second_source_used
ok 'slow download: generated sources' good_sources
ok 'slow download: limits placed' limits_placed
ok 'slow download: noninteractive' noninteractive
ok 'slow download: sudo without options' no_sudo_options
ok 'slow download: package list whole' whole_list

run APT_PRIMARY_LIMIT=2 STUB_P_UPDATE='1.5 0' STUB_P_DOWNLOAD='1.5 0' -- "${PKGS[@]}"
ok 'one deadline: update and download together are over it' 'attempt 1 timed-out && attempt 2 ok'
ok 'one deadline: exit 0 from the second mirror' '[[ $RC == 0 && $(seq_of) == *F:INSTALL ]]'

# ---- attempt 1 fails --------------------------------------------------------------------------------------------
for phase in UPDATE DOWNLOAD; do
  run "STUB_P_$phase=0 100" -- "${PKGS[@]}"
  ok "failed $phase: exit 0" '[[ $RC == 0 ]]'
  ok "failed $phase: log lines" 'attempt 1 failed && attempt 2 ok && attempts 2'
  ok "failed $phase: install from the second source" 'second_source_used && [[ $(seq_of) == *F:INSTALL ]]'
done

run STUB_P_UPDATE=warn -- "${PKGS[@]}"
ok 'update that only warns is not good' '[[ $RC == 0 ]] && attempt 1 failed && attempt 2 ok'

# ---- both attempts fail -----------------------------------------------------------------------------------------
run APT_PRIMARY_LIMIT=1 APT_FALLBACK_LIMIT=1 STUB_P_DOWNLOAD='8 0' STUB_F_UPDATE='8 0' -- "${PKGS[@]}"
ok 'both slow: exit 1' '[[ $RC == 1 ]]'
ok 'both slow: log lines' 'attempt 1 timed-out && attempt 2 timed-out && attempts 2'
ok 'both slow: annotation says mirrors are slow' 'error_line | grep -i mirror | grep -qi slow'
ok 'both slow: no install' '! grep -q -- --no-download "$LOG"'
ok 'both slow: apt-get was killed' all_dead

run STUB_P_UPDATE='0 100' STUB_F_DOWNLOAD='0 100' -- "${PKGS[@]}"
ok 'both fail: exit 1' '[[ $RC == 1 ]]'
ok 'both fail: log lines' 'attempt 1 failed && attempt 2 failed && attempts 2'
ok 'both fail: annotation says download failed' 'error_line | grep -qi download && ! error_line | grep -qi slow'
ok 'both fail: no install' '! grep -q -- --no-download "$LOG"'

run APT_PRIMARY_LIMIT=1 STUB_P_UPDATE='8 0' STUB_F_UPDATE='0 100' -- "${PKGS[@]}"
ok 'slow then failed: exit 1, not reported as slow' \
  '[[ $RC == 1 ]] && error_line | grep -qi download && ! error_line | grep -qi slow'

# ---- final install ----------------------------------------------------------------------------------------------
run STUB_INSTALL='0 42' -- "${PKGS[@]}"
ok 'failed install: non-zero' '[[ $RC != 0 ]]'
ok 'failed install: no second attempt' '[[ $(seq_of) == "P:UPDATE P:DOWNLOAD P:INSTALL" ]] && attempts 1'

run APT_PRIMARY_LIMIT=1 APT_FALLBACK_LIMIT=1 STUB_INSTALL='2.5 0' -- "${PKGS[@]}"
ok 'long install: exit 0' '[[ $RC == 0 ]]'
ok 'long install: not interrupted' 'grep -q "^P INSTALL" "$ROOT/finished.log" && limits_placed'

# ---- bad arguments ----------------------------------------------------------------------------------------------
run --
ok 'no packages: exit 2 and usage on stderr' '[[ $RC == 2 && -n $ERR ]]'
ok 'no packages: no apt call' '[[ ! -s $LOG ]]'

for var in APT_PRIMARY_LIMIT APT_FALLBACK_LIMIT; do
  for bad in abc 0 -5 1.5 10s; do
    run "$var=$bad" -- "${PKGS[@]}"
    ok "$var=$bad: exit 2 with a message" '[[ $RC == 2 && -n $OUT$ERR ]]'
    ok "$var=$bad: no apt call" '[[ ! -s $LOG ]]'
  done
done

# ---- signature checks, over every call and generated file above -------------------------------------------------
WEAK='allow-unauthenticated|allow-insecure|force-yes|trusted *[=:] *"?yes'
WEAK+='|(AllowInsecureRepositories|AllowUnauthenticated|AllowDowngradeToInsecureRepositories)[= ]+"?(true|yes|1)'
ok 'no weakened signature check' \
  '[[ -s $ROOT/all-sources ]] && ! grep -qiE -- "$WEAK" "$ROOT/all-calls" "$ROOT/all-sources"'

echo "$((total - fails))/$total checks passed"
((fails == 0))
