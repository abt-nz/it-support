#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
#
# Behavioural tests for the Authenticode signing of daemon/build.sh: signs with a throwaway certificate and puts
# recording wrappers for osslsigncode, go, git and dirname first on PATH, then asserts that the certificate password
# reaches no argument, environment or output of them and that the exe is signed. It runs the real build three times
# and rebuilds daemon/dist. The timestamp server is not called.
# Usage: tools/ci/test-sign-build.sh   (needs go, git, openssl and osslsigncode)
set -uo pipefail

REPO=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)
for tool in go git openssl osslsigncode dirname sha256sum stat; do
  command -v "$tool" >/dev/null || { echo "FAIL: the tool '$tool' is not installed" >&2; exit 1; }
done
ROOT=$(mktemp -d "${TMPDIR:-/tmp}/sign-build-test.XXXXXX") || exit 1
trap 'rm -rf "$ROOT"' EXIT
BIN=$ROOT/bin
mkdir -p "$BIN" "$ROOT/real"
export SIGN_TEST_REAL=$ROOT/real
REAL_OSSL=$(command -v osslsigncode)
fails=0 total=0 RC=0 RUN=''

# check <message> <command...>: the command must succeed
check() {
  local what=$1
  shift
  total=$((total + 1))
  if ! "$@"; then
    fails=$((fails + 1))
    echo "FAIL: ${RUN##*/}: $what"
  fi
}
# status 1 only: grep's status 2 (an error) is not "not found"
not() { "$@"; (($? == 1)); }

# ---- wrappers ---------------------------------------------------------------------------------------------------
# Each call leaves <tool>.<random>.args and .env (both NUL separated) in $SIGN_TEST_REC, then runs the real program.
for tool in go git dirname osslsigncode; do
  command -v "$tool" >"$ROOT/real/$tool"
  cat >"$BIN/$tool" <<'STUB'
