#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
#
# Behavioural tests for the release scripts in tools/ci (release_meta.py, publish-image.sh, github-release.sh,
# check-public-image.sh, install-mcp-publisher.sh): builds a throwaway repository under $TMPDIR, copies the scripts
# in, puts stub docker, gh, curl and tar first on PATH and asserts exit status, output and the calls made. No network.
# Usage: tools/ci/test-release.sh
# The single-quoted conditions are evaluated later by ok().
# shellcheck disable=SC2016,SC2034
set -uo pipefail

SRC=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
ROOT=$(mktemp -d "${TMPDIR:-/tmp}/release-test.XXXXXX")
trap 'rm -rf "$ROOT"' EXIT

NAME=io.github.abt-nz/it-support
IMG=ghcr.io/abt-nz/it-support
REPO=$ROOT/repo
BIN=$ROOT/bin
export LOG=$ROOT/calls.log
export CURL_STDIN=$ROOT/curl-stdin.log
export GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1
fails=0 total=0 OUT='' RC=0

ok() { total=$((total + 1)); if ! eval "$2"; then fails=$((fails + 1)); echo "FAIL: $1"; echo "  rc=$RC out=$OUT"; fi; }
has() { [[ $OUT == *"$1"* ]]; }
called() { grep -qE -- "$1" "$LOG"; }

# ---- stubs ------------------------------------------------------------------------------------------------------
mkdir -p "$BIN"
cat > "$BIN/docker" <<'STUB'
#!/usr/bin/env bash
echo "docker $*" >> "$LOG"
case "$1 ${2:-}" in
  'image inspect' | inspect\ *) echo "$IMAGE_REV" ;;
  push\ *) [[ -z ${PUSH_FAIL:-} ]] || { echo 'push refused' >&2; exit 1; } ;;
esac
exit 0
STUB
cat > "$BIN/gh" <<'STUB'
#!/usr/bin/env bash
echo "gh $*" >> "$LOG"
if [[ "$1 $2" == 'release view' ]]; then exit "$VIEW_RC"; fi
if [[ "$1 $2" == 'release create' ]]; then
  prev=''
  for a in "$@"; do
    [[ $prev == --notes-file ]] && cp "$a" "$NOTES_COPY"
    prev=$a
  done
  exit "$CREATE_RC"
fi
exit 1
STUB
# emulates the parts of curl a script can use: -o, -w %{http_code}, -f, and the exit status
cat > "$BIN/curl" <<'STUB'
#!/usr/bin/env bash
echo "curl $*" >> "$LOG"
out='' fmt='' fail='' url=''
while (($#)); do
  case $1 in
    --output) out=$2; shift ;;
    --write-out) fmt=$2; shift ;;
    --fail | --fail-with-body) fail=1 ;;
    --config | -K)
      if [[ $2 == - ]]; then cat >> "$CURL_STDIN"; fi
      shift ;;
    --header | --request | --retry | --retry-delay | --max-time | --connect-timeout) shift ;;
    --*) ;;
    -*)
      [[ $1 == *f* ]] && fail=1
      case $1 in
        *o) out=$2; shift ;;
        *w) fmt=$2; shift ;;
        *H | *X | *m) shift ;;
      esac ;;
    http*://*) url=$1 ;;
  esac
  shift
done
if [[ -n ${DOWNLOAD:-} ]]; then
  code=200 body=$DOWNLOAD
  [[ -z ${DOWNLOAD_FAIL:-} ]] || code=404
