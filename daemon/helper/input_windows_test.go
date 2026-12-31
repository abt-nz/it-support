// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package helper

import (
	"testing"
	"unsafe"

	"github.com/lxn/win"
)

// A SendInput that fails gives the error number of that very call. A wrong size of the structure makes it fail with
// ERROR_INVALID_PARAMETER (87) and injects nothing.
func TestWindowsSendInputFailureHasErrno(t *testing.T) {
	in := win.MOUSE_INPUT{Type: win.INPUT_MOUSE}
	err := sendOneInput(unsafe.Pointer(&in), unsafe.Sizeof(in)-1, "move")
	if err == nil {
		t.Fatal("SendInput with a wrong size succeeded")
	}
	if got := callErrno(err); got != 87 {
		t.Fatalf("callErrno(%v) = %d, want 87", err, got)
	}
}
