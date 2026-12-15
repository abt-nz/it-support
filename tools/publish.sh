#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
# Sign a built support daemon release and publish it into the relay's dist directory, for silent self-update
# and per-server MSI assembly.
#
#   tools/publish.sh --key PRIVATE_KEY --dist-dir DIR [--daemon-dir DIR]
#
#   --key PATH       the release PRIVATE key (made by `it-support keys init`; a regular file, mode 0600). `-` reads it
#                    from stdin, so a secret store can pipe it in. Never an argument that holds the key itself.
#   --dist-dir DIR   the relay's dist directory (what IT_SUPPORT_DIST_DIR / `dist_dir` points at). Default: the
#                    IT_SUPPORT_DIST_DIR environment variable. There is no other default: a release goes where you say.
#   --daemon-dir DIR the daemon checkout whose dist/ build.sh filled (default: daemon/ next to tools/)
#
# Reads  <daemon-dir>/dist/ from daemon/build.sh: the Windows exe + the VERSION sidecar.
# Writes into the dist directory (the relay serves it verbatim on /dist/* and computes nothing): the exe under a
# content-addressed name, then manifest.json, then manifest.sig (ed25519, MANDATORY on the client).
#
# Run it where the private key lives (offline machine or the deploy runner), never in CI that runs PR code: whoever
# holds the key can make every PC that trusts it run code as SYSTEM. https://abt.nz/it-support/en/docs/releases/ has the whole flow.
#
# Env:
#   IT_SUPPORT_DIST_DIR              the destination when --dist-dir is not given
#   SUPPORT_EXE_STEM                 exe name without ".exe" (default it-support; a rebranded build passes its
#                                    ExeName stem, see https://abt.nz/it-support/en/docs/branding/)
#   SUPPORT_DIST_EXE                 source exe name in dist/ (default: first found of
#                                    <stem>-windows-amd64.exe, <stem>.exe)
#   SUPPORT_SIGN_PYTHON              interpreter with `cryptography` (default python3)
#
# The exe MUST contain the public half of the signing key (compiled in by build.sh from RELEASE_PUBKEY /
# RELEASE_PUBKEY_NEXT); otherwise publish refuses: such a release could never self-update, or would be signed with
# a key the fleet does not trust.
#
# Atomicity: the exe is moved into place first (content-addressed name, never overwrites a file a
# client may be reading); manifest.json then manifest.sig are written LAST, each tmp+rename, and the
# signature is verified against the tmp manifest BEFORE either is moved. The microsecond gap between
# the two renames can show a client a new manifest with the old signature: it fails verification and
# the client retries later (it never installs on a bad signature). Files no longer referenced by the
# previous or the new manifest are removed afterwards (the previous one is kept for in-flight
# downloads and a one-step rollback). Publishing an OLDER snapshot is a supported rollback.
set -euo pipefail
umask 022
die() { echo "!! $*" >&2; exit 1; }
usage() { sed -n '2,/^# Reads/p' "$0" | sed '$d' | sed 's/^# \{0,1\}//' >&2; }