else
  body=$(mktemp "${TMPDIR:-/tmp}/curl-body.XXXXXX")
  case $url in
    */token*) code=$TOKEN_CODE; printf '%s' "$TOKEN_BODY" > "$body" ;;
    */manifests/*) code=$MANIFEST_CODE; echo "${MANIFEST_BODY:-none}" > "$body" ;;
    *) code=599; echo "unexpected url $url" >&2 ;;
  esac
fi
rc=0
if [[ $code == 000 ]]; then rc=6
elif [[ -n $fail ]] && ((code >= 400)); then rc=22
fi
if ((rc == 0)); then
  if [[ -n $out ]]; then cp "$body" "$out" 2>/dev/null || cat "$body" > "$out"; else cat "$body"; fi
fi
if [[ -n $fmt ]]; then
  fmt=${fmt//'%{http_code}'/$code}
  fmt=${fmt//'%{response_code}'/$code}
  printf '%b' "$fmt"
fi
exit "$rc"
STUB
REAL_TAR=$(command -v tar)
export REAL_TAR
cat > "$BIN/tar" <<'STUB'
#!/usr/bin/env bash
echo "tar $*" >> "$LOG"
exec "$REAL_TAR" "$@"
STUB
chmod +x "$BIN"/*

# ---- fixture repository -----------------------------------------------------------------------------------------
git init -q --bare "$ROOT/origin.git"
git init -q "$REPO"
git -C "$REPO" config user.email t@t
git -C "$REPO" config user.name t
git -C "$REPO" remote add origin "$ROOT/origin.git"
mkdir -p "$REPO/tools/ci" "$REPO/server/src/it_support"
for s in release_meta.py publish-image.sh github-release.sh check-public-image.sh install-mcp-publisher.sh; do
  cp "$SRC/$s" "$REPO/tools/ci/$s"
done
cat > "$REPO/tools/ci/image-smoke.sh" <<'STUB'
#!/usr/bin/env bash
echo "smoke $*" >> "$LOG"
exit "${SMOKE_RC:-0}"
STUB
chmod +x "$REPO"/tools/ci/*

reset_meta() { # a consistent set of release metadata, version 0.1.0
  cat > "$REPO/server.json" <<JSON
{
  "name": "$NAME",
  "description": "A test server.",
  "version": "0.1.0",
  "packages": [
    {
      "registryType": "oci",
      "identifier": "$IMG:0.1.0",
      "transport": {"type": "streamable-http", "url": "http://127.0.0.1:8130/mcp"}
    }
  ]
}
JSON
  printf '[project]\nname = "it-support"\nversion = "0.1.0"\n' > "$REPO/server/pyproject.toml"
  printf 'FROM scratch\nLABEL io.modelcontextprotocol.server.name="%s"\n' "$NAME" > "$REPO/server/Dockerfile"
  cat > "$REPO/server/src/it_support/app.py" <<'PY'
from __future__ import annotations

APP_NAME = "support-mcp"
APP_VERSION = "0.1.0"
INSTRUCTIONS = "A test relay."
PY
  cat > "$REPO/CHANGELOG.md" <<'MD'
# Changelog

## [0.1.0]

First release marker.

- A bullet.

## [0.0.9]

Older marker.
MD
}
edit() { sed -i "$2" "$REPO/$1"; } # file sed-expression
reset_meta
git -C "$REPO" add -A
git -C "$REPO" commit -qm base
git -C "$REPO" branch -M main

meta() { OUT=$(cd "$REPO" && python3 tools/ci/release_meta.py "$@" 2>&1); RC=$?; }
reject() { # name message [check args...]
  local name=$1 msg=$2; shift 2
  meta check "$@"
  ok "$name: exit 1" '((RC == 1))'
  ok "$name: message" 'has "$msg"'
  ok "$name: no version line" '! grep -q "^version=" <<<"$OUT"'
  reset_meta
}

# ---- release_meta.py check: agreement ---------------------------------------------------------------------------
meta check; ok "agreement: exit 0" '((RC == 0))'; ok "agreement: version" '[[ $OUT == version=0.1.0 ]]'
meta check --tag v0.1.0; ok "agreement with tag" '((RC == 0)) && [[ $OUT == version=0.1.0 ]]'
meta check --tag v0.1.0 --main-ref main; ok "tagged commit on main" '((RC == 0)) && [[ $OUT == version=0.1.0 ]]'
OUT=$(cd "$ROOT" && python3 "$REPO/tools/ci/release_meta.py" --root "$REPO" check 2>&1); RC=$?
ok "--root from another directory" '((RC == 0)) && [[ $OUT == version=0.1.0 ]]'
meta; ok "no subcommand: usage error" '((RC == 2))'
meta frobnicate; ok "unknown subcommand: usage error" '((RC == 2))'

# ---- release_meta.py check: version mismatches ------------------------------------------------------------------
edit server.json 's/"version": "0.1.0"/"version": "0.2.0"/'
reject "server.json version" "server.json version is '0.2.0', server/pyproject.toml has '0.1.0'"
edit server/pyproject.toml 's/0\.1\.0/0.2.0/'
reject "pyproject version" "server.json version is '0.1.0', server/pyproject.toml has '0.2.0'"
edit server.json "s#$IMG:0.1.0#$IMG:0.2.0#"
reject "image tag" "server.json package identifier is '$IMG:0.2.0', expected '$IMG:0.1.0'"
edit server.json "s#$IMG:0.1.0#$IMG:latest#"
reject "image tag latest" "server.json package identifier is '$IMG:latest'"
edit server.json "s#$IMG:0.1.0#ghcr.io/other/it-support:0.1.0#"
reject "other image repository" "server.json package identifier is 'ghcr.io/other/it-support:0.1.0'"
edit server.json 's/"version": "0.1.0"/"version": "0.2.0"/'
edit server.json "s#$IMG:0.1.0#$IMG:0.3.0#"
meta check
ok "disagreements are reported together" \
  '((RC == 1)) && has "server.json version is" && has "server.json package identifier is"'
reset_meta
reject "tag newer than the files" "tag 'v0.2.0' disagrees with the version '0.1.0' of server/pyproject.toml" \
  --tag v0.2.0

# ---- release_meta.py check: tags --------------------------------------------------------------------------------
for t in v0.1.0-rc1 v0.1.0-alpha.1 v0.1.0+build v0.1 v0.1.0.1 0.1.0 V0.1.0 vx.y.z release-0.1.0 refs/tags/v0.1.0; do
  reject "tag $t" "tag '$t' is not a final version tag vX.Y.Z" --tag "$t"
done

git -C "$REPO" checkout -q -b side
git -C "$REPO" commit -q --allow-empty -m side
reject "tagged commit off main" "the tagged commit is not on main" --tag v0.1.0 --main-ref main
git -C "$REPO" checkout -q main
reject "unknown main ref" "git cannot compare HEAD with no-such-ref" --tag v0.1.0 --main-ref no-such-ref

# ---- release_meta.py check: server.json shape -------------------------------------------------------------------
edit server.json 's/A test server\./'"$(printf 'x%.0s' {1..101})"'/'
reject "description too long" "description must be 1 to 100 characters"
edit server.json 's/A test server\.//'
reject "description empty" "description must be 1 to 100 characters"
edit server.json 's/A test server\./'"$(printf 'x%.0s' {1..100})"'/'
meta check; ok "description of 100 characters accepted" '((RC == 0))'; reset_meta
python3 - "$REPO/server.json" <<'PY'
import json, sys
p = sys.argv[1]
d = json.load(open(p))
d["packages"] *= 2
json.dump(d, open(p, "w"))
PY
reject "two packages" "server.json must list exactly one package"
printf '{"name": "%s", "description": "d", "version": "0.1.0", "packages": []}\n' "$NAME" > "$REPO/server.json"
reject "no package" "server.json must list exactly one package"
edit server.json 's/"oci"/"pypi"/'
reject "registry type" "server.json package registryType is 'pypi', expected 'oci'"
edit server.json 's/"streamable-http"/"stdio"/'
reject "transport type" "server.json package transport type must be 'streamable-http'"
for field in version registryBaseUrl fileSha256; do
  edit server.json "s#\"registryType\": \"oci\",#&\"$field\": \"x\",#"
  reject "package field $field" "server.json package must not have '$field'"
done
echo '{' > "$REPO/server.json"; reject "invalid JSON" "server.json is not valid JSON"
echo '[]' > "$REPO/server.json"; reject "JSON array" "server.json is not a JSON object"
rm "$REPO/server.json"; reject "missing server.json" "cannot read"
printf '[project]\nname = "it-support"\n' > "$REPO/server/pyproject.toml"
reject "pyproject without version" "server/pyproject.toml has no [project] version"

# ---- release_meta.py check: APP_VERSION of the relay ------------------------------------------------------------
APP=server/src/it_support/app.py
BADAPP="$APP must have exactly one line APP_VERSION = \"X.Y.Z\""
edit "$APP" 's/^APP_VERSION = .*/APP_VERSION = "0.2.0"/'
reject "app.py version" "$APP APP_VERSION is '0.2.0', server/pyproject.toml has '0.1.0'"
edit "$APP" '/^APP_VERSION = /d'; reject "APP_VERSION missing" "$BADAPP"
edit "$APP" '/^APP_VERSION = /p'; reject "APP_VERSION twice" "$BADAPP"
edit "$APP" "s/^APP_VERSION = .*/APP_VERSION = '0.1.0'/"; reject "APP_VERSION in single quotes" "$BADAPP"
edit "$APP" 's/^APP_VERSION = .*/& # note/'; reject "APP_VERSION with a trailing comment" "$BADAPP"
rm "$REPO/$APP"; reject "missing app.py" "cannot read $APP"
edit server.json 's/"version": "0.1.0"/"version": "0.2.0"/'
edit "$APP" 's/^APP_VERSION = .*/APP_VERSION = "0.3.0"/'
meta check
ok "app.py and server.json disagreements are reported together" \
  '((RC == 1)) && has "server.json version is" && has "$APP APP_VERSION is"'
