#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
#
# Behavioural test for tools/ci/check-spdx.sh: builds throwaway git repos under $TMPDIR, copies the script in
# and asserts exit status and output. Usage: tools/ci/test-check-spdx.sh
set -uo pipefail

SRC=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/check-spdx.sh
ROOT=$(mktemp -d "${TMPDIR:-/tmp}/spdx-test.XXXXXX")
trap 'rm -rf "$ROOT"' EXIT

L1='SPDX-License-Identifier: AGPL-3.0-only'
L2='Copyright (c) 2026 Andrei Shvechkov'
fails=0 total=0

newrepo() { # name
  REPO=$ROOT/$1; mkdir -p "$REPO/tools/ci"; cp "$SRC" "$REPO/tools/ci/check-spdx.sh"
  git -C "$REPO" init -q; git -C "$REPO" config user.email t@t; git -C "$REPO" config user.name t
}
put() { mkdir -p "$(dirname "$REPO/$1")"; printf '%b' "$2" > "$REPO/$1"; }
hdr() { printf '%s %s\\n%s %s\\n' "$1" "$L1" "$1" "$L2"; }  # comment-prefix -> header lines
run() { # sets RC, OUT
  git -C "$REPO" add -A; git -C "$REPO" commit -qm t --allow-empty
  OUT=$(cd "$REPO" && bash tools/ci/check-spdx.sh 2>&1); RC=$?
}
ok() { total=$((total + 1)); if ! eval "$2"; then fails=$((fails + 1)); echo "FAIL: $1"; echo "  rc=$RC out=$OUT"; fi; }
pass_case() { # name; files already put
  run; ok "$1: exit 0" '((RC == 0))'
}
fail_case() { # name path
  WANT=$2
  run; ok "$1: non-zero" '((RC != 0))'; ok "$1: path printed" '[[ $OUT == *"$WANT"* ]]'
}

# the script itself must carry the header, so the base repo is always valid
newrepo valid
put a.go "$(hdr //)\npackage a\n"; put b.py "$(hdr '#')\n"; put c.sh "#!/bin/sh\n$(hdr '#')"
put d.js "$(hdr //)"; put e.html "<!-- $L1 -->\n<!-- $L2 -->\n"; put f.css "/* $L1 */\n/* $L2 */\n"
put g.wxs "<!-- $L1 -->\n<!-- $L2 -->\n"; put Dockerfile "# syntax=docker/dockerfile:1\n$(hdr '#')FROM x\n"
put .github/workflows/w.yml "$(hdr '#')on: push\n"
pass_case "all valid sources"

