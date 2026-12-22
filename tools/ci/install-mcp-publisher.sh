#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
# Download the pinned mcp-publisher (Linux amd64), check the archive against its sha256 BEFORE unpacking it, and put the
# binary into <directory>.
#
# Usage: MCP_PUBLISHER_VERSION=X.Y.Z MCP_PUBLISHER_SHA256=<64 hex> tools/ci/install-mcp-publisher.sh <directory>
# Exit status: 0 installed, 1 failed (usage and checksum mismatch included).
set -euo pipefail

DEST="${1:?usage: install-mcp-publisher.sh <directory>}"
: "${MCP_PUBLISHER_VERSION:?MCP_PUBLISHER_VERSION is not set}"
: "${MCP_PUBLISHER_SHA256:?MCP_PUBLISHER_SHA256 is not set}"

archive="$(mktemp)"
trap 'rm -f -- "$archive"' EXIT
curl -fsSL --retry 3 -o "$archive" \
	"https://github.com/modelcontextprotocol/registry/releases/download/v${MCP_PUBLISHER_VERSION}/mcp-publisher_linux_amd64.tar.gz"
echo "${MCP_PUBLISHER_SHA256}  $archive" | sha256sum -c -
tar -C "$DEST" -xzf "$archive" mcp-publisher
