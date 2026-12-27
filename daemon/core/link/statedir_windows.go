// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build windows

package link

import (
	"errors"
	"fmt"
	"io/fs"
	"os"
	"path/filepath"
	"time"
	"unsafe"

	"golang.org/x/sys/windows"

	"github.com/abt-nz/it-support/daemon/core/winfs"
)

const (
	// stateDirACL: full control for SYSTEM and Administrators only, inherited by children; not inherited from above (P).
	stateDirACL = "D:P(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)"

	inspectAccess = winfs.ExamineAccess
	inspectOpts   = winfs.ExamineOpts
)

// betweenStateDirChecks, when set, runs after the first examination of the directory and before its rights are put
// right (tests).
var betweenStateDirChecks func()

type platformStateDir struct{}

func (platformStateDir) pause(d time.Duration) { time.Sleep(d) }

// stateDirAccount is this process's user and whether it may make Administrators the owner of a file.
func stateDirAccount() (self *windows.SID, admin bool, err error) {
	tu, err := windows.GetCurrentProcessToken().GetTokenUser()
	if err != nil {
		return nil, false, err
	}
	ba, err := windows.CreateWellKnownSid(windows.WinBuiltinAdministratorsSid)
	if err != nil {
		return nil, false, err
	}
	admin, err = windows.Token(0).IsMember(ba) // false for the filtered token of an administrator
	return tu.User.Sid, admin, err
}

// stateDirSD is the wanted security descriptor: owner Administrators, or this user (who then also needs access) when the
// process may not set that owner (a manual run without administrator rights).
func stateDirSD() (*windows.SECURITY_DESCRIPTOR, error) {
	self, admin, err := stateDirAccount()
	if err != nil {
		return nil, err
	}
	if admin {
		return windows.SecurityDescriptorFromString("O:BA" + stateDirACL)
	}
	s := self.String()
	return windows.SecurityDescriptorFromString("O:" + s + stateDirACL + "(A;OICI;FA;;;" + s + ")")
}

func (platformStateDir) create(dir string) error {
	sd, err := stateDirSD()
	if err != nil {
		return err
	}
	p, err := windows.UTF16PtrFromString(dir)
	if err != nil {
		return err
	}
	sa := &windows.SecurityAttributes{SecurityDescriptor: sd}
	sa.Length = uint32(unsafe.Sizeof(*sa))
	err = windows.CreateDirectory(p, sa)
	if errors.Is(err, fs.ErrNotExist) { // a missing parent (--state-dir)
		if err := os.MkdirAll(filepath.Dir(dir), 0o700); err != nil {
			return err
		}
		err = windows.CreateDirectory(p, sa)
	}
	return err
}

// trustedSID reports SYSTEM, Administrators and the process's own user.
func trustedSID(sid, self *windows.SID) bool {
	return sid.IsWellKnown(windows.WinLocalSystemSid) || sid.IsWellKnown(windows.WinBuiltinAdministratorsSid) || sid.Equals(self)
}

func (platformStateDir) check(dir string) (string, error) {
	self, _, err := stateDirAccount()
	if err != nil {
		return "", err
	}
	trusted := func(sid *windows.SID) bool { return trustedSID(sid, self) }
	// First with the rights that only looking needs: a directory of somebody else may deny the rest.
	h, err := winfs.Open(dir, inspectAccess, winfs.ShareAll, windows.FILE_OPEN, inspectOpts)
	if err != nil {
		return "", err
	}
	finding, info, err := winfs.Examine(h, dir, trusted)
	_ = windows.CloseHandle(h)
	if err != nil || finding != nil {
		return finding.String(), err
	}
	if !info.IsDir() {
		return "", fmt.Errorf("%q is a file", dir)
	}
	h, err = winfs.Open(dir, inspectAccess|windows.WRITE_DAC|windows.FILE_LIST_DIRECTORY|windows.FILE_TRAVERSE, winfs.ShareAll,
		windows.FILE_OPEN, inspectOpts|windows.FILE_DIRECTORY_FILE)
	if err != nil {
		return "", err
	}
	d := os.NewFile(uintptr(h), dir)
	defer d.Close()
	if finding, _, err := winfs.Examine(h, dir, trusted); err != nil || finding != nil { // this handle is the one that is used from here on
		return finding.String(), err
	}
	if finding, err := winfs.ExamineTree(d, ".", trusted); err != nil || finding != nil {
		return finding.String(), err
	}
	if betweenStateDirChecks != nil {
		betweenStateDirChecks()
	}
	sd, err := stateDirSD()
	if err != nil {
		return "", err
	}
	dacl, _, err := sd.DACL()
	if err != nil {
		return "", err
	}
	if err := windows.SetSecurityInfo(h, windows.SE_FILE_OBJECT,
		windows.DACL_SECURITY_INFORMATION|windows.PROTECTED_DACL_SECURITY_INFORMATION, nil, nil, dacl, nil); err != nil {
		return "", fmt.Errorf("set the rights of %q: %w", dir, err)
	}
	finding, err = winfs.ExamineTree(d, ".", trusted) // nobody else can add anything now: what came in between is found here
	return finding.String(), err
}

func (platformStateDir) moveAside(dir, newName string) error {
	h, err := winfs.Open(dir, windows.DELETE|windows.FILE_READ_ATTRIBUTES, winfs.ShareAll, windows.FILE_OPEN, inspectOpts)
	if err != nil {
		return err
	}
	defer windows.CloseHandle(h)
	return winfs.Rename(h, 0, newName, false)
}