for spec in "x.go://" "x.py:#" "x.sh:#" "x.js://" "x.yml:#" "Dockerfile:#" ".github/workflows/x.yml:#"; do
  f=${spec%%:*}; c=${spec#*:}; n="missing-$(echo "$f" | tr '/.' '__')"
  newrepo "$n"; put "$f" "no header here\n"; fail_case "no header in $f" "$f"
done
for spec in "x.html:<!-- no -->" "x.css:/* no */" "x.wxs:<!-- no -->"; do
  f=${spec%%:*}; newrepo "m-$f"; put "$f" "${spec#*:}\n"; fail_case "no header in $f" "$f"
done

newrepo only-one-line; put a.go "// $L1\npackage a\n"; fail_case "SPDX line only" a.go
newrepo only-copyright; put a.go "// $L2\npackage a\n"; fail_case "Copyright line only" a.go
newrepo wrong-license; put a.go "// SPDX-License-Identifier: MIT\n// $L2\n"; fail_case "wrong licence id" a.go
newrepo wrong-year; put a.go "// $L1\n// Copyright (c) 2025 Andrei Shvechkov\n"; fail_case "wrong copyright" a.go
newrepo line5; put a.go "// 1\n// 2\n// 3\n// $L1\n// $L2\n"; pass_case "header ending on line 5"
newrepo line6; put a.go "// 1\n// 2\n// 3\n// 4\n// $L1\n// $L2\n"; fail_case "header on line 6 too late" a.go
newrepo shebang; put a.sh "#!/usr/bin/env bash\n$(hdr '#')"; put b.py "#!/usr/bin/python3\n$(hdr '#')"
pass_case "shebang then header"
newrepo syntax; put Dockerfile "# syntax=docker/dockerfile:1.7\n$(hdr '#')FROM scratch\n"; pass_case "Dockerfile syntax then header"
newrepo shebang-bad; put a.sh "#!/bin/sh\necho hi\n"; fail_case "shebang without header" a.sh

newrepo nonsource
put README.md "# hi\n"; put x.json '{}\n'; put go.sum "a b c\n"; put LICENSE "text\n"; put docs/n.md "x\n"
put a.go "$(hdr //)"
pass_case "non-source files exempt"

newrepo mixed; put good.go "$(hdr //)"; put bad/one.py "print(1)\n"; put bad2.js "x\n"; put README.md "x\n"
run; ok "mixed: non-zero" '((RC != 0))'
ok "mixed: offenders listed" '[[ $OUT == *bad/one.py* && $OUT == *bad2.js* ]]'
ok "mixed: good and exempt not listed" '[[ $OUT != *good.go* && $OUT != *README.md* ]]'

newrepo untracked; put a.go "$(hdr //)"; git -C "$REPO" add -A; git -C "$REPO" commit -qm t
put stray.go "nothing\n"; OUT=$(cd "$REPO" && bash tools/ci/check-spdx.sh 2>&1); RC=$?
ok "untracked file ignored" '((RC == 0))'

newrepo empty; put README.md "x\n"; pass_case "no source files"

# ---- named files, non-ASCII names, shebang scripts, Dockerfiles, years -------------------------------------------
runin() { # dir args... : run the checker from REPO/dir with explicit file arguments
  local d=$1; shift
  OUT=$(cd "$REPO/$d" && bash "$REPO/tools/ci/check-spdx.sh" "$@" 2>&1); RC=$?
}
newrepo named; put a.go "$(hdr //)"; put sub/b.py "$(hdr '#')"; git -C "$REPO" add -A; git -C "$REPO" commit -qm t
runin . nope.go; ok "missing named file fails" '((RC != 0)) && [[ $OUT == *nope.go* ]]'
runin sub b.py; ok "subdir-relative path works" '((RC == 0))'
runin sub ../a.go; ok "parent-relative path works" '((RC == 0))'
runin sub a.go; ok "repo-relative path from a subdir is missing there" '((RC != 0))'
runin . "$REPO/a.go"; ok "absolute path works" '((RC == 0))'
put sub/bad.py "print(1)\n"; runin sub bad.py; ok "named file without header fails" '((RC != 0)) && [[ $OUT == *sub/bad.py* ]]'

newrepo nonascii; put "ünï/файл.go" "package a\n"; fail_case "non-ASCII filename checked" "файл.go"
newrepo nonascii-ok; put "ünï/файл.go" "$(hdr //)"; pass_case "non-ASCII filename with header"

newrepo shebang-ext; put tool "#!/usr/bin/env bash\necho hi\n"; fail_case "extensionless shebang script checked" tool
newrepo shebang-ext-ok; put bin/tool "#!/usr/bin/env bash\n$(hdr '#')"; pass_case "extensionless shebang script with header"
newrepo noshebang; put NOTES "plain text\n"; pass_case "extensionless non-script ignored"

newrepo df1; put x.Dockerfile "FROM scratch\n"; fail_case "*.Dockerfile checked" x.Dockerfile
newrepo df2; put sub/Dockerfile "FROM scratch\n"; fail_case "Dockerfile checked" sub/Dockerfile
newrepo df3; put Dockerfile.dev "FROM scratch\n"; fail_case "Dockerfile.dev checked" Dockerfile.dev

yr() { printf '// %s\n// Copyright (c) %s Andrei Shvechkov\n' "$L1" "$1"; }
newrepo y2027; put a.go "$(yr 2027)"; pass_case "year 2027 accepted"
newrepo y2026; put a.go "$(yr 2026)"; pass_case "year 2026 accepted"
newrepo yr2628; put a.go "$(yr 2026-2028)"; pass_case "range 2026-2028 accepted"
newrepo yr2626; put a.go "$(yr 2026-2026)"; pass_case "range 2026-2026 accepted"
newrepo y2025; put a.go "$(yr 2025)"; fail_case "year 2025 rejected" a.go
newrepo yr2527; put a.go "$(yr 2025-2027)"; fail_case "range starting 2025 rejected" a.go
newrepo yr2726; put a.go "$(yr 2027-2026)"; fail_case "range with end before start rejected" a.go
newrepo ybad; put a.go "$(yr 26)"; fail_case "two-digit year rejected" a.go

echo "check-spdx tests: $((total - fails))/$total passed"
((fails == 0))