reset_meta
edit "$APP" 's/^APP_VERSION = .*/&   /'
meta check; ok "blanks after APP_VERSION accepted" '((RC == 0)) && [[ $OUT == version=0.1.0 ]]'; reset_meta
printf 'APP_VERSION_NOTE = "x"\n' >> "$REPO/$APP"
meta check; ok "APP_VERSION_NOTE is another name" '((RC == 0)) && [[ $OUT == version=0.1.0 ]]'; reset_meta
printf 'if True:\n    APP_VERSION = "9.9.9"\n' >> "$REPO/$APP"
meta check; ok "an indented APP_VERSION is not counted" '((RC == 0)) && [[ $OUT == version=0.1.0 ]]'; reset_meta

# ---- release_meta.py check: image label -------------------------------------------------------------------------
NOLABEL='server/Dockerfile has no line LABEL io.modelcontextprotocol.server.name='
edit server/Dockerfile '/^LABEL/d'; reject "label missing" "$NOLABEL"
edit server/Dockerfile 's/^LABEL/# LABEL/'; reject "label commented out" "$NOLABEL"
edit server/Dockerfile 's#it-support"$#other"#'
reject "label wrong" "is 'io.github.abt-nz/other', server.json name is '$NAME'"
printf 'LABEL io.modelcontextprotocol.server.name="io.github.abt-nz/other"\n' >> "$REPO/server/Dockerfile"
reject "the last label wins" "is 'io.github.abt-nz/other'"

