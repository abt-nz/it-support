#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
# Build the support daemon into dist/, named from the brand (default it-support):
#
#   dist/<stem>-windows-amd64.exe   the Windows service + helper (one exe), manifest embedded
#   dist/<stem>-linux-amd64         headless build (helper stub) for the integration run
#   dist/VERSION                    the version stamp, read by ../tools/publish.sh
#   dist/SHA256SUMS
#
# <stem> is ExeName without ".exe". Brand: BRAND_FILE=<path> names a shell-sourced file of KEY=VALUE lines that
# overrides the defaults in brand/brand.go (the keys are the variable names: ProductName DisplayName ServiceName
# Manufacturer StateDirName EnvPrefix ExeName, and optionally RegistryProduct, the registry subkey below
# SOFTWARE\<Manufacturer>, default DisplayName). They become -ldflags -X flags; the Windows version resource is
# generated from them (winres/winres.json.tmpl). https://abt.nz/it-support/en/docs/branding/ has an example. No brand file = the it-support brand.
#
# Version stamp (§G): -X github.com/abt-nz/it-support/daemon/core.Version=<snap>-<YYYYMMDDHHMM UTC>-<sha>
# (override with SUPPORT_VERSION; must match [A-Za-z0-9._+-]+, publish.sh checks it). The daemon refuses
# a signed manifest whose version is LOWER than its own (anti-rollback, core/update/version.go): versions
# order by the build stamp, then the snapshot. A rollback to old code is therefore a REBUILD of it (a newer
# stamp), never a re-publish of the old artifact.
#
# Release public keys for the MANDATORY manifest signature check (core/update): pass the std-base64 raw 32-byte
# ed25519 public key as RELEASE_PUBKEY, and while rotating the next one as RELEASE_PUBKEY_NEXT (two slots; the daemon
# accepts a manifest signed by either). `it-support keys init --out DIR` makes the pair and prints the value;
# https://abt.nz/it-support/en/docs/releases/ has the flow. Without a key the binary never installs an update (fail closed).
# The repository carries NO release key: whoever holds the matching private key can run code as SYSTEM on every PC
# that trusts it, so each operator of a fleet passes its own public key explicitly. A build without one still
# builds, prints a loud warning, and never self-updates (the keyless dev build on purpose).
#
# Release build: SUPPORT_RELEASE=1 (SUPPORT_REQUIRE_RELEASE_KEY=1 is the same switch). It FAILS without
# RELEASE_PUBKEY and with a version the anti-rollback cannot order. Every build meant for ../tools/publish.sh is a
# release build (publish.sh independently refuses an exe without the signing key's public half). A dev build (no
# switch) only warns.
#
# The Windows exe needs an embedded manifest (lxn/walk requires common-controls v6; the helper is
# per-monitor-v2 DPI aware): generated from winres/winres.json.tmpl with go-winres (pinned), as the
# the usual go-winres recipe. Optional Authenticode signing: SUPPORT_SIGN_PFX
# [+ SUPPORT_SIGN_PASS] via osslsigncode (the MSI itself stays unsigned, design R6). The password is not passed to any
# program in its arguments or environment: the script takes it out of the environment at the start and gives a
# non-empty one to osslsigncode in a mode 0600 file in its private temp folder, removed when osslsigncode returns.
# osslsigncode drops trailing line ends from that file and reads at most 4095 bytes of it.
#
# Cross-compiles from Linux, CGO-free.
set -euo pipefail

# Before the first child program: the signing password stays in this shell only (unset first drops an export).
unset SIGN_PASS
SIGN_PASS="${SUPPORT_SIGN_PASS:-}"
export -n SIGN_PASS # allexport would have exported it again
unset SUPPORT_SIGN_PASS

