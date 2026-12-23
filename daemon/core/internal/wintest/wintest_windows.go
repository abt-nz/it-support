// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build windows

package wintest

import (
	"os"
	"os/exec"
	"runtime"
	"testing"
	"unsafe"

	"golang.org/x/sys/windows"
)

// The environment the tests read. With EnvRequire=1 a missing precondition fails the test instead of skipping it.
const (
	EnvUser     = "IT_SUPPORT_TEST_USER"
	EnvPassword = "IT_SUPPORT_TEST_PASSWORD"
	EnvRequire  = "IT_SUPPORT_TEST_REQUIRE_WINDOWS"
)

var procLogonUser = windows.NewLazySystemDLL("advapi32.dll").NewProc("LogonUserW")

// Unavailable ends a test whose precondition is missing.
func Unavailable(t testing.TB, format string, args ...any) {
	t.Helper()
	if os.Getenv(EnvRequire) == "1" {
		t.Fatalf(format, args...)
	}
	t.Skipf(format, args...)
}

// User is the signed-on local test account.
type User struct {
	SID     *windows.SID
	primary windows.Token
}

// Logon signs the test account on; the test needs no rights of its own for the returned SID and tokens.
func Logon(t testing.TB) *User {
	t.Helper()
	name, password := os.Getenv(EnvUser), os.Getenv(EnvPassword)
	if name == "" || password == "" {
		Unavailable(t, "no test account: set %s and %s", EnvUser, EnvPassword)
	}
	n, err := windows.UTF16PtrFromString(name)
	if err != nil {
		t.Fatal(err)
	}
	p, err := windows.UTF16PtrFromString(password)
	if err != nil {
		t.Fatal("bad test password")
	}
	dot, _ := windows.UTF16PtrFromString(".")
	const logonInteractive, providerDefault = 2, 0
	u := &User{}
	r, _, err := procLogonUser.Call(uintptr(unsafe.Pointer(n)), uintptr(unsafe.Pointer(dot)), uintptr(unsafe.Pointer(p)),
		logonInteractive, providerDefault, uintptr(unsafe.Pointer(&u.primary)))
	if r == 0 {
		t.Fatalf("LogonUserW: %v", err)
	}
	t.Cleanup(func() { _ = u.primary.Close() })
	tu, err := u.primary.GetTokenUser()
	if err != nil {
		t.Fatal(err)
	}
	if u.SID, err = tu.User.Sid.Copy(); err != nil {
		t.Fatal(err)
	}
	return u
}

// Token is a new impersonation token of the account; the caller closes it.
func (u *User) Token() (windows.Token, error) {
	var imp windows.Token
	err := windows.DuplicateTokenEx(u.primary, windows.TOKEN_QUERY|windows.TOKEN_IMPERSONATE|windows.TOKEN_DUPLICATE, nil,
		windows.SecurityImpersonation, windows.TokenImpersonation, &imp)
	return imp, err
}

// Do runs fn with the account's rights on a thread of its own. It does not use the code under test.
func (u *User) Do(t testing.TB, fn func() error) error {
	t.Helper()
	tok, err := u.Token()
	if err != nil {
		t.Fatal(err)
	}
	defer tok.Close()
	var setErr, revErr, fnErr error
	done := make(chan struct{})
	go func() {
		defer close(done)
		runtime.LockOSThread()
		if setErr = windows.SetThreadToken(nil, tok); setErr != nil {
			runtime.UnlockOSThread()
			return
		}
		fnErr = fn()
		// A thread that keeps the token stays locked and ends with the goroutine.
		if revErr = windows.RevertToSelf(); revErr == nil {
			runtime.UnlockOSThread()
		}
	}()
	<-done
	if setErr != nil || revErr != nil {
		t.Fatalf("impersonation: %v %v", setErr, revErr)
	}
	return fnErr
}

// What Folder lets the account do, as an access mask in SDDL ("" = nothing).
const (
	UserNone   = ""
	UserRead   = "0x1200a9" // read and traverse
	UserModify = "0x1301bf"
)

// SetRights gives path protected rights: SYSTEM and Administrators full, the account what rights says. Both are
// inherited by what is inside.
func SetRights(t testing.TB, path string, u *User, rights string) {
	t.Helper()
	sddl := "D:P(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)"
	if rights != UserNone {
		sddl += "(A;OICI;" + rights + ";;;" + u.SID.String() + ")"
	}
	sd, err := windows.SecurityDescriptorFromString(sddl)
	if err != nil {
		t.Fatal(err)
	}
	dacl, _, err := sd.DACL()
	if err != nil {
		t.Fatal(err)
	}
	if err := windows.SetNamedSecurityInfo(path, windows.SE_FILE_OBJECT,
		windows.DACL_SECURITY_INFORMATION|windows.PROTECTED_DACL_SECURITY_INFORMATION, nil, nil, dacl, nil); err != nil {
		t.Fatalf("rights of %s: %v", path, err)
	}
}

// Root is a new folder directly on the system drive (no short names in its path, unlike TEMP) that the account may
// read. It is removed after the test.
func Root(t testing.TB, u *User) string {
	t.Helper()
	dir, err := os.MkdirTemp(os.Getenv("SystemDrive")+`\`, "its-test-")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() {
		if err := os.RemoveAll(dir); err != nil {
			t.Logf("cleanup: %v", err)
		}
	})
	SetRights(t, dir, u, UserRead)
	return dir
}

// Folder makes path (its parent exists) with the rights of SetRights and returns it.
func Folder(t testing.TB, path string, u *User, rights string) string {
	t.Helper()
	if err := os.Mkdir(path, 0o700); err != nil {
		t.Fatal(err)
	}
	SetRights(t, path, u, rights)
	return path
}

// Junction makes link a junction to the folder target.
func Junction(t testing.TB, link, target string) {
	t.Helper()
	if out, err := exec.Command("cmd", "/c", "mklink", "/J", link, target).CombinedOutput(); err != nil {
		t.Fatalf("mklink /J: %v: %s", err, out)
	}
}

// OwnerOf is the owner of the file or folder at path, as a SID string.
func OwnerOf(t testing.TB, path string) string {
	t.Helper()
	sd, err := windows.GetNamedSecurityInfo(path, windows.SE_FILE_OBJECT, windows.OWNER_SECURITY_INFORMATION)
	if err != nil {
		t.Fatalf("owner of %s: %v", path, err)
	}
	o, _, err := sd.Owner()
	if err != nil {
		t.Fatal(err)
	}
	return o.String()
}

// ShortName is the 8.3 form of the folder path, which differs from it. One is set when the volume made none.
func ShortName(t testing.TB, path string) string {
	t.Helper()
	get := func() string {
		p, err := windows.UTF16PtrFromString(path)
		if err != nil {
			t.Fatal(err)
		}
		buf := make([]uint16, 1024)
		n, err := windows.GetShortPathName(p, &buf[0], uint32(len(buf)))
		if err != nil || int(n) >= len(buf) {
			t.Fatalf("GetShortPathName(%s): %v", path, err)
		}
		return windows.UTF16ToString(buf[:n])
	}
	s := get()
	if s != path {
		return s
	}
	out, err := exec.Command("fsutil", "file", "setshortname", path, "ITSHRT~1").CombinedOutput()
	if s = get(); s == path {
		Unavailable(t, "no 8.3 name for %s: %v: %s", path, err, out)
	}
	return s
}