# ---- release_meta.py: CHANGELOG section and notes ---------------------------------------------------------------
NOSECTION="CHANGELOG.md has no non-empty '## [0.1.0]' section"
edit CHANGELOG.md 's/\[0\.1\.0\]/[0.2.0]/'; reject "section missing" "$NOSECTION"
printf '# Changelog\n\n## [0.1.0]\n\n## [0.0.9]\n\nOlder.\n' > "$REPO/CHANGELOG.md"; reject "section empty" "$NOSECTION"
rm "$REPO/CHANGELOG.md"; reject "CHANGELOG.md missing" "cannot read"

meta notes 0.1.0
ok "notes: exit 0" '((RC == 0))'
ok "notes: body" 'has "First release marker." && has "- A bullet."'
ok "notes: only this section" '! has "Older marker" && ! has "## ["'
meta notes 0.0.9; ok "notes: last section" '((RC == 0)) && has "Older marker." && ! has "First release marker"'
meta notes 9.9.9; ok "notes: missing section" '((RC == 1))'
printf '## [0.1.0]\n\n## [0.0.9]\n\nOlder.\n' > "$REPO/CHANGELOG.md"
meta notes 0.1.0; ok "notes: empty section" '((RC == 1))'
reset_meta

# ---- release_meta.py is-latest ----------------------------------------------------------------------------------
latest() { # version tag...
  local v=$1; shift
  OUT=$(for t in "$@"; do printf '%040d\trefs/tags/%s\n' 0 "$t"; done |
    python3 "$REPO/tools/ci/release_meta.py" is-latest "$v" 2>&1); RC=$?
}
is() { ok "$1" '((RC == 0)) && [[ $OUT == '"$2"' ]]'; }
latest 0.1.0 v0.1.0; is "only tag" true
latest 0.1.0; is "no tags" true
latest 0.2.0 v0.1.0 v0.2.0; is "highest" true
latest 0.1.0 v0.1.0 v0.2.0; is "older release re-run" false
latest 0.9.0 v0.9.0 v0.10.0; is "numeric, not lexical, order" false
latest 0.1.0 v0.1.0 v0.2.0-rc1; is "pre-release ignored" true
latest 0.1.0 'v0.1.0' 'v0.1.0^{}'; is "peeled ref of the same tag" true
latest 0.1.0 v0.1.0 nightly; is "other tags ignored" true
for v in v0.1.0 0.1 0.1.0-rc1; do latest "$v" v0.1.0; ok "is-latest rejects $v" '((RC == 1))'; done

