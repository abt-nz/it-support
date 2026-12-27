// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build windows

package ops

import (
	"fmt"

	"golang.org/x/sys/windows"

	"github.com/abt-nz/it-support/daemon/core/winfs"
)

// driveType asks Windows what kind of drive root (`C:\`) is (tests replace it).
var driveType = func(root string) uint32 {
	p, err := windows.UTF16PtrFromString(root)
	if err != nil {
		return windows.DRIVE_UNKNOWN
	}
	return windows.GetDriveType(p)
}

// checkRead refuses a path that listing and download may not read: they reach only the PC's own drives. It is called with the
// path as received, before anything is opened.
func checkRead(p string) error {
	if !winfs.LocalPath(p) {
		return errf("bad_request", `give a local path with a drive letter, such as C:\folder\file; network paths, device paths and `+
			"reserved device names are refused")
	}
	switch driveType(p[:2] + `\`) {
	case windows.DRIVE_FIXED, windows.DRIVE_REMOVABLE, windows.DRIVE_CDROM, windows.DRIVE_RAMDISK:
		return nil
	case windows.DRIVE_NO_ROOT_DIR:
		return errf("not_found", "no such drive")
	}
	return errf("bad_request", fmt.Sprintf("give a local path: drive %s is not one of the PC's own drives (only fixed, removable, "+
		"CD-ROM and RAM disks are read)", p[:2]))
}
