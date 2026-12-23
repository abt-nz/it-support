// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build windows

package link

import (
	"bytes"
	"crypto/ed25519"
	"os"
	"testing"
	"unsafe"

	"golang.org/x/sys/windows"
)

func sealForMachine(t *testing.T, plain []byte) []byte {
	t.Helper()
	var out windows.DataBlob
	if err := windows.CryptProtectData(blobOf(plain), nil, blobOf(dpapiEntropy), 0, nil,
		windows.CRYPTPROTECT_UI_FORBIDDEN|windows.CRYPTPROTECT_LOCAL_MACHINE, &out); err != nil {
		t.Fatal(err)
	}
	defer windows.LocalFree(windows.Handle(unsafe.Pointer(out.Data)))
	return blobBytes(&out)
}

func TestWindowsSealedBlobIsAccepted(t *testing.T) {
	plain := []byte("sample plain text")
	sealed, err := seal(plain)
	if err != nil {
		t.Fatal(err)
	}
	// The layout that the scope is read from is the one Windows writes.
	if len(sealed) < 44 || !bytes.Equal(sealed[:20], dpapiHeader(0)[:20]) {
		t.Fatalf("unexpected blob layout: % x", sealed[:min(len(sealed), 44)])
	}
	if machineScopeBlob(sealed) {
		t.Fatal("a blob of this account is taken for a machine-scope one")
	}
	if got, err := unseal(sealed); err != nil || !bytes.Equal(got, plain) {
		t.Fatalf("unseal: %q %v", got, err)
	}
}

func TestWindowsMachineScopeBlobIsRefused(t *testing.T) {
	sealed := sealForMachine(t, []byte("sample plain text"))
	if !machineScopeBlob(sealed) {
		t.Fatalf("not recognised: % x", sealed[:min(len(sealed), 44)])
	}
	if got, err := unseal(sealed); err == nil {
		t.Fatalf("opened: %q", got)
	}
}

func TestWindowsMachineScopeDeviceKeyIsReplaced(t *testing.T) {
	s := &store{dir: t.TempDir()}
	seed := bytes.Repeat([]byte{7}, ed25519.SeedSize)
	if err := os.WriteFile(s.path(deviceKeyFile), sealForMachine(t, seed), 0o600); err != nil {
		t.Fatal(err)
	}
	priv, regenerated, err := s.loadOrCreateDeviceKey()
	if err != nil {
		t.Fatal(err)
	}
	if !regenerated || bytes.Equal(priv.Seed(), seed) {
		t.Fatalf("the key was taken over (regenerated %v)", regenerated)
	}
	again, regenerated, err := s.loadOrCreateDeviceKey()
	if err != nil || regenerated || !again.Equal(priv) {
		t.Fatalf("the new key is not kept: %v %v", regenerated, err)
	}
}

func TestWindowsMachineScopeInstallKeyIsRefused(t *testing.T) {
	s := &store{dir: t.TempDir()}
	const key = "sample-install-key-1"
	if err := os.WriteFile(s.path(installKeyFile), sealForMachine(t, []byte(key)), 0o600); err != nil {
		t.Fatal(err)
	}
	if got := s.installKey(); got != "" {
		t.Fatalf("install key %q, want none", got)
	}
	// Given again, it is stored in this account's scope.
	if changed, err := s.putInstallKey(key); err != nil || !changed || s.installKey() != key {
		t.Fatalf("put: %v %v", changed, err)
	}
}