# ---- publish-image.sh: first run and re-runs --------------------------------------------------------------------
REV=1111111111111111111111111111111111111111
publish() { # manifest-status [image-revision] [token-status] [token-body]; remote tags are whatever the origin holds
  : > "$LOG"; : > "$CURL_STDIN"
  local body=${4-'{"token":"reg-token"}'}
  OUT=$(cd "$REPO" && PATH=$BIN:$PATH MANIFEST_CODE=$1 IMAGE_REV=${2:-$REV} TOKEN_CODE=${3:-200} TOKEN_BODY=$body \
    MANIFEST_BODY='{"errors":[{"code":"REGISTRY-SAYS"}]}' GITHUB_ACTOR=actor GITHUB_TOKEN=job-secret \
    bash tools/ci/publish-image.sh "$IMG" 0.1.0 "$REV" smoke-ctr 2>&1); RC=$?
}
pushed_version() { called "^docker (image )?push .*$IMG:0\.1\.0"; }
pushed_latest() { called "^docker (image )?push .*$IMG:latest"; }
untouched() { ! called "^docker ((image|buildx) )?(build|push) "; }
git -C "$REPO" tag v0.1.0
git -C "$REPO" push -q origin main v0.1.0

publish 404
ok "absent: exit 0" '((RC == 0))'
ok "absent: built with the revision" 'called "^docker .*build .*GIT_SHA=$REV"'
ok "absent: smoked" 'called "^smoke .*smoke-ctr"'
ok "absent: version and latest pushed" 'pushed_version && pushed_latest'
ok "absent: the manifest of the tag is requested" 'called "^curl .*/v2/abt-nz/it-support/manifests/0\.1\.0"'
ok "absent: the token has the scope of a push" 'called "^curl .*scope=repository:abt-nz/it-support:pull,push"'
ok "absent: credentials and token go on stdin" \
  'grep -qF "actor:job-secret" "$CURL_STDIN" && grep -qF "Bearer reg-token" "$CURL_STDIN"'
ok "absent: no secret on a command line or in the output" \
  '! called "job-secret|reg-token" && ! has "job-secret" && ! has "reg-token"'

publish 200
ok "present: exit 0" '((RC == 0))'
ok "present: says so" 'has "already exists"'
ok "present: pulled and smoked" 'called "^docker (image )?pull .*$IMG:0\.1\.0" && called "^smoke .*smoke-ctr"'
ok "present: not rebuilt" '! called "^docker (buildx )?build "'
ok "present: version not pushed again" '! pushed_version'
ok "present: latest pushed" 'pushed_latest'

publish 200 2222222222222222222222222222222222222222
ok "other revision: exit 1" '((RC == 1))'
ok "other revision: message" 'has "A released version is never overwritten."'
ok "other revision: nothing built or pushed" 'untouched'

