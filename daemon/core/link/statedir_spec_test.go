// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build !windows

package link

import (
	"testing"

	"github.com/abt-nz/it-support/daemon/brand"
)

func TestDefaultStateDirUsesStateDirName(t *testing.T) {
	t.Setenv(brand.EnvPrefix+"STATE_DIR", "")
	if got := DefaultStateDir(); got != "/var/lib/"+brand.StateDirName {
		t.Fatalf("got %q", got)
	}
	old := brand.StateDirName
	brand.StateDirName = "AcmeSupport"
	defer func() { brand.StateDirName = old }()
	if got := DefaultStateDir(); got != "/var/lib/AcmeSupport" {
		t.Fatalf("got %q", got)
	}
}

func TestDefaultStateDirEnvFollowsPrefix(t *testing.T) {
	old := brand.EnvPrefix
	brand.EnvPrefix = "ACME_SUPPORT_"
	defer func() { brand.EnvPrefix = old }()
	t.Setenv("ACME_SUPPORT_STATE_DIR", "/x/y")
	t.Setenv("IT_SUPPORT_STATE_DIR", "/wrong")
	if got := DefaultStateDir(); got != "/x/y" {
		t.Fatalf("got %q", got)
	}
}
