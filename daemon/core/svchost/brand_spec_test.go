// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package svchost

import (
	"os/exec"
	"strings"
	"testing"
)

func TestServiceNameDefault(t *testing.T) {
	if ServiceName != "ItSupport" {
		t.Fatalf("default service name = %q", ServiceName)
	}
}

// A rebranded build links the service name with -X; the name the install code uses must follow it.
func TestServiceNameFollowsLdflags(t *testing.T) {
	cmd := exec.Command("go", "run",
		"-ldflags=-X github.com/abt-nz/it-support/daemon/brand.ServiceName=AcmeSupport", "./testdata/svcname")
	out, err := cmd.CombinedOutput()
	if err != nil {
		t.Fatalf("go run: %v\n%s", err, out)
	}
	if got := strings.TrimSpace(string(out)); !strings.HasPrefix(got, "AcmeSupport|") {
		t.Fatalf("got %q, want service name AcmeSupport", got)
	}
}
