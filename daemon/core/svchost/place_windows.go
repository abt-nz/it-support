// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build windows

package svchost

import (
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"unsafe"

	"github.com/abt-nz/it-support/daemon/brand"
	"github.com/abt-nz/it-support/daemon/core/winfs"
	"golang.org/x/sys/windows"
)

// The place of the exe that --install-service registers: a folder of its own below the 64-bit Program Files, which only
// SYSTEM, Administrators and TrustedInstaller may change. The check only reads.

// errPlace: the exe does not lie in such a place, or that could not be told. Nothing was changed.
var errPlace = errors.New("refused, nothing was changed")

const (
	trustedInstallerSID = "S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464"

	// tokenElevationTypeDefault (TOKEN_ELEVATION_TYPE): the token has no second half, the account always runs with the
	// rights it has here.
	tokenElevationTypeDefault = 1
)

// programFolders are the paths of the two Program Files folders. x86 is only for the text of a refusal, "" when unknown.
type programFolders struct{ x64, x86 string }

// knownProgramFolders asks Windows, not the environment, which the caller may set.
func knownProgramFolders() (programFolders, error) {
	x64, err := windows.KnownFolderPath(windows.FOLDERID_ProgramFilesX64, windows.KF_FLAG_DEFAULT)
	if err != nil {
		return programFolders{}, err
	}
	x86, err := windows.KnownFolderPath(windows.FOLDERID_ProgramFilesX86, windows.KF_FLAG_DEFAULT)
	if err != nil {
		x86 = ""
	}
	return programFolders{x64: x64, x86: x86}, nil
}

// trustedFor is who may own and change the place: SYSTEM, Administrators, TrustedInstaller, and the account that runs the
// command when it is an administrator whose token is not split. With a split token the account's ordinary programs run
// without administrator rights and could change what it owns.
func trustedFor(user *windows.SID, elevationType uint32, admin bool) winfs.Trusted {
	own := admin && elevationType == tokenElevationTypeDefault
	return func(sid *windows.SID) bool {
		return sid.IsWellKnown(windows.WinLocalSystemSid) || sid.IsWellKnown(windows.WinBuiltinAdministratorsSid) ||
			sid.String() == trustedInstallerSID || own && sid.Equals(user)
	}
}

// installTrust is trustedFor this process.
func installTrust() (winfs.Trusted, error) {
	token := windows.GetCurrentProcessToken()
	tu, err := token.GetTokenUser()
	if err != nil {
		return nil, err
	}
	var elevationType, n uint32
	if err := windows.GetTokenInformation(token, windows.TokenElevationType, (*byte)(unsafe.Pointer(&elevationType)),
		uint32(unsafe.Sizeof(elevationType)), &n); err != nil {
		return nil, err
	}
	ba, err := windows.CreateWellKnownSid(windows.WinBuiltinAdministratorsSid)
	if err != nil {
		return nil, err
	}
	admin, err := windows.Token(0).IsMember(ba) // false for the filtered token of an administrator
	if err != nil {
		return nil, err
	}
	return trustedFor(tu.User.Sid, elevationType, admin), nil
}

// servicePath is the real path of the running exe, once its place has passed the check.
func servicePath() (string, error) {
	exe, err := os.Executable()
	if err != nil {
		return "", placeRefused("", fmt.Sprintf("the path of the exe is not known: %v", err))
	}
	folders, err := knownProgramFolders()
	if err != nil {
		return "", placeRefused("", fmt.Sprintf("the 64-bit Program Files folder is not known: %v", err))
	}
	trusted, err := installTrust()
	if err != nil {
		return "", placeRefused(folders.x64, fmt.Sprintf("the account that runs this could not be examined: %v", err))
	}
	return checkPlace(exe, folders, trusted)
}