#!/usr/bin/env bash
name=${0##*/}
rec=$(mktemp "$SIGN_TEST_REC/$name.XXXXXX") || exit 97
cat "/proc/$$/environ" >"$rec.env"
printf '%s\0' "$@" >"$rec.args"
real=$(<"$SIGN_TEST_REAL/$name")
if [[ $name == osslsigncode ]]; then
  args=()
  while (($#)); do
    case $1 in
      -t) # no timestamp: the server is not called
        shift
        (($#)) && shift
        continue ;;
      -readpass)
        printf '%s' "${2:-}" >"$rec.path"
        stat -c %a -- "${2:-}" >"$rec.mode"
        dir=${2:-}
        stat -c %a -- "${dir%/*}" >"$rec.dirmode" ;;
    esac
    args+=("$1")
    shift
  done
  set -- "${args[@]}"
fi
exec "$real" "$@"
STUB
  chmod +x "$BIN/$tool"
done

# ---- certificate ------------------------------------------------------------------------------------------------
MARKER=pwmarker${RANDOM}${RANDOM}${RANDOM}
# a leading dash, a space, both quotes, $, backslash and %
PASSWORD="-$MARKER a'b\"c \$HOME d\\n %s"
printf '%s\n' "$PASSWORD" >"$ROOT/passphrase"
openssl req -x509 -newkey rsa:2048 -nodes -days 2 -subj '/CN=throwaway code signing test' \
  -addext 'extendedKeyUsage=codeSigning' -keyout "$ROOT/key.pem" -out "$ROOT/cert.pem" 2>"$ROOT/openssl.log" &&
  openssl pkcs12 -export -inkey "$ROOT/key.pem" -in "$ROOT/cert.pem" -passout "file:$ROOT/passphrase" \
    -out "$ROOT/cert.pfx" 2>>"$ROOT/openssl.log" &&
  openssl pkcs12 -export -inkey "$ROOT/key.pem" -in "$ROOT/cert.pem" -passout pass: \
    -out "$ROOT/nopass.pfx" 2>>"$ROOT/openssl.log" ||
  { echo "FAIL: openssl could not make the test certificate:" >&2; cat "$ROOT/openssl.log" >&2; exit 1; }

# The variable build.sh keeps the password in: the caller exports one of the same name, which must not make the
# script's own copy an exported one.
mapfile -t HOLDERS < <(sed -nE \
  's/^[[:space:]]*(declare[[:space:]]+([-+][A-Za-z-]+[[:space:]]+)*)?([A-Za-z_][A-Za-z0-9_]*)="?\$\{?SUPPORT_SIGN_PASS([^A-Za-z0-9_].*)?$/\3/p' \
  "$REPO/daemon/build.sh")
check "found no 'NAME=\$SUPPORT_SIGN_PASS' assignment in daemon/build.sh" test "${#HOLDERS[@]}" -gt 0

# ---- runs -------------------------------------------------------------------------------------------------------
# build <name> <pfx> [password]: runs daemon/build.sh with an exported SUPPORT_SIGN_PASS, or none without the third
# argument; sets RUN (records, output in $RUN.out, TMPDIR $RUN/tmp) and RC
build() {
  RUN=$ROOT/$1
  mkdir -p "$RUN/rec" "$RUN/tmp"
  (
    unset BRAND_FILE SUPPORT_RELEASE SUPPORT_REQUIRE_RELEASE_KEY SUPPORT_VERSION SUPPORT_SIGN_URL \
      SUPPORT_SIGN_PASS RELEASE_PUBKEY RELEASE_PUBKEY_NEXT GOTMPDIR
    for name in "${HOLDERS[@]}"; do export "$name=decoy"; done
    export PATH="$BIN:$PATH" TMPDIR="$RUN/tmp" SIGN_TEST_REC="$RUN/rec" SUPPORT_SIGN_PFX="$2"
    if (($# > 2)); then export SUPPORT_SIGN_PASS="$3"; fi
    exec "$REPO/daemon/build.sh"
  ) >"$RUN.out" 2>&1
  RC=$?
}
show_output() { echo "--- last lines of the build output"; tail -n 20 "$RUN.out"; }

# the records of a tool: <tool> <suffix>
records() { compgen -G "$RUN/rec/$1.*.$2"; }

wrappers_ran() {
  local tool
  for tool in go git dirname osslsigncode; do
    check "the $tool wrapper has no record" test -n "$(records "$tool" args)"
  done
}
no_marker() {
  check "the password is in an argument of a program" not grep -raqF --include='*.args' -- "$MARKER" "$RUN/rec"
  check "the password is in the environment of a program" not grep -raqF --include='*.env' -- "$MARKER" "$RUN/rec"
  check "the password is in the build output" not grep -aqF -- "$MARKER" "$RUN.out"
}
# has_arg <argument>: some osslsigncode call got exactly this argument
has_arg() {
  local f
  for f in $(records osslsigncode args); do
    if grep -zqxF -e "$1" "$f"; then return 0; fi
  done
  return 1
}
password_file() {
  local path mode dirmode
  path=$(cat "$RUN"/rec/osslsigncode.*.path 2>/dev/null)
  mode=$(cat "$RUN"/rec/osslsigncode.*.mode 2>/dev/null)
  dirmode=$(cat "$RUN"/rec/osslsigncode.*.dirmode 2>/dev/null)
  check "osslsigncode got no -readpass <file>" test -n "$path"
  check "-pass was used together with a password" not has_arg -pass
  check "the password file has mode '$mode', not 600" test "$mode" = 600
  check "the folder of the password file has mode '$dirmode', not 700" test "$dirmode" = 700
  check "the password file '$path' is not below TMPDIR" test "${path#"$RUN/tmp/"}" != "$path"
  check "the password file is still there" test ! -e "$path"
  check "a file with the password is left in TMPDIR" not grep -rqF -- "$MARKER" "$RUN/tmp"
}
signed_exe() {
  local exe sums=$REPO/daemon/dist/SHA256SUMS
  exe=$(compgen -G "$REPO/daemon/dist/*-windows-amd64.exe")
  check "there is no Windows exe in daemon/dist" test -f "$exe"
  if ! "$REAL_OSSL" verify -CAfile "$ROOT/cert.pem" -in "$exe" >"$RUN.verify" 2>&1; then
    tail -n 20 "$RUN.verify"
    check "the exe has no valid signature of the test certificate" false
  fi
  check "SHA256SUMS does not list the exe" grep -qF -- "${exe##*/}" "$sums"
  check "SHA256SUMS does not match daemon/dist" \
    env -C "$REPO/daemon/dist" sha256sum --quiet -c SHA256SUMS
}

build password "$ROOT/cert.pfx" "$PASSWORD"
check "the build failed (rc=$RC)" test "$RC" -eq 0
((RC == 0)) || show_output
wrappers_ran
no_marker
password_file
signed_exe

build wrong-password "$ROOT/cert.pfx" "-$MARKER wrong \$x \\ %d \"'"
check "the build succeeded with a wrong password" test "$RC" -ne 0
check "osslsigncode did not report a wrong password" grep -aqF 'Wrong password?' "$RUN.out"
wrappers_ran
no_marker
password_file

build empty-password "$ROOT/nopass.pfx"
check "the build failed (rc=$RC)" test "$RC" -eq 0
((RC == 0)) || show_output
wrappers_ran
check "osslsigncode did not get -pass" has_arg -pass
check "-readpass was used without a password" not has_arg -readpass
signed_exe

if ((fails)); then
  echo "test-sign-build: $fails of $total checks FAILED"
  exit 1
fi
echo "test-sign-build: all $total checks passed"
