// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

// exitcode is a `go test -exec` wrapper (.github/workflows/pr.yml): it runs the command of its arguments and then
// prints the exit code as a full 32-bit value, which `go test` leaves out once the test binary has printed something.
// It exits 1 when the command's exit code is not 0.
//
// Usage: exitcode <program> [args...]
package main

import (
	"errors"
	"fmt"
	"os"
	"os/exec"
)

func main() {
	if len(os.Args) < 2 {
		fmt.Fprintln(os.Stderr, "usage: exitcode <program> [args...]")
		os.Exit(2)
	}
	cmd := exec.Command(os.Args[1], os.Args[2:]...)
	// The files themselves, not copies: the child writes to our handles, and nothing it wrote is lost with it.
	cmd.Stdin, cmd.Stdout, cmd.Stderr = os.Stdin, os.Stdout, os.Stderr
	if err := cmd.Start(); err != nil {
		fmt.Fprintf(os.Stderr, "exitcode: cannot start %s: %v\n", os.Args[1], err)
		os.Exit(1)
	}
	err := cmd.Wait()
	var exit *exec.ExitError
	if err != nil && !errors.As(err, &exit) {
		fmt.Fprintf(os.Stderr, "exitcode: waiting for %s: %v\n", os.Args[1], err)
		os.Exit(1)
	}
	// -1 (a signal, not on Windows) shows as 0xFFFFFFFF.
	code := uint32(cmd.ProcessState.ExitCode())
	// The leading newline: the child's output may not end with one.
	fmt.Printf("\ntest binary exit code 0x%08X (%d)\n", code, code)
	if code != 0 {
		os.Exit(1)
	}
}
