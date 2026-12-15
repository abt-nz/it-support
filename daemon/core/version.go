// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

// Package core holds the build stamp of the daemon exe.
package core

// Version is stamped at build time by build.sh:
//
//	-ldflags "-X github.com/abt-nz/it-support/daemon/core.Version=<snap>-<date>-<sha>"
//
// The relay compares it with manifest.version (welcome.update).
var Version = "dev"
