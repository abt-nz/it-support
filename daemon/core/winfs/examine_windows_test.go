// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build windows

package winfs

import (
	"errors"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"

	"github.com/abt-nz/it-support/daemon/core/internal/wintest"
	"golang.org/x/sys/windows"
)

// The accounts of these tests. other is LocalService: no examination here trusts it unless the test says so.
const (
	examineSystem = "S-1-5-18"
	examineAdmins = "S-1-5-32-544"
	examineOther  = "S-1-5-19"
)

// requireExamineElevated: giving a file to another account needs an elevated process.
func requireExamineElevated(t *testing.T) {
	t.Helper()
	if !windows.GetCurrentProcessToken().IsElevated() {
		wintest.Unavailable(t, "the test process is not elevated")
	}
}

func examineRun(t *testing.T, name string, args ...string) {
	t.Helper()
	if out, err := exec.Command(name, args...).CombinedOutput(); err != nil {
		t.Fatalf("%s %v: %v: %s", name, args, err, out)
	}
}

func examineOwner(t *testing.T, path, sid string) {
	t.Helper()
	examineRun(t, "icacls", path, "/setowner", "*"+sid)
}

// trustOnly trusts exactly these accounts.
func trustOnly(sids ...string) Trusted {
	return func(sid *windows.SID) bool {
		for _, s := range sids {
			if sid.String() == s {
				return true
			}
		}
		return false
	}
}

// examineFile writes a file that belongs to Administrators.
func examineFile(t *testing.T, path string) string {
	t.Helper()
	if err := os.WriteFile(path, []byte("x"), 0o600); err != nil {
		t.Fatal(err)
	}
	examineOwner(t, path, examineAdmins)
	return path
}

// examineDir makes a folder that belongs to Administrators.
func examineDir(t *testing.T, path string) string {
	t.Helper()
	if err := os.Mkdir(path, 0o700); err != nil {
		t.Fatal(err)
	}
	examineOwner(t, path, examineAdmins)
	return path
}

// examineRoot is a folder that only SYSTEM and Administrators may use; what is made in it inherits that.
func examineRoot(t *testing.T) string {
	t.Helper()
	requireExamineElevated(t)
	dir := examineDir(t, filepath.Join(t.TempDir(), "root"))
	wintest.SetRights(t, dir, nil, wintest.UserNone)
	return dir
}

