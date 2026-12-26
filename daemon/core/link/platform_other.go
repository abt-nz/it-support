// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build !windows

package link

import (
	"errors"
	"os"
	"time"

	"github.com/abt-nz/it-support/daemon/brand"
)

// On non-Windows hosts (headless dev build, CI) secrets are plain 0600 files in a 0700 dir:
// a file key, not a sealed one. Production PCs are Windows (DPAPI, platform_windows.go).
func seal(plain []byte) ([]byte, error)    { return append([]byte(nil), plain...), nil }
func unseal(sealed []byte) ([]byte, error) { return append([]byte(nil), sealed...), nil }

// renameDurable replaces newPath with oldPath.
func renameDurable(oldPath, newPath string) error { return os.Rename(oldPath, newPath) }

// platformStateDir off Windows (development only): the directory is made 0700, nothing is examined or moved.
type platformStateDir struct{}

func (platformStateDir) create(dir string) error {
	if err := os.MkdirAll(dir, 0o700); err != nil {
		return err
	}
	return os.Chmod(dir, 0o700)
}
func (platformStateDir) check(string) (string, error)   { return "", nil }
func (platformStateDir) moveAside(string, string) error { return errors.New("unsupported") }
func (platformStateDir) pause(time.Duration)            {}

// DefaultStateDir is $<brand env prefix>STATE_DIR (IT_SUPPORT_STATE_DIR by default), else /var/lib/<brand state dir>.
func DefaultStateDir() string {
	if d := brand.Getenv("STATE_DIR"); d != "" {
		return d
	}
	return "/var/lib/" + brand.StateDirName
}

// ReadMSIRegistry has no registry off Windows: the headless build takes EnrollUrl and the install key
// from $<brand env prefix>ENROLL_URL and $<brand env prefix>INSTALL_KEY instead.
func ReadMSIRegistry() (enrollURL, installKey string, err error) {
	return brand.Getenv("ENROLL_URL"), brand.Getenv("INSTALL_KEY"), nil
}

// ClearMSIInstallKey is a no-op off Windows (an environment variable cannot be removed for the parent).
func ClearMSIInstallKey() error { return nil }