refused() { # name status request
  ok "$1: exit 1" '((RC == 1))'
  ok "$1: status and request" "has 'cannot tell whether $IMG:0.1.0 exists: HTTP $2 from the ghcr.io $3 request'"
  ok "$1: nothing built or pushed" 'untouched'
}
for code in 301 400 401 403 429 500 502 503; do
  publish "$code"
  refused "manifest $code" "$code" manifest
  ok "manifest $code: body printed" 'has "REGISTRY-SAYS"'
done
for code in 401 403 404 429 500 503; do
  publish 404 "$REV" "$code" '{"errors":[{"code":"TOKEN-SAYS"}]}'
  refused "token $code" "$code" token
  ok "token $code: body printed" 'has "TOKEN-SAYS"'
  ok "token $code: the manifest is not requested" '! called "/manifests/"'
done
for code in 401 403; do
  publish 404 "$REV" "$code"
  ok "token $code: tells the owner what to do" 'has "Manage Actions" && has "never pushed" && has "re-run"'
done
publish 000
refused "manifest network failure" 000 manifest
publish 404 "$REV" 000
refused "token network failure" 000 token
publish 404 "$REV" 200 '{"access_token":"reg-token"}'
refused "no token in the answer" 200 token
ok "no token in the answer: body not printed" '! has "reg-token"'

SMOKE_RC=1; export SMOKE_RC
publish 404
ok "smoke failure: exit 1" '((RC == 1))'
ok "smoke failure: nothing pushed" '! called "^docker (image )?push "'
unset SMOKE_RC

PUSH_FAIL=1; export PUSH_FAIL
publish 404
ok "push failure: exit 1" '((RC == 1))'
unset PUSH_FAIL

git -C "$REPO" tag v0.2.0-rc1
git -C "$REPO" push -q origin v0.2.0-rc1
publish 200
ok "higher pre-release: latest still pushed" '((RC == 0)) && pushed_latest'
git -C "$REPO" tag v0.2.0
git -C "$REPO" push -q origin v0.2.0
publish 200
ok "higher version tagged: exit 0" '((RC == 0))'
ok "higher version tagged: message" 'has "a higher version is tagged"'
ok "higher version tagged: latest not moved" '! pushed_latest'
publish 404
ok "higher version, first push of an old one" '((RC == 0)) && pushed_version && ! pushed_latest'

: > "$LOG"
OUT=$(cd "$REPO" && PATH=$BIN:$PATH bash tools/ci/publish-image.sh "$IMG" 0.1.0 2>&1); RC=$?
ok "publish usage: exit 1" '((RC == 1))'
ok "publish usage: docker not called" '! called "^docker"'

# ---- github-release.sh ------------------------------------------------------------------------------------------
export NOTES_COPY=$ROOT/notes
release() { # view-rc create-rc
  : > "$LOG"; rm -f "$NOTES_COPY"
  OUT=$(cd "$REPO" && PATH=$BIN:$PATH GH_TOKEN=dummy VIEW_RC=$1 CREATE_RC=$2 \
    bash tools/ci/github-release.sh v0.1.0 2>&1); RC=$?
}
release 0 1
ok "existing release: exit 0" '((RC == 0))'
ok "existing release: message" 'has "the release v0.1.0 already exists"'
ok "existing release: left alone" '! called "^gh release (create|edit|upload|delete)"'
release 1 0
ok "new release: exit 0" '((RC == 0))'
ok "new release: tag verified" 'called "^gh release create v0\.1\.0 .*--verify-tag"'
ok "new release: title" 'called "^gh release create .*--title it-support 0\.1\.0"'
ok "new release: notes are the section" \
  'grep -q "First release marker" "$NOTES_COPY" && ! grep -q "Older marker" "$NOTES_COPY"'
release 1 1
ok "create failure: non-zero" '((RC != 0))'
edit CHANGELOG.md 's/\[0\.1\.0\]/[0.2.0]/'
release 1 0
ok "release without a section: non-zero" '((RC != 0))'
ok "release without a section: nothing created" '! called "^gh release create"'
reset_meta