KEY="" DEST="${IT_SUPPORT_DIST_DIR:-}" DAEMON_DIR=""
while [[ $# -gt 0 ]]; do
	case "$1" in
	--key) [[ $# -ge 2 ]] || die "--key needs a value"; KEY="$2"; shift 2 ;;
	--dist-dir) [[ $# -ge 2 ]] || die "--dist-dir needs a value"; DEST="$2"; shift 2 ;;
	--daemon-dir) [[ $# -ge 2 ]] || die "--daemon-dir needs a value"; DAEMON_DIR="$2"; shift 2 ;;
	-h | --help) usage; exit 0 ;;
	*) usage; die "unknown argument '$1'" ;;
	esac
done
[[ -n "$KEY" ]] || { usage; die "--key PRIVATE_KEY is required (make one with: it-support keys init --out DIR)"; }
[[ -n "$DEST" ]] || { usage; die "no destination: pass --dist-dir DIR or set IT_SUPPORT_DIST_DIR"; }
# Resolve the caller's relative paths before the cd below.
[[ "$KEY" == "-" || "$KEY" == /* ]] || KEY="$PWD/$KEY"
[[ "$DEST" == /* ]] || DEST="$PWD/$DEST"
PUB="${DEST%/}"
SNAP="$(cd "${DAEMON_DIR:-$(dirname "$0")/../daemon}" 2>/dev/null && pwd)" || die "--daemon-dir ${DAEMON_DIR} is not a directory"
cd "$(dirname "$0")"
HERE="$PWD"
SIGNER="$HERE/sign_manifest.py"

DIST="$SNAP/dist"
OS="windows" ARCH="amd64"
STEM="${SUPPORT_EXE_STEM:-it-support}"
[[ "$STEM" =~ ^[A-Za-z0-9._-]+$ ]] || { echo "!! SUPPORT_EXE_STEM '$STEM' has characters outside [A-Za-z0-9._-]" >&2; exit 1; }

# --- inputs ---------------------------------------------------------------------------------
SRC_EXE=""
if [[ -n "${SUPPORT_DIST_EXE:-}" ]]; then
	SRC_EXE="$DIST/$SUPPORT_DIST_EXE"
else
	for cand in "$STEM-windows-amd64.exe" "$STEM.exe"; do
		[[ -f "$DIST/$cand" ]] && { SRC_EXE="$DIST/$cand"; break; }
	done
fi
[[ -n "$SRC_EXE" && -f "$SRC_EXE" ]] || die "no Windows exe in $DIST — run $SNAP/build.sh first"
[[ -f "$DIST/VERSION" ]] || die "$DIST/VERSION not found — rebuild with the snapshot's build.sh"
VERSION="$(tr -d '\r\n' <"$DIST/VERSION")"
[[ "$VERSION" =~ ^[A-Za-z0-9._+-]+$ ]] || die "VERSION '$VERSION' has characters outside [A-Za-z0-9._+-]"
[[ "$(head -c2 "$SRC_EXE")" == "MZ" ]] || die "$SRC_EXE is not a PE (no MZ header)"

PY="${SUPPORT_SIGN_PYTHON:-python3}"
"$PY" -c 'import cryptography' 2>/dev/null || die "$PY lacks the 'cryptography' module (set SUPPORT_SIGN_PYTHON)"

# --- signing key (never in argv, never copied) -----------------------------------------------
# A key FILE is read by sign_manifest.py itself (it insists on mode 0600). With `--key -` the seed comes from
# stdin (a secret store can pipe it) and is held in a shell variable only, so it can be handed to the signer
# for each step.
SEED=""
if [[ "$KEY" == "-" ]]; then
	SEED="$(cat)"
	[[ -n "${SEED//[[:space:]]/}" ]] || die "no signing key on stdin"
	trap 'unset SEED' EXIT
fi
signer() { # signer <sub-command and options>: the key is appended
	if [[ "$KEY" == "-" ]]; then printf '%s' "$SEED" | "$PY" "$SIGNER" "$@" --key -; else "$PY" "$SIGNER" "$@" --key "$KEY"; fi
}
PUBKEY="$(signer pubkey)" || die "$KEY is not a usable ed25519 release private key (make one with: it-support keys init --out DIR)"

# --- the exe must trust the key it is signed with ---------------------------------------------
# build.sh compiles the release public key(s) in only from RELEASE_PUBKEY / RELEASE_PUBKEY_NEXT (-X
# core/update.ReleaseKey1/2); a build without them never self-updates, silently. Publishing such an
# exe (or one built with another key) would leave the fleet unable to take any later update, so it is
# refused here. A -X string lands verbatim in the binary: look for the signing key's public base64 in the exe
# bytes (what `strings` would show; `go version -m <exe>` lists the same value in the -ldflags line).
# No override on purpose. The check reads the exe only, so Authenticode signing afterwards is fine.
grep -aqF -e "$PUBKEY" -- "$SRC_EXE" ||
	die "$SRC_EXE has no compiled-in release key equal to the public key of the signing key $PUBKEY — rebuild with SUPPORT_RELEASE=1 RELEASE_PUBKEY=$PUBKEY — refusing to publish"

# --- stage ----------------------------------------------------------------------------------
mkdir -p "$PUB"
SHA="$(sha256sum "$SRC_EXE" | cut -d' ' -f1)"
SIZE="$(stat -c%s "$SRC_EXE")"
FILE="${STEM}-${OS}-${ARCH}-${SHA:0:12}.exe"

OLD_FILE=""
if [[ -f "$PUB/manifest.json" ]]; then
	OLD_FILE="$("$PY" -c '
import json, sys
try:
    m = json.load(open(sys.argv[1]))
    print(" ".join(a.get("file", "") for a in m.get("artifacts", [])))
except Exception:
    pass' "$PUB/manifest.json")"
fi

MAN_TMP="$PUB/.manifest.json.tmp"
SIG_TMP="$PUB/.manifest.sig.tmp"
cleanup_tmp() { rm -f "$MAN_TMP" "$SIG_TMP" "$PUB/$FILE.tmp"; }
trap 'cleanup_tmp; unset SEED' EXIT

# Stage the exe under a tmp name first (so the manifest/signature below are the NEWEST files in
# publish/); it only gets its final, content-addressed name after the signature self-check passes.
if [[ ! -f "$PUB/$FILE" ]]; then
	cp "$SRC_EXE" "$PUB/$FILE.tmp"
	chmod 644 "$PUB/$FILE.tmp"
fi

"$PY" - "$MAN_TMP" "$VERSION" "$OS" "$ARCH" "$FILE" "$SHA" "$SIZE" <<'PY'
import json, sys
out, version, os_, arch, file_, sha, size = sys.argv[1:8]
m = {"version": version,
     "artifacts": [{"os": os_, "arch": arch, "file": file_, "sha256": sha, "size": int(size)}]}
with open(out, "w", encoding="utf-8") as fh:
    json.dump(m, fh, indent=2)
    fh.write("\n")
PY
signer sign --manifest "$MAN_TMP" --out "$SIG_TMP" >/dev/null
"$PY" "$SIGNER" verify --manifest "$MAN_TMP" --sig "$SIG_TMP" --pubkey "$PUBKEY" >/dev/null ||
	die "signature self-check failed — nothing published"

# --- publish: artifact first (content-addressed), manifest then signature LAST ---------------
[[ -f "$PUB/$FILE.tmp" ]] && mv "$PUB/$FILE.tmp" "$PUB/$FILE"
[[ "$(sha256sum "$PUB/$FILE" | cut -d' ' -f1)" == "$SHA" ]] || die "$PUB/$FILE does not match the source sha256"
chmod 644 "$MAN_TMP" "$SIG_TMP"
mv "$MAN_TMP" "$PUB/manifest.json"
mv "$SIG_TMP" "$PUB/manifest.sig"

# --- drop artifacts neither the new nor the previous manifest references ----------------------
shopt -s nullglob
[[ " $OLD_FILE " == *" $FILE "* ]] && OLD_FILE="$OLD_FILE $(basename -a "$PUB"/"$STEM"-*.exe | tr "\n" " ")" # same build again: drop nothing
for f in "$PUB"/"$STEM"-*.exe; do
	b="$(basename "$f")"
	[[ "$b" == "$FILE" ]] && continue
	[[ " $OLD_FILE " == *" $b "* ]] && continue
	rm -f -- "$f"
	echo ">> removed stale $b"
done

echo ">> published $VERSION -> $PUB/ ($FILE, $SIZE bytes, sha256 $SHA)"
echo ">> signed with public key $PUBKEY (must equal a key compiled into the daemon)"