# A relative BRAND_FILE is the caller's: resolve it before the cd below.
BRAND_FILE_ABS=""
if [[ -n "${BRAND_FILE:-}" ]]; then
	[[ -f "$BRAND_FILE" ]] || { echo "!! BRAND_FILE '$BRAND_FILE' is not a file" >&2; exit 1; }
	BRAND_FILE_ABS="$(cd "$(dirname "$BRAND_FILE")" && pwd)/$(basename "$BRAND_FILE")"
fi
cd "$(dirname "$0")"
export TMPDIR="${TMPDIR:-/var/tmp}" GOTMPDIR="${GOTMPDIR:-${TMPDIR:-/var/tmp}}"
export CGO_ENABLED=0
# Assigned first: set -e does not see a failing command substitution inside an echo.
GO_VERSION="$(go env GOVERSION)"
echo ">> go: ${GO_VERSION}"

GOWINRES="github.com/tc-hib/go-winres@v0.3.3"
DIST="dist"
# Snapshot part of the version stamp: digits, YYMM01 of the build month unless SUPPORT_SNAPSHOT says otherwise.
SNAP="${SUPPORT_SNAPSHOT:-$(date -u +%y%m)01}"
RELEASE=0
if [[ "${SUPPORT_RELEASE:-0}" == 1 || "${SUPPORT_REQUIRE_RELEASE_KEY:-0}" == 1 ]]; then
	RELEASE=1
fi
VERSION="${SUPPORT_VERSION:-${SNAP}-$(date -u +%Y%m%d%H%M)-$(git rev-parse --short HEAD 2>/dev/null || echo nogit)}"
[[ "$VERSION" =~ ^[A-Za-z0-9._+-]+$ ]] || { echo "!! version '$VERSION' has characters outside [A-Za-z0-9._+-]" >&2; exit 1; }
# The orderable form (core/update/version.go versionRe): <snap digits>-<8|12|14-digit UTC stamp>[-<rest>].
ORDERABLE_RE='^[0-9]{1,8}-([0-9]{8}|[0-9]{12}|[0-9]{14})(-[A-Za-z0-9._+-]*)?$'
PKG="github.com/abt-nz/it-support/daemon"

# --- brand -----------------------------------------------------------------------------------
# Only the keys of the brand file are taken from it (it is sourced in a subshell), each is validated, and each
# becomes a -X flag. The effective values (file over the defaults in brand/brand.go) are read back from the
# brand package itself, so the defaults live in one place only.
BRAND_KEYS=(ProductName DisplayName ServiceName Manufacturer StateDirName EnvPrefix ExeName RegistryProduct)
declare -A BRAND_PATTERN=(
	[ProductName]='^[A-Za-z0-9][A-Za-z0-9._-]*$'
	[DisplayName]='^[A-Za-z0-9][A-Za-z0-9 ._()-]*$'
	[ServiceName]='^[A-Za-z0-9_]+$'
	[Manufacturer]='^[A-Za-z0-9][A-Za-z0-9 ._()-]*$'
	[StateDirName]='^[A-Za-z0-9][A-Za-z0-9 ._()-]*$'
	[EnvPrefix]='^[A-Z][A-Z0-9_]*_$'
	[ExeName]='^[A-Za-z0-9][A-Za-z0-9._-]*\.exe$'
	[RegistryProduct]='^[A-Za-z0-9][A-Za-z0-9 ._()-]*$'
)
BRANDX=""
if [[ -n "$BRAND_FILE_ABS" ]]; then
	while IFS= read -r kv; do
		[[ -n "$kv" ]] || continue
		key="${kv%%=*}" val="${kv#*=}"
		[[ "$val" =~ ${BRAND_PATTERN[$key]} ]] || { echo "!! brand value $key='$val' in $BRAND_FILE_ABS has characters outside its allowed set (${BRAND_PATTERN[$key]})" >&2; exit 1; }
		BRANDX="$BRANDX -X '${PKG}/brand.${key}=${val}'"
	done < <(
		(
			# shellcheck disable=SC1090
			. "$BRAND_FILE_ABS"
			for k in "${BRAND_KEYS[@]}"; do
				[[ -n "${!k+x}" ]] && printf '%s=%s\n' "$k" "${!k}"
			done
		)
	)
	echo ">> brand file: $BRAND_FILE_ABS"
