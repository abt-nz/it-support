// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build windows

package link

import (
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"unsafe"

	"golang.org/x/sys/windows"
	"golang.org/x/sys/windows/registry"

	"github.com/abt-nz/it-support/daemon/brand"
)

// DPAPI sealing of the device key.
// The blob is sealed in the CALLING ACCOUNT's scope (no CRYPTPROTECT_LOCAL_MACHINE). The
// service runs as LocalSystem, so only SYSTEM can open it; a machine-scope blob could be opened by any
// local user who manages to read the file. The protected DACL on the state dir is the second layer.
//
// dpapiEntropy is part of the on-disk format, NOT a brand value: it must never change, or every device key sealed by an
// installed daemon (whatever its brand) becomes unreadable and the PC loses its identity.
var dpapiEntropy = []byte("abt-support-daemon-v1")

func blobOf(b []byte) *windows.DataBlob {
	if len(b) == 0 {
		return &windows.DataBlob{}
	}
	return &windows.DataBlob{Size: uint32(len(b)), Data: &b[0]}
}

func blobBytes(b *windows.DataBlob) []byte {
	if b.Size == 0 || b.Data == nil {
		return nil
	}
	return append([]byte(nil), unsafe.Slice(b.Data, b.Size)...)
}

func seal(plain []byte) ([]byte, error) {
	var out windows.DataBlob
	if err := windows.CryptProtectData(blobOf(plain), nil, blobOf(dpapiEntropy), 0, nil, windows.CRYPTPROTECT_UI_FORBIDDEN, &out); err != nil {
		return nil, fmt.Errorf("CryptProtectData: %w", err)
	}
	defer windows.LocalFree(windows.Handle(unsafe.Pointer(out.Data)))
	return blobBytes(&out), nil
}

// unseal opens a blob that was sealed in the calling account's own scope; a machine-scope blob is refused.
func unseal(sealed []byte) ([]byte, error) {
	if machineScopeBlob(sealed) {
		return nil, errors.New("the blob is sealed for the whole machine, not for this account")
	}
	var out windows.DataBlob
	if err := windows.CryptUnprotectData(blobOf(sealed), nil, blobOf(dpapiEntropy), 0, nil, windows.CRYPTPROTECT_UI_FORBIDDEN, &out); err != nil {
		return nil, fmt.Errorf("CryptUnprotectData: %w", err)
	}
	defer windows.LocalFree(windows.Handle(unsafe.Pointer(out.Data)))
	return blobBytes(&out), nil
}

// renameDurable replaces newPath with oldPath and returns only once the move is on disk
// (MOVEFILE_WRITE_THROUGH, which os.Rename does not set).
func renameDurable(oldPath, newPath string) error {
	from, err := windows.UTF16PtrFromString(oldPath)
	if err != nil {
		return err
	}
	to, err := windows.UTF16PtrFromString(newPath)
	if err != nil {
		return err
	}
	if err := windows.MoveFileEx(from, to, windows.MOVEFILE_REPLACE_EXISTING|windows.MOVEFILE_WRITE_THROUGH); err != nil {
		return &os.LinkError{Op: "rename", Old: oldPath, New: newPath, Err: err}
	}
	return nil
}

// DefaultStateDir is %ProgramData%\<brand state dir> (the MSI leaves it on uninstall so a reinstall keeps the
// pc_id; contract choice E).
func DefaultStateDir() string {
	base := os.Getenv("ProgramData")
	if base == "" {
		base = `C:\ProgramData`
	}
	return filepath.Join(base, brand.StateDirName)
}

// msiRegistryPath holds EnrollUrl and EnrollKey, written by the MSI (§F): SOFTWARE\<Manufacturer>\<RegistryProduct or DisplayName> (brand.RegistryKey()).
var msiRegistryPath = brand.RegistryKey()

// ReadMSIRegistry returns the EnrollUrl and EnrollKey values the MSI wrote. A missing key or value is
// "" with no error (the EnrollKey value is deleted once the install key is sealed).
func ReadMSIRegistry() (enrollURL, installKey string, err error) {
	k, err := registry.OpenKey(registry.LOCAL_MACHINE, msiRegistryPath, registry.QUERY_VALUE|registry.WOW64_64KEY)
	if err != nil {
		if errors.Is(err, registry.ErrNotExist) {
			return "", "", nil
		}
		return "", "", fmt.Errorf("link: open HKLM\\%s: %w", msiRegistryPath, err)
	}
	defer k.Close()
	enrollURL, _, uerr := k.GetStringValue("EnrollUrl")
	if uerr != nil && !errors.Is(uerr, registry.ErrNotExist) {
		return "", "", fmt.Errorf("link: read EnrollUrl: %w", uerr)
	}
	installKey, _, kerr := k.GetStringValue("EnrollKey")
	if kerr != nil && !errors.Is(kerr, registry.ErrNotExist) {
		return "", "", fmt.Errorf("link: read EnrollKey: %w", kerr)
	}
	return enrollURL, installKey, nil
}

// ClearMSIInstallKey deletes the EnrollKey registry value after the key was sealed into the state dir.
// EnrollUrl stays (the MSI owns it). A value that is already gone is not an error.
func ClearMSIInstallKey() error {
	k, err := registry.OpenKey(registry.LOCAL_MACHINE, msiRegistryPath, registry.SET_VALUE|registry.WOW64_64KEY)
	if err != nil {
		if errors.Is(err, registry.ErrNotExist) {
			return nil
		}
		return err
	}
	defer k.Close()
	if err := k.DeleteValue("EnrollKey"); err != nil && !errors.Is(err, registry.ErrNotExist) {
		return err
	}
	return nil
}