# ---- check-public-image.sh --------------------------------------------------------------------------------------
public() { # token-status manifest-status [token-body]
  : > "$LOG"
  local body=${3-'{"token":"anon"}'}
  OUT=$(cd "$REPO" && PATH=$BIN:$PATH TOKEN_CODE=$1 MANIFEST_CODE=$2 TOKEN_BODY=$body \
    bash tools/ci/check-public-image.sh "$IMG:0.1.0" 2>&1); RC=$?
}
public 200 200
ok "public: exit 0" '((RC == 0))'
ok "public: message" 'has "can be pulled anonymously"'
ok "public: the manifest of the tag is requested" 'called "^curl .*/abt-nz/it-support/manifests/0\.1\.0"'
ok "public: no credentials sent" '! called "^curl (.* )?(-u|--user|--netrc)( |$)"'
for spec in "401 200" "403 200" "404 200" "200 401" "200 403" "200 404"; do
  public "${spec% *}" "${spec#* }"
  ok "private ($spec): exit 1" '((RC == 1))'
  ok "private ($spec): error" 'has "::error::" && has "cannot be pulled anonymously (HTTP "'
  ok "private ($spec): tells the owner" 'has "make the package public" && has "re-run"'
done
for spec in "500 200" "200 500" "200 429" "000 200"; do
  public "${spec% *}" "${spec#* }"
  ok "unknown ($spec): exit 3" '((RC == 3))'
  ok "unknown ($spec): error" 'has "::error::could not check that" && ! has "make the package public"'
done
public 200 200 '{}'
ok "empty token: exit 3" '((RC == 3)) && has "::error::could not check that"'
OUT=$(cd "$REPO" && PATH=$BIN:$PATH bash tools/ci/check-public-image.sh 2>&1); RC=$?
ok "check-public usage: exit 2" '((RC == 2))'

# ---- install-mcp-publisher.sh -----------------------------------------------------------------------------------
mkdir -p "$ROOT/pkg"
printf '#!/bin/sh\necho stub\n' > "$ROOT/pkg/mcp-publisher"
chmod +x "$ROOT/pkg/mcp-publisher"
"$REAL_TAR" -C "$ROOT/pkg" -czf "$ROOT/publisher.tar.gz" mcp-publisher
SUM=$(sha256sum "$ROOT/publisher.tar.gz" | cut -d' ' -f1)
install_pub() { # version sha256 [download-fail]
  : > "$LOG"; rm -rf "$ROOT/inst"; mkdir -p "$ROOT/inst"
  OUT=$(cd "$REPO" && PATH=$BIN:$PATH DOWNLOAD=$ROOT/publisher.tar.gz DOWNLOAD_FAIL=${3:-} \
    MCP_PUBLISHER_VERSION=$1 MCP_PUBLISHER_SHA256=$2 bash tools/ci/install-mcp-publisher.sh "$ROOT/inst" 2>&1); RC=$?
}
not_installed() { # name
  ok "$1: non-zero" '((RC != 0))'
  ok "$1: nothing installed" '[[ ! -e $ROOT/inst/mcp-publisher ]]'
}
install_pub 1.2.3 "$SUM"
ok "install: exit 0" '((RC == 0))'
ok "install: executable in the directory" '[[ -x $ROOT/inst/mcp-publisher ]]'
ok "install: the pinned version is downloaded" 'called "^curl .*1\.2\.3"'
install_pub 1.2.3 "$(printf '0%.0s' {1..64})"
not_installed "checksum mismatch"
ok "checksum mismatch: not unpacked" '! called "^tar "'
install_pub 1.2.3 "$SUM" 1; not_installed "download failure"
install_pub '' "$SUM"; not_installed "no version"
install_pub 1.2.3 ''; not_installed "no sha256"
OUT=$(cd "$REPO" && PATH=$BIN:$PATH DOWNLOAD=$ROOT/publisher.tar.gz MCP_PUBLISHER_VERSION=1.2.3 \
  MCP_PUBLISHER_SHA256=$SUM bash tools/ci/install-mcp-publisher.sh 2>&1); RC=$?
ok "no directory argument: non-zero" '((RC != 0))'

echo "release script tests: $((total - fails))/$total passed"
((fails == 0))