fi
declare -A BRAND=()
while IFS='=' read -r k v; do
	[[ -n "$k" ]] && BRAND[$k]="$v"
done < <(go run -ldflags="$BRANDX" ./brand/testdata/print)
for k in "${BRAND_KEYS[@]}"; do
	[[ -n "${BRAND[$k]:-}" ]] || { echo "!! could not read the brand value $k" >&2; exit 1; }
done
STEM="${BRAND[ExeName]%.exe}"
echo ">> brand: ${BRAND[DisplayName]} (service ${BRAND[ServiceName]}, exe ${BRAND[ExeName]}, state dir ${BRAND[StateDirName]}, env ${BRAND[EnvPrefix]}*)"
LDX="-X ${PKG}/core.Version=${VERSION}${BRANDX}"
# Slot 1 = RELEASE_PUBKEY, slot 2 = RELEASE_PUBKEY_NEXT (core/update.ReleaseKey1 / ReleaseKey2).
KEYVARS=(RELEASE_PUBKEY RELEASE_PUBKEY_NEXT)
for i in 0 1; do
	var="${KEYVARS[$i]}"
	key="${!var:-}"
	if [[ -n "$key" ]]; then
		[[ "$key" =~ ^[A-Za-z0-9+/]{43}=$ ]] || { echo "!! $var is not std base64 of 32 bytes (the public key printed by: it-support keys init / show)" >&2; exit 1; }
		LDX="$LDX -X ${PKG}/core/update.ReleaseKey$((i + 1))=${key}"
	fi
done
if [[ -z "${RELEASE_PUBKEY:-}" && -n "${RELEASE_PUBKEY_NEXT:-}" ]]; then
	echo "!! RELEASE_PUBKEY_NEXT without RELEASE_PUBKEY: the current key must stay in slot 1 while the next one is introduced" >&2
	exit 1
fi
NOKEY=0
[[ -n "${RELEASE_PUBKEY:-}${RELEASE_PUBKEY_NEXT:-}" ]] || NOKEY=1
if [[ "$RELEASE" == 1 ]]; then
	if [[ "$NOKEY" == 1 ]]; then
		echo "!! release build (SUPPORT_RELEASE=1) without RELEASE_PUBKEY: the exe could never self-update (make a key: it-support keys init --out DIR)" >&2
		exit 1
	fi
	if [[ ! "$VERSION" =~ $ORDERABLE_RE ]]; then
		echo "!! release build: version '$VERSION' is not <snap>-<YYYYMMDD[HHMM[SS]]>[-<rest>]; the anti-rollback could not order it" >&2
		exit 1
	fi
	echo ">> release build"
else
	if [[ "$NOKEY" == 1 ]]; then
		{
			echo ">> ################################################################################"
			echo ">> WARNING: NO RELEASE PUBLIC KEY (RELEASE_PUBKEY is not set)."
			echo ">> SELF-UPDATE IS DISABLED in this build: the daemon refuses every update, signed or not,"
			echo ">> so PCs that run it can never be updated remotely. Fine for a dev build, wrong for a fleet."
			echo ">> Make a key:  it-support keys init --out DIR   then  SUPPORT_RELEASE=1 RELEASE_PUBKEY=<b64> daemon/build.sh"
			echo ">> ################################################################################"
		} >&2
	else
		echo ">> WARNING: dev build (not SUPPORT_RELEASE=1): do not publish it"
	fi
	if [[ ! "$VERSION" =~ $ORDERABLE_RE ]]; then
		echo ">> WARNING: version '$VERSION' is not orderable: a release build would refuse it, and this binary takes any signed version"
	fi
fi
echo ">> version: ${VERSION}"

rm -rf "$DIST"
mkdir -p "$DIST"