// examineSDDL gives path the access list of sddl, protected from its parent.
func examineSDDL(t *testing.T, path, sddl string) {
	t.Helper()
	sd, err := windows.SecurityDescriptorFromString(sddl)
	if err != nil {
		t.Fatalf("%s: %v", sddl, err)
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

// examinePath opens path as Examine wants it and examines it under name.
func examinePath(t *testing.T, path, name string, trusted Trusted) (*Finding, Info) {
	t.Helper()
	h, err := Open(path, ExamineAccess, ShareAll, windows.FILE_OPEN, ExamineOpts)
	if err != nil {
		t.Fatalf("open %s: %v", path, err)
	}
	defer windows.CloseHandle(h)
	f, info, err := Examine(h, name, trusted)
	if err != nil {
		t.Fatalf("Examine %s: %v", path, err)
	}
	return f, info
}

// openTree opens the folder as ExamineTree wants it.
func openTree(t *testing.T, path string) *os.File {
	t.Helper()
	h, err := Open(path, ExamineAccess|windows.FILE_LIST_DIRECTORY, ShareAll, windows.FILE_OPEN, ExamineOpts|windows.FILE_DIRECTORY_FILE)
	if err != nil {
		t.Fatalf("open %s: %v", path, err)
	}
	d := os.NewFile(uintptr(h), path)
	t.Cleanup(func() { _ = d.Close() })
	return d
}

// wantFinding: the finding is about entry, for this reason and this account ("" = it names none).
func wantFinding(t *testing.T, f *Finding, entry, reason, account string) {
	t.Helper()
	if f == nil {
		t.Fatalf("no finding, want %q %s %s", entry, reason, account)
	}
	got := ""
	if f.Account != nil {
		got = f.Account.String()
	}
	if f.Entry != entry || f.Reason != reason || got != account {
		t.Fatalf("finding %q %q %q, want %q %q %q", f.Entry, f.Reason, got, entry, reason, account)
	}
	want := fmt.Sprintf("%q %s", entry, reason)
	if account != "" {
		want += " " + account
	}
	if s := f.String(); s != want {
		t.Errorf("String() = %q, want %q", s, want)
	}
}

func TestWindowsExamineAsksTheCaller(t *testing.T) {
	path := examineFile(t, filepath.Join(examineRoot(t), "f"))
	examineOwner(t, path, examineOther)

	f, info := examinePath(t, path, "the entry", trustOnly(examineSystem, examineAdmins, examineOther))
	if f != nil {
		t.Fatalf("the owner is trusted by this caller: %s", f)
	}
	if info.IsDir() || info.Links != 1 {
		t.Errorf("info %+v, want a file with one name", info)
	}
	f, _ = examinePath(t, path, "the entry", trustOnly(examineSystem, examineAdmins))
	wantFinding(t, f, "the entry", "is owned by", examineOther)
	// The accounts of the access list are asked about too: Administrators is not trusted by this caller.
	f, _ = examinePath(t, path, "the entry", trustOnly(examineSystem, examineOther))
	wantFinding(t, f, "the entry", "may be changed by", examineAdmins)
}

func TestWindowsExamineRights(t *testing.T) {
	path := examineFile(t, filepath.Join(examineRoot(t), "f"))
	const base = "(A;;FA;;;SY)(A;;FA;;;BA)"
	trusted := trustOnly(examineSystem, examineAdmins)
	changed := func(name, mask string) struct{ name, sddl, reason, account string } {
		return struct{ name, sddl, reason, account string }{name, "D:P" + base + "(A;;" + mask + ";;;LS)", "may be changed by", examineOther}
	}
	for _, tc := range []struct{ name, sddl, reason, account string }{
		changed("write data", "0x2"),
		changed("append data", "0x4"),
		changed("write extended attributes", "0x10"),
		changed("delete child", "0x40"),
		changed("write attributes", "0x100"),
		changed("delete", "0x10000"),
		changed("write the access list", "0x40000"),
		changed("write the owner", "0x80000"),
		{"every right to read", "D:P" + base + "(A;;0x1200a9;;;LS)", "", ""},
		{"a denial", "D:P(D;;FA;;;LS)" + base, "", ""},
		{"a conditional denial", "D:P(XD;;FA;;;LS;(Member_of {SID(BA)}))" + base, "", ""},
		{"a conditional entry", "D:P" + base + "(XA;;FA;;;LS;(Member_of {SID(BA)}))",
			"has an access entry of type 9 with a right to change it", ""},
	} {
		t.Run(tc.name, func(t *testing.T) {
			examineSDDL(t, path, tc.sddl)
			sd, err := windows.GetNamedSecurityInfo(path, windows.SE_FILE_OBJECT, windows.DACL_SECURITY_INFORMATION)
			if err != nil {
				t.Fatal(err)
			}
			if s := sd.String(); strings.Count(s, "(A;") < 2 || (strings.Contains(tc.sddl, ";;;LS") && !strings.Contains(s, ";;;LS")) ||
				(strings.Contains(tc.sddl, "(X") && !strings.Contains(s, "(X")) {
				t.Fatalf("setup: %s, set %s", s, tc.sddl)
			}
			f, _ := examinePath(t, path, "f", trusted)
			if tc.reason == "" {
				if f != nil {
					t.Fatalf("%s: %s, want no finding", tc.sddl, f)
				}
				return
			}
			wantFinding(t, f, "f", tc.reason, tc.account)
		})
	}
	t.Run("no access list", func(t *testing.T) {
		if err := windows.SetNamedSecurityInfo(path, windows.SE_FILE_OBJECT,
			windows.DACL_SECURITY_INFORMATION|windows.PROTECTED_DACL_SECURITY_INFORMATION, nil, nil, nil, nil); err != nil {
			t.Fatal(err)
		}
		f, _ := examinePath(t, path, "f", trusted)
		wantFinding(t, f, "f", "has no access list: everyone may change it", "")
	})
}

// An entry that is only inherited by what is made later gives nothing on the folder that has it.
func TestWindowsExamineInheritOnlyEntry(t *testing.T) {
	dir := examineDir(t, filepath.Join(examineRoot(t), "d"))
	trusted := trustOnly(examineSystem, examineAdmins)
	const base = "D:P(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)"
	examineSDDL(t, dir, base+"(A;OICIIO;FA;;;LS)(A;OICIIO;GA;;;CO)")
	sd, err := windows.GetNamedSecurityInfo(dir, windows.SE_FILE_OBJECT, windows.DACL_SECURITY_INFORMATION)
	if err != nil {
		t.Fatal(err)
	}
	if s := sd.String(); !strings.Contains(s, "(A;OICIIO;FA;;;LS)") {
		t.Fatalf("setup: %s", s)
	}
	if f, _ := examinePath(t, dir, "d", trusted); f != nil {
		t.Fatalf("an inherit-only entry: %s", f)
	}
	examineSDDL(t, dir, base+"(A;OICI;FA;;;LS)")
	f, _ := examinePath(t, dir, "d", trusted)
	wantFinding(t, f, "d", "may be changed by", examineOther)
}

func TestWindowsExamineTreeFindsNested(t *testing.T) {
	trusted := trustOnly(examineSystem, examineAdmins)
	for _, tc := range []struct {
		name    string
		spoil   func(t *testing.T, root, outside string)
		entry   string // below the folder
		reason  string
		account string
	}{
		{"a file of another account", func(t *testing.T, root, _ string) { examineOwner(t, filepath.Join(root, "a", "b", "f"), examineOther) },
			`a\b\f`, "is owned by", examineOther},
		{"a folder of another account", func(t *testing.T, root, _ string) { examineOwner(t, filepath.Join(root, "a", "b"), examineOther) },
			`a\b`, "is owned by", examineOther},
		{"a folder that another account may change", func(t *testing.T, root, _ string) {
			examineRun(t, "icacls", filepath.Join(root, "a", "b"), "/grant", "*"+examineOther+":(WD)")
		}, `a\b`, "may be changed by", examineOther},
		{"a junction", func(t *testing.T, root, outside string) {
			wintest.Junction(t, filepath.Join(root, "a", "b", "j"), outside)
		},
			`a\b\j`, "is a link", ""},
		{"a hard link", func(t *testing.T, root, outside string) {
			if err := os.Link(filepath.Join(outside, "kept"), filepath.Join(root, "a", "b", "h")); err != nil {
				t.Fatal(err)
			}
		}, `a\b\h`, "is a hard link", ""},
	} {
		t.Run(tc.name, func(t *testing.T) {
			base := examineRoot(t)
			outside := examineDir(t, filepath.Join(base, "outside"))
			examineFile(t, filepath.Join(outside, "kept"))
			root := examineDir(t, filepath.Join(base, "tree"))
			examineDir(t, filepath.Join(root, "a"))
			examineDir(t, filepath.Join(root, "a", "b"))
			examineFile(t, filepath.Join(root, "a", "b", "f"))
			tc.spoil(t, root, outside)
			f, err := ExamineTree(openTree(t, root), "label", trusted)
			if err != nil {
				t.Fatal(err)
			}
			wantFinding(t, f, filepath.Join("label", tc.entry), tc.reason, tc.account)
		})
	}
}

func TestWindowsExamineTreeOfACleanFolder(t *testing.T) {
	trusted := trustOnly(examineSystem, examineAdmins)
	root := examineDir(t, filepath.Join(examineRoot(t), "tree"))
	examineDir(t, filepath.Join(root, "a"))
	examineFile(t, filepath.Join(root, "a", "f"))
	examineFile(t, filepath.Join(root, "f"))
	// The folder itself is not examined: that is the caller's part.
	examineOwner(t, root, examineOther)
	examineRun(t, "icacls", root, "/grant", "*"+examineOther+":(WD)")
	d := openTree(t, root)
	for range 2 { // the same handle is listed from the start again
		if f, err := ExamineTree(d, "tree", trusted); err != nil || f != nil {
			t.Fatalf("a clean folder: %s %v", f, err)
		}
	}
	added := examineFile(t, filepath.Join(root, "added"))
	examineOwner(t, added, examineOther)
	f, err := ExamineTree(d, "tree", trusted)
	if err != nil {
		t.Fatal(err)
	}
	wantFinding(t, f, `tree\added`, "is owned by", examineOther)
}

// Rights that cannot be read are an error, never an acceptance.
func TestWindowsExamineTreeUnreadableEntry(t *testing.T) {
	root := examineDir(t, filepath.Join(examineRoot(t), "tree"))
	f := examineFile(t, filepath.Join(root, "f"))
	// Owned by SYSTEM, and Administrators may read and synchronize but not read the access list.
	examineOwner(t, f, examineSystem)
	examineSDDL(t, f, "D:P(A;;FA;;;SY)(A;;0x100081;;;BA)")
	finding, err := ExamineTree(openTree(t, root), "tree", trustOnly(examineSystem, examineAdmins))
	if !errors.Is(err, windows.ERROR_ACCESS_DENIED) || finding != nil {
		t.Fatalf("finding %s, err %v, want access denied", finding, err)
	}
	if want := fmt.Sprintf("open %q: ", `tree\f`); !strings.Contains(err.Error(), want) {
		t.Errorf("err %q, want %q in it", err, want)
	}
}

func TestWindowsFindingText(t *testing.T) {
	sid, err := windows.StringToSid(examineOther)
	if err != nil {
		t.Fatal(err)
	}
	for _, tc := range []struct {
		f    *Finding
		want string
	}{
		{nil, ""},
		{&Finding{Entry: `C:\x`, Reason: "is a link"}, `"C:\\x" is a link`},
		{&Finding{Entry: "x", Reason: "is owned by", Account: sid}, `"x" is owned by S-1-5-19`},
	} {
		if got := tc.f.String(); got != tc.want {
			t.Errorf("String() = %q, want %q", got, tc.want)
		}
	}
}