// checkPlace examines where exe lies and returns its real path, without links, short names and a substituted drive. Every
// folder is opened relative to the one above it, after that one was examined: from Program Files down nobody who is not
// trusted can exchange anything that comes later.
func checkPlace(exe string, folders programFolders, trusted winfs.Trusted) (string, error) {
	refuse := func(format string, args ...any) (string, error) {
		return "", placeRefused(folders.x64, fmt.Sprintf(format, args...))
	}
	unknown := func(path string, err error) (string, error) {
		return refuse("%q could not be examined: %v", path, err)
	}

	h, err := winfs.Open(exe, windows.FILE_READ_ATTRIBUTES, winfs.ShareAll, windows.FILE_OPEN, windows.FILE_NON_DIRECTORY_FILE) // links are followed
	if err != nil {
		return unknown(exe, err)
	}
	defer windows.CloseHandle(h)
	file, err := winfs.Stat(h)
	if err != nil {
		return unknown(exe, err)
	}
	real, err := winfs.FinalPath(h)
	if err != nil {
		return unknown(exe, err)
	}
	root, parts, ok := winfs.Split(real)
	if !ok || len(parts) == 0 || strings.HasPrefix(root, `\\`) {
		return refuse("%q is not on a local drive", real)
	}
	x64, x64Path, err := folderInfo(folders.x64)
	if err != nil {
		return unknown(folders.x64, err)
	}
	x86, _, x86Err := folderInfo(folders.x86)
	// The volume serial number and the file index are stored on the volume, so a copy of the system disk repeats them:
	// Program Files has to be on the drive of the exe too.
	x64Root, _, _ := winfs.Split(x64Path)
	sameDrive := strings.EqualFold(root, x64Root)

	var opened []windows.Handle
	defer func() {
		for _, h := range opened {
			_ = windows.CloseHandle(h)
		}
	}()
	dir, err := winfs.Open(root, winfs.ExamineAccess, winfs.ShareAll, windows.FILE_OPEN, windows.FILE_DIRECTORY_FILE)
	if err != nil {
		return unknown(root, err)
	}
	opened = append(opened, dir)
	path, parent := root, dir
	inside, below, in32 := false, 0, false // Program Files was reached; how many folders below it; the 32-bit one was reached
	for _, name := range parts[:len(parts)-1] {
		path, parent = filepath.Join(path, name), dir
		if dir, err = winfs.OpenAt(parent, name, winfs.ExamineAccess, winfs.ShareAll, windows.FILE_OPEN,
			winfs.ExamineOpts|windows.FILE_DIRECTORY_FILE); err != nil {
			return unknown(path, err)
		}
		opened = append(opened, dir)
		info, err := winfs.Stat(dir)
		if err != nil {
			return unknown(path, err)
		}
		switch {
		case inside:
			below++
		case sameDrive && info.SameFile(x64):
			inside = true
		case x86Err == nil && info.SameFile(x86):
			in32 = true
		}
		if !inside {
			continue
		}
		if f, _, err := winfs.Examine(dir, path, trusted); err != nil {
			return refuse("%v", err)
		} else if f != nil {
			return refuse("%s", findingText(f))
		}
	}
	switch {
	case !inside && in32:
		return refuse("%q lies below %q, the folder for 32-bit programs, and this is a 64-bit program", real, folders.x86)
	case !inside:
		return refuse("%q does not lie below %q", real, folders.x64)
	case below == 0:
		return refuse("%q lies directly in %q, not in a folder of its own", real, folders.x64)
	}

	// The exe itself, then everything in its folder.
	e, err := winfs.OpenAt(dir, parts[len(parts)-1], winfs.ExamineAccess, winfs.ShareAll, windows.FILE_OPEN, winfs.ExamineOpts)
	if err != nil {
		return unknown(real, err)
	}
	opened = append(opened, e)
	f, info, err := winfs.Examine(e, real, trusted)
	switch {
	case err != nil:
		return refuse("%v", err)
	case f != nil:
		return refuse("%s", findingText(f))
	case !info.SameFile(file):
		return refuse("%q was replaced during the check", real)
	}
	l, err := winfs.OpenAt(parent, parts[len(parts)-2], winfs.ExamineAccess|windows.FILE_LIST_DIRECTORY, winfs.ShareAll,
		windows.FILE_OPEN, winfs.ExamineOpts|windows.FILE_DIRECTORY_FILE)
	if err != nil {
		return unknown(path, err)
	}
	d := os.NewFile(uintptr(l), path)
	defer d.Close()
	if f, _, err = winfs.Examine(l, path, trusted); err == nil && f == nil { // this handle is the one that is listed
		f, err = winfs.ExamineTree(d, path, trusted)
	}
	if err != nil {
		return refuse("%v", err)
	}
	if f != nil {
		return refuse("%s", findingText(f))
	}
	return real, nil
}

// folderInfo identifies the folder at path and gives its real path; links are followed.
func folderInfo(path string) (winfs.Info, string, error) {
	h, err := winfs.Open(path, windows.FILE_READ_ATTRIBUTES, winfs.ShareAll, windows.FILE_OPEN, windows.FILE_DIRECTORY_FILE)
	if err != nil {
		return winfs.Info{}, "", err
	}
	defer windows.CloseHandle(h)
	info, err := winfs.Stat(h)
	if err != nil {
		return winfs.Info{}, "", err
	}
	real, err := winfs.FinalPath(h)
	return info, real, err
}

// findingText is the finding with the name of the account next to its SID.
func findingText(f *winfs.Finding) string {
	if f.Account == nil {
		return f.String()
	}
	account := f.Account.String()
	if name, domain, _, err := f.Account.LookupAccount(""); err == nil {
		if domain != "" {
			name = domain + `\` + name
		}
		account = fmt.Sprintf("%s (%s)", name, account)
	}
	return fmt.Sprintf("%q %s %s", f.Entry, f.Reason, account)
}

// placeRefused is the refusal: the reason and where the exe belongs. programFiles is "" when it is not known.
func placeRefused(programFiles, reason string) error {
	example := ""
	if programFiles != "" {
		example = fmt.Sprintf(", for example %q", filepath.Join(programFiles, brand.DisplayName, brand.ExeName))
	}
	text := fmt.Sprintf("%s. Copy the exe (a moved file keeps its old rights) into a folder of its own below the 64-bit Program Files "+
		"folder%s, and run --install-service from there. Only SYSTEM, Administrators and TrustedInstaller may own or change the exe, "+
		"its folder and everything in it", reason, example)
	return fmt.Errorf("%w: %s", errPlace, strings.ReplaceAll(text, `\\`, `\`)) // %q doubles every backslash of a path
}