# Windows resources (manifest + version info) -> rsrc_windows_amd64.syso next to main.go, removed after. The
# go-winres input is generated from winres/winres.json.tmpl and the brand into a scratch dir.
SYSO="rsrc_windows_amd64.syso"
WORK="$(mktemp -d)"
trap 'rm -f "$SYSO"; rm -rf "$WORK"' EXIT
IDENTITY="${BRAND[Manufacturer]//[^A-Za-z0-9]/}.${BRAND[ServiceName]}"
sed -e "s|@IDENTITY_NAME@|${IDENTITY}|g" -e "s|@DISPLAY_NAME@|${BRAND[DisplayName]}|g" \
	-e "s|@MANUFACTURER@|${BRAND[Manufacturer]}|g" -e "s|@PRODUCT_NAME@|${BRAND[ProductName]}|g" \
	-e "s|@EXE_NAME@|${BRAND[ExeName]}|g" winres/winres.json.tmpl >"$WORK/winres.json"
! grep -q '@[A-Z_]*@' "$WORK/winres.json" || { echo "!! winres/winres.json.tmpl has a placeholder the build does not fill" >&2; exit 1; }
NUMVER="$(date -u +%y.%-m.%-d.%-H%M)"
echo ">> go-winres (${GOWINRES}) → ${SYSO}"
go run "$GOWINRES" make --arch amd64 --in "$WORK/winres.json" --out rsrc \
	--file-version "$NUMVER" --product-version "$NUMVER"
[[ -f "$SYSO" ]] || { echo "!! go-winres did not produce $SYSO" >&2; exit 1; }

echo ">> windows/amd64"
# variablemake is off for lxn/walk: since Go 1.25 a small make([]uint16, n) can live on the goroutine stack, and
# walk passes such a buffer to WM_GETTEXT as a uintptr, which is not adjusted when the callback moves the stack.
GOOS=windows GOARCH=amd64 go build -trimpath -gcflags='github.com/lxn/walk=-d=variablemakehash=qn' -ldflags="-s -w ${LDX}" -o "$DIST/${STEM}-windows-amd64.exe" .
rm -f "$SYSO"
echo ">> linux/amd64 (headless, helper stub)"
GOOS=linux GOARCH=amd64 go build -trimpath -ldflags="-s -w ${LDX}" -o "$DIST/${STEM}-linux-amd64" .

if [[ -n "${SUPPORT_SIGN_PFX:-}" ]]; then
	command -v osslsigncode >/dev/null || { echo "!! osslsigncode not installed; cannot sign" >&2; exit 1; }
	f="$DIST/${STEM}-windows-amd64.exe"
	echo ">> Authenticode-signing $f"
	PASS_ARGS=(-pass "")
	if [[ -n "$SIGN_PASS" ]]; then
		(umask 077 && printf '%s' "$SIGN_PASS" >"$WORK/signpass")
		PASS_ARGS=(-readpass "$WORK/signpass")
	fi
	rc=0
	osslsigncode sign -pkcs12 "$SUPPORT_SIGN_PFX" "${PASS_ARGS[@]}" \
		-n "${BRAND[DisplayName]}" ${SUPPORT_SIGN_URL:+-i "$SUPPORT_SIGN_URL"} -t "http://timestamp.sectigo.com" -in "$f" -out "$f.signed" || rc=$?
	rm -f "$WORK/signpass"
	((rc == 0)) || exit "$rc"
	mv "$f.signed" "$f"
else
	echo ">> (exe unsigned: set SUPPORT_SIGN_PFX=cert.pfx [SUPPORT_SIGN_PASS=...] to Authenticode-sign)"
fi

printf '%s\n' "$VERSION" >"$DIST/VERSION"
(cd "$DIST" && sha256sum -- "${STEM}"-* >SHA256SUMS)
echo ">> dist/:"
ls -la "$DIST"
cat "$DIST/SHA256SUMS"
