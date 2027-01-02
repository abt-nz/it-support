// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build !windows

package helper

import (
	"errors"
	"io"
)

// newServiceBackend is the helper's backend; off Windows there are no windows to put in a process of their own.
func newServiceBackend() Backend { return newBackend() }

// RunWindows is the process that shows the windows of a helper. It exists on Windows only.
func RunWindows(io.Reader, io.Writer) error {
	return errors.New("helper: the window process is only on Windows")
}
