// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build windows

package link

import (
	"errors"
	"fmt"
	"io"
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

	inspectAccess = windows.READ_CONTROL | windows.FILE_READ_ATTRIBUTES
	inspectOpts   = windows.FILE_OPEN_REPARSE_POINT

	// changeRights are the rights of an access entry that change a file or folder, its attributes, its rights or its owner.
	fileDeleteChild = 0x40
	changeRights    = windows.FILE_WRITE_DATA | windows.FILE_APPEND_DATA | windows.FILE_WRITE_EA | windows.FILE_WRITE_ATTRIBUTES |
		fileDeleteChild | windows.DELETE | windows.WRITE_DAC | windows.WRITE_OWNER | windows.GENERIC_WRITE | windows.GENERIC_ALL

	// The access entry types that decide here; every other type that is not a denial counts as one that may allow.
	aceDeniedObject         = 6
	aceDeniedCallback       = 10
	aceDeniedCallbackObject = 12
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

// examine looks at one open entry: "" or what is wrong with it. name is only for the text.
func examine(h windows.Handle, name string) (finding string, info winfs.Info, err error) {
	info, err = winfs.Stat(h)
	if err != nil {
		return "", info, fmt.Errorf("%q: %w", name, err)
	}
	if info.IsLink() {
		return fmt.Sprintf("%q is a link", name), info, nil
	}
	if !info.IsDir() && info.Links > 1 {
		return fmt.Sprintf("%q is a hard link", name), info, nil
	}
	owner, err := winfs.Owner(h)
	if err != nil {
		return "", info, fmt.Errorf("owner of %q: %w", name, err)
	}
	self, _, err := stateDirAccount()
	if err != nil {
		return "", info, err
	}
	if !trustedSID(owner, self) {
		return fmt.Sprintf("%q is owned by %s", name, owner), info, nil
	}
	finding, err = examineRights(h, name, self)
	return finding, info, err
}

// trustedSID reports SYSTEM, Administrators and the process's own user.
func trustedSID(sid, self *windows.SID) bool {
	return sid.IsWellKnown(windows.WinLocalSystemSid) || sid.IsWellKnown(windows.WinBuiltinAdministratorsSid) || sid.Equals(self)
}

// examineRights looks at the access list of an open entry as it was found: no other account may have a right to change
// it. Rights to read only are no finding.
func examineRights(h windows.Handle, name string, self *windows.SID) (finding string, err error) {
	sd, err := windows.GetSecurityInfo(h, windows.SE_FILE_OBJECT, windows.DACL_SECURITY_INFORMATION)
	if err != nil {
		return "", fmt.Errorf("rights of %q: %w", name, err)
	}
	dacl, _, err := sd.DACL()
	if err != nil && !errors.Is(err, windows.ERROR_OBJECT_NOT_FOUND) {
		return "", fmt.Errorf("rights of %q: %w", name, err)
	}
	if err != nil || dacl == nil {
		return fmt.Sprintf("%q has no access list: everyone may change it", name), nil
	}
	for i := uint32(0); i < uint32(dacl.AceCount); i++ {
		var ace *windows.ACCESS_ALLOWED_ACE // the header and the mask are the same in every type
		if err := windows.GetAce(dacl, i, &ace); err != nil {
			return "", fmt.Errorf("rights of %q: %w", name, err)
		}
		if ace.Header.AceFlags&windows.INHERIT_ONLY_ACE != 0 || ace.Mask&changeRights == 0 {
			continue
		}
		switch ace.Header.AceType {
		case windows.ACCESS_DENIED_ACE_TYPE, aceDeniedObject, aceDeniedCallback, aceDeniedCallbackObject:
		case windows.ACCESS_ALLOWED_ACE_TYPE:
			if sid := (*windows.SID)(unsafe.Pointer(&ace.SidStart)); !trustedSID(sid, self) {
				return fmt.Sprintf("%q may be changed by %s", name, sid), nil
			}
		default:
			return fmt.Sprintf("%q has an access entry of type %d with a right to change it", name, ace.Header.AceType), nil
		}
	}
	return "", nil
}

// examineTree examines every entry below the open folder d.
func examineTree(d *os.File, path string) (finding string, err error) {
	if _, err := d.Seek(0, io.SeekStart); err != nil {
		return "", err
	}
	names, err := d.Readdirnames(-1)
	if err != nil {
		var pe *fs.PathError // its text would hold the name unquoted
		if errors.As(err, &pe) {
			err = pe.Err
		}
		return "", fmt.Errorf("list %q: %w", path, err)
	}
	for _, n := range names {
		sub := filepath.Join(path, n)
		h, err := winfs.OpenAt(windows.Handle(d.Fd()), n, inspectAccess, winfs.ShareAll, windows.FILE_OPEN, inspectOpts)
		if errors.Is(err, fs.ErrNotExist) {
			continue // gone since the listing
		}
		if err != nil {
			return "", fmt.Errorf("open %q: %w", sub, err)
		}
		finding, info, err := examine(h, sub)
		_ = windows.CloseHandle(h)
		if err != nil || finding != "" {
			return finding, err
		}
		if !info.IsDir() {
			continue
		}
		h, err = winfs.OpenAt(windows.Handle(d.Fd()), n, inspectAccess|windows.FILE_LIST_DIRECTORY, winfs.ShareAll, windows.FILE_OPEN,
			inspectOpts|windows.FILE_DIRECTORY_FILE)
		if errors.Is(err, fs.ErrNotExist) {
			continue
		}
		if err != nil {
			return "", fmt.Errorf("open %q: %w", sub, err)
		}
		f := os.NewFile(uintptr(h), sub)
		finding, _, err = examine(h, sub) // this handle is the one that is listed
		if err == nil && finding == "" {
			finding, err = examineTree(f, sub)
		}
		_ = f.Close()
		if err != nil || finding != "" {
			return finding, err
		}
	}
	return "", nil
}

func (platformStateDir) check(dir string) (string, error) {
	// First with the rights that only looking needs: a directory of somebody else may deny the rest.
	h, err := winfs.Open(dir, inspectAccess, winfs.ShareAll, windows.FILE_OPEN, inspectOpts)
	if err != nil {
		return "", err
	}
	finding, info, err := examine(h, dir)
	_ = windows.CloseHandle(h)
	if err != nil || finding != "" {
		return finding, err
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
	if finding, _, err := examine(h, dir); err != nil || finding != "" { // this handle is the one that is used from here on
		return finding, err
	}
	if finding, err := examineTree(d, "."); err != nil || finding != "" {
		return finding, err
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
	return examineTree(d, ".") // nobody else can add anything now: what came in between is found here
}

func (platformStateDir) moveAside(dir, newName string) error {
	h, err := winfs.Open(dir, windows.DELETE|windows.FILE_READ_ATTRIBUTES, winfs.ShareAll, windows.FILE_OPEN, inspectOpts)
	if err != nil {
		return err
	}
	defer windows.CloseHandle(h)
	return winfs.Rename(h, 0, newName, false)
}
