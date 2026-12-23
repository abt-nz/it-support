#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
# Install a pinned vulnerability scanner (Linux amd64) into <directory>. osv-scanner: a release binary, checked against
# its sha256 BEFORE it is installed. govulncheck: built by `go install`, which checks the Go checksum database.
#
# Usage: tools/ci/install-scanner.sh <govulncheck|osv-scanner> <directory>
# Exit status: 0 installed, 2 could not install (usage and checksum mismatch included).
set -uo pipefail

# change a version and its checksum together
GOVULNCHECK_VERSION=v1.11.0
# govulncheck is built with this Go; it analyses with the Go on PATH when it runs
GOVULNCHECK_TOOLCHAIN=go1.27.5
OSV_SCANNER_VERSION=2.8.1
OSV_SCANNER_SHA256=57f5f728d1d2e5fe74c38e9e900d3ce707316b206360cfc3a798eb997d183b1f

usage='usage: install-scanner.sh <govulncheck|osv-scanner> <directory>'
if [[ $# -ne 2 || ($1 != govulncheck && $1 != osv-scanner) ]]; then
	echo "$usage" >&2
	exit 2
fi
NAME="$1"

fail() {
	echo "::error title=Could not check::cannot install $NAME"
	exit 2
}

DEST="$(cd "$2" && pwd)" || fail
work="$(mktemp -d)" || fail
trap 'rm -rf -- "$work"' EXIT

case $NAME in
osv-scanner)
	curl -fsSL --retry 3 --retry-all-errors -o "$work/osv-scanner" \
		"https://github.com/google/osv-scanner/releases/download/v${OSV_SCANNER_VERSION}/osv-scanner_linux_amd64" || fail
	echo "${OSV_SCANNER_SHA256}  $work/osv-scanner" | sha256sum -c - || fail
	install -m 0755 "$work/osv-scanner" "$DEST/osv-scanner" || fail
	;;
govulncheck)
	cd "$work" || fail
	for pause in 20 60 ''; do
		GOBIN="$DEST" GOTOOLCHAIN="$GOVULNCHECK_TOOLCHAIN" GOFLAGS='' \
			go install "golang.org/x/vuln/cmd/govulncheck@$GOVULNCHECK_VERSION" && exit 0
		[[ -n $pause ]] || break
		sleep "$pause"
	done
	fail
	;;
esac
