// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build windows

package winfs

import (
	"errors"
	"fmt"
	"io"
	"io/fs"
	"os"
	"path/filepath"
	"unsafe"

	"golang.org/x/sys/windows"
)

const (
	// ExamineAccess and ExamineOpts are what Examine needs of a handle: a link is opened itself, not what it names.
	ExamineAccess = windows.READ_CONTROL | windows.FILE_READ_ATTRIBUTES
	ExamineOpts   = windows.FILE_OPEN_REPARSE_POINT

	// changeRights are the rights of an access entry that change a file or folder, its attributes, its rights or its owner.
	fileDeleteChild = 0x40
	changeRights    = windows.FILE_WRITE_DATA | windows.FILE_APPEND_DATA | windows.FILE_WRITE_EA | windows.FILE_WRITE_ATTRIBUTES |
		fileDeleteChild | windows.DELETE | windows.WRITE_DAC | windows.WRITE_OWNER | windows.GENERIC_WRITE | windows.GENERIC_ALL

	// The access entry types that decide here; every other type that is not a denial counts as one that may allow.
	aceDeniedObject         = 6
	aceDeniedCallback       = 10
	aceDeniedCallbackObject = 12
)

// Trusted reports whether an account may own and change what is examined. The caller decides; there is no default.
type Trusted func(sid *windows.SID) bool

// Finding is an established reason not to trust an entry. nil: nothing was found.
type Finding struct {
	Entry   string       // the name the entry was examined under
	Reason  string       // "is a link", "is owned by", ...
	Account *windows.SID // the account that Reason ends with, nil when it names none
}

// String is the finding with the account as a SID, "" for nil.
func (f *Finding) String() string {
	switch {
	case f == nil:
		return ""
	case f.Account == nil:
		return fmt.Sprintf("%q %s", f.Entry, f.Reason)
	}
	return fmt.Sprintf("%q %s %s", f.Entry, f.Reason, f.Account)
}

// Examine looks at one open entry (opened with ExamineAccess and ExamineOpts): a link, a hard link, an owner or a right to
// change it that is not trusted is a finding. It changes nothing. name is only for the text.
func Examine(h windows.Handle, name string, trusted Trusted) (*Finding, Info, error) {
	info, err := Stat(h)
	if err != nil {
		return nil, info, fmt.Errorf("%q: %w", name, err)
	}
	if info.IsLink() {
		return &Finding{Entry: name, Reason: "is a link"}, info, nil
	}
	if !info.IsDir() && info.Links > 1 {
		return &Finding{Entry: name, Reason: "is a hard link"}, info, nil
	}
	owner, err := Owner(h)
	if err != nil {
		return nil, info, fmt.Errorf("owner of %q: %w", name, err)
	}
	if !trusted(owner) {
		return &Finding{Entry: name, Reason: "is owned by", Account: owner}, info, nil
	}
	f, err := examineRights(h, name, trusted)
	return f, info, err
}

// examineRights looks at the access list of an open entry as it was found: no account that is not trusted may have a right
// to change it. Rights to read only are no finding.
func examineRights(h windows.Handle, name string, trusted Trusted) (*Finding, error) {
	sd, err := windows.GetSecurityInfo(h, windows.SE_FILE_OBJECT, windows.DACL_SECURITY_INFORMATION)
	if err != nil {
		return nil, fmt.Errorf("rights of %q: %w", name, err)
	}
	dacl, _, err := sd.DACL()
	if err != nil && !errors.Is(err, windows.ERROR_OBJECT_NOT_FOUND) {
		return nil, fmt.Errorf("rights of %q: %w", name, err)
	}
	if err != nil || dacl == nil {
		return &Finding{Entry: name, Reason: "has no access list: everyone may change it"}, nil
	}
	for i := uint32(0); i < uint32(dacl.AceCount); i++ {
		var ace *windows.ACCESS_ALLOWED_ACE // the header and the mask are the same in every type
		if err := windows.GetAce(dacl, i, &ace); err != nil {
			return nil, fmt.Errorf("rights of %q: %w", name, err)
		}
		if ace.Header.AceFlags&windows.INHERIT_ONLY_ACE != 0 || ace.Mask&changeRights == 0 {
			continue
		}
		switch ace.Header.AceType {
		case windows.ACCESS_DENIED_ACE_TYPE, aceDeniedObject, aceDeniedCallback, aceDeniedCallbackObject:
		case windows.ACCESS_ALLOWED_ACE_TYPE:
			if sid := (*windows.SID)(unsafe.Pointer(&ace.SidStart)); !trusted(sid) {
				account, err := sid.Copy() // sid lies in the memory of sd
				if err != nil {
					return nil, fmt.Errorf("rights of %q: %w", name, err)
				}
				return &Finding{Entry: name, Reason: "may be changed by", Account: account}, nil
			}
		default:
			return &Finding{Entry: name, Reason: fmt.Sprintf("has an access entry of type %d with a right to change it", ace.Header.AceType)}, nil
		}
	}
	return nil, nil
}

// ExamineTree examines every entry below the open folder d (opened with FILE_LIST_DIRECTORY too), at any depth, and
// stops at the first finding. d itself is not examined. path is only for the text.
func ExamineTree(d *os.File, path string, trusted Trusted) (*Finding, error) {
	if _, err := d.Seek(0, io.SeekStart); err != nil {
		return nil, err
	}
	names, err := d.Readdirnames(-1)
	if err != nil {
		var pe *fs.PathError // its text would hold the name unquoted
		if errors.As(err, &pe) {
			err = pe.Err
		}
		return nil, fmt.Errorf("list %q: %w", path, err)
	}
	for _, n := range names {
		sub := filepath.Join(path, n)
		h, err := OpenAt(windows.Handle(d.Fd()), n, ExamineAccess, ShareAll, windows.FILE_OPEN, ExamineOpts)
		if errors.Is(err, fs.ErrNotExist) {
			continue // gone since the listing
		}
		if err != nil {
			return nil, fmt.Errorf("open %q: %w", sub, err)
		}
		f, info, err := Examine(h, sub, trusted)
		_ = windows.CloseHandle(h)
		if err != nil || f != nil {
			return f, err
		}
		if !info.IsDir() {
			continue
		}
		h, err = OpenAt(windows.Handle(d.Fd()), n, ExamineAccess|windows.FILE_LIST_DIRECTORY, ShareAll, windows.FILE_OPEN,
			ExamineOpts|windows.FILE_DIRECTORY_FILE)
		if errors.Is(err, fs.ErrNotExist) {
			continue
		}
		if err != nil {
			return nil, fmt.Errorf("open %q: %w", sub, err)
		}
		s := os.NewFile(uintptr(h), sub)
		f, _, err = Examine(h, sub, trusted) // this handle is the one that is listed
		if err == nil && f == nil {
			f, err = ExamineTree(s, sub, trusted)
		}
		_ = s.Close()
		if err != nil || f != nil {
			return f, err
		}
	}
	return nil, nil
}
