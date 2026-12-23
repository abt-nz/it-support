// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package main

import (
	"fmt"
	"strings"
	"testing"

	"github.com/abt-nz/it-support/daemon/core/link"
)

func TestStateDirTextsNameThePlace(t *testing.T) {
	const dir = "/data/it-support"
	const aside = "it-support.untrusted-0123456789abcdef"
	const reason = "link.json is owned by S-1-5-21-1"
	moved := stateDirMovedText(dir, link.StateDirResult{MovedTo: []string{aside}, Reason: reason})
	for _, want := range []string{dir, aside, reason} {
		if !strings.Contains(moved, want) {
			t.Errorf("moved text %q lacks %q", moved, want)
		}
	}
	err := fmt.Errorf("%w: access is denied", link.ErrStateDir)
	failed := stateDirFailedText(dir, link.StateDirResult{}, err)
	for _, want := range []string{dir, "access is denied"} {
		if !strings.Contains(failed, want) {
			t.Errorf("failed text %q lacks %q", failed, want)
		}
	}
}
