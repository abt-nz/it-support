//go:build !windows

// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package ops

import (
	"errors"
	"os"
	"path/filepath"
	"syscall"
	"testing"
)

// A failed file call keeps the operating system's error number beside an unchanged error text.
func TestFileErrorsKeepTheErrno(t *testing.T) {
	dir := t.TempDir()
	loop := filepath.Join(dir, "loop")
	if err := os.Symlink(loop, loop); err != nil {
		t.Fatal(err)
	}
	missing := filepath.Join(dir, "missing")
	_, openErr := os.Open(loop)
	if openErr == nil {
		t.Fatal("a symlink to itself opened")
	}
	cases := []struct {
		path  string
		text  string
		errno syscall.Errno
	}{
		{loop, "io_error: " + openErr.Error(), syscall.ELOOP},
		{missing, "not_found: no such file or folder", syscall.ENOENT},
	}
	for _, tc := range cases {
		_, _, _, err := PrepareGet(tc.path, 0)
		var e *Error
		if !errors.As(err, &e) {
			t.Fatalf("PrepareGet(%q) = %v", tc.path, err)
		}
		if e.Error() != tc.text || e.Errno != tc.errno {
			t.Errorf("PrepareGet(%q) = %q errno %d, want %q errno %d", tc.path, e.Error(), int(e.Errno), tc.text, int(tc.errno))
		}
	}
}
