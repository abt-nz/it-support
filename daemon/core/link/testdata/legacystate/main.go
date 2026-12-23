// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build windows

// Command legacystate makes a state directory the way 0.1.0 made it, for the CI check that such a directory is
// accepted: legacystate <dir>. Run it as the service account.
package main

import (
	"fmt"
	"os"
	"path/filepath"

	"golang.org/x/sys/windows"
)

// The next constant and the two functions after it are 0.1.0's, word for word. Do not bring them up to date.

// stateDirSDDL: protected DACL, full control for SYSTEM and Administrators only, inherited by children.
const stateDirSDDL = "D:P(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)"

// EnsureStateDir creates dir and applies the protected SYSTEM+Administrators DACL.
func EnsureStateDir(dir string) error {
	if err := os.MkdirAll(dir, 0o700); err != nil {
		return fmt.Errorf("link: create state dir %q: %w", dir, err)
	}
	sd, err := windows.SecurityDescriptorFromString(stateDirSDDL)
	if err != nil {
		return fmt.Errorf("link: state dir SDDL: %w", err)
	}
	dacl, _, err := sd.DACL()
	if err != nil {
		return fmt.Errorf("link: state dir DACL: %w", err)
	}
	if err := windows.SetNamedSecurityInfo(dir, windows.SE_FILE_OBJECT,
		windows.DACL_SECURITY_INFORMATION|windows.PROTECTED_DACL_SECURITY_INFORMATION, nil, nil, dacl, nil); err != nil {
		return fmt.Errorf("link: set state dir ACL: %w", err)
	}
	return nil
}

func writeAtomic(path string, data []byte) error {
	tmp := path + ".tmp"
	if err := os.WriteFile(tmp, data, 0o600); err != nil {
		return err
	}
	if err := os.Rename(tmp, path); err != nil {
		_ = os.Remove(tmp)
		return err
	}
	return nil
}

func appendLine(path string) error {
	f, err := os.OpenFile(path, os.O_WRONLY|os.O_CREATE|os.O_APPEND, 0o600)
	if err != nil {
		return err
	}
	_, err = f.WriteString("legacy\n")
	if cerr := f.Close(); err == nil {
		err = cerr
	}
	return err
}

func run(dir string) error {
	if err := EnsureStateDir(dir); err != nil {
		return err
	}
	for _, name := range []string{"link.json", "device_ed25519.key", "install_key.sealed", "update_state.json"} {
		if err := writeAtomic(filepath.Join(dir, name), []byte("{}")); err != nil {
			return err
		}
	}
	// daemon.log.1 comes from a rotation: a rename of the log.
	log := filepath.Join(dir, "daemon.log")
	if err := appendLine(log); err != nil {
		return err
	}
	if err := os.Rename(log, log+".1"); err != nil {
		return err
	}
	for _, name := range []string{"daemon.log", "helper-crash.log"} {
		if err := appendLine(filepath.Join(dir, name)); err != nil {
			return err
		}
	}
	return nil
}

func main() {
	if len(os.Args) != 2 {
		fmt.Fprintln(os.Stderr, "usage: legacystate <dir>")
		os.Exit(2)
	}
	if err := run(os.Args[1]); err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
}
