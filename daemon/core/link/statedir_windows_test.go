// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build windows

package link

import (
	"context"
	"errors"
	"fmt"
	"io/fs"
	"maps"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"golang.org/x/sys/windows"
)

// otherSID is an account that is neither SYSTEM, Administrators nor the user of the test (LocalService).
const otherSID = "*S-1-5-19"

// requireWindowsElevated: giving a file to another account needs an elevated process.
func requireWindowsElevated(t *testing.T) {
	t.Helper()
	if windows.GetCurrentProcessToken().IsElevated() {
		return
	}
	if os.Getenv("IT_SUPPORT_TEST_REQUIRE_WINDOWS") == "1" {
		t.Fatal("the test process is not elevated")
	}
	t.Skip("needs an elevated process")
}

func winCmd(t *testing.T, name string, args ...string) {
	t.Helper()
	if out, err := exec.Command(name, args...).CombinedOutput(); err != nil {
		t.Fatalf("%s %v: %v: %s", name, args, err, out)
	}
}

func giveAway(t *testing.T, path string) {
	t.Helper()
	winCmd(t, "icacls", path, "/setowner", otherSID)
}

func junction(t *testing.T, at, target string) {
	t.Helper()
	winCmd(t, "cmd", "/c", "mklink", "/J", at, target)
}

func writeTestFile(t *testing.T, path, content string) {
	t.Helper()
	if err := os.MkdirAll(filepath.Dir(path), 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(path, []byte(content), 0o600); err != nil {
		t.Fatal(err)
	}
}

func wantContent(t *testing.T, path, content string) {
	t.Helper()
	if b, err := os.ReadFile(path); err != nil || string(b) != content {
		t.Errorf("%s: %q %v, want %q", path, b, err, content)
	}
}

// sddl returns the owner and the access list of path as SDDL.
func sddl(t *testing.T, path string) string {
	t.Helper()
	sd, err := windows.GetNamedSecurityInfo(path, windows.SE_FILE_OBJECT,
		windows.OWNER_SECURITY_INFORMATION|windows.DACL_SECURITY_INFORMATION)
	if err != nil {
		t.Fatalf("security of %s: %v", path, err)
	}
	return sd.String()
}

// wantSystemAndAdmins: the access list of path has exactly the two entries, inherited or its own.
func wantSystemAndAdmins(t *testing.T, path string, inherited bool) {
	t.Helper()
	s := sddl(t, path)
	_, dacl, ok := strings.Cut(s, "D:")
	flags, aces, _ := strings.Cut(dacl, "(")
	sy, ba := "(A;OICI;FA;;;SY)", "(A;OICI;FA;;;BA)"
	if inherited {
		info, err := os.Stat(path)
		if err != nil {
			t.Fatal(err)
		}
		if info.IsDir() {
			sy, ba = "(A;OICIID;FA;;;SY)", "(A;OICIID;FA;;;BA)"
		} else {
			sy, ba = "(A;ID;FA;;;SY)", "(A;ID;FA;;;BA)"
		}
	}
	all := "(" + aces
	if !ok || strings.Count(all, "(") != 2 || !strings.Contains(all, sy) || !strings.Contains(all, ba) {
		t.Errorf("%s: %s, want exactly %s %s", path, s, sy, ba)
	}
	if !inherited && !strings.HasPrefix(flags, "P") {
		t.Errorf("%s: %s, the access list is not protected", path, s)
	}
}

func newStateDir(t *testing.T) string {
	t.Helper()
	dir := filepath.Join(t.TempDir(), "state")
	if _, err := PrepareStateDir(dir); err != nil {
		t.Fatal(err)
	}
	return dir
}

func asideOf(t *testing.T, dir string) []string {
	t.Helper()
	m, err := filepath.Glob(dir + ".untrusted-*")
	if err != nil {
		t.Fatal(err)
	}
	return m
}

// wantReplaced prepares dir and requires that what was there is renamed and an empty directory took its place.
// It returns the new name of the old one.
func wantReplaced(t *testing.T, dir string) string {
	t.Helper()
	res, err := PrepareStateDir(dir)
	if err != nil {
		t.Fatalf("PrepareStateDir: %v", err)
	}
	aside := asideOf(t, dir)
	if len(res.MovedTo) != 1 || len(aside) != 1 || filepath.Base(res.MovedTo[0]) != filepath.Base(aside[0]) || res.Reason == "" {
		t.Fatalf("result %+v, renamed %v", res, aside)
	}
	fi, err := os.Lstat(dir)
	if err != nil || !fi.IsDir() {
		t.Fatalf("new directory: %v %v", fi, err)
	}
	if entries, err := os.ReadDir(dir); err != nil || len(entries) != 0 {
		t.Fatalf("new directory is not empty: %v %v", entries, err)
	}
	wantSystemAndAdmins(t, dir, false)
	return aside[0]
}

func wantAccepted(t *testing.T, dir string) {
	t.Helper()
	res, err := PrepareStateDir(dir)
	if err != nil || len(res.MovedTo) != 0 {
		t.Fatalf("PrepareStateDir: %+v %v", res, err)
	}
	if aside := asideOf(t, dir); len(aside) != 0 {
		t.Fatalf("renamed: %v", aside)
	}
}

func TestWindowsStateDirOwnerAndRights(t *testing.T) {
	requireWindowsElevated(t)
	dir := newStateDir(t)
	if s := sddl(t, dir); !strings.HasPrefix(s, "O:BAD:") {
		t.Errorf("owner: %s, want Administrators", s)
	}
	wantSystemAndAdmins(t, dir, false)
	f := filepath.Join(dir, "new")
	writeTestFile(t, f, "x")
	wantSystemAndAdmins(t, f, true)
}

func TestWindowsStateDirIsIdempotent(t *testing.T) {
	requireWindowsElevated(t)
	dir := newStateDir(t)
	writeTestFile(t, filepath.Join(dir, "link.json"), "{}")
	writeTestFile(t, filepath.Join(dir, "sub", "f"), "y")
	wantAccepted(t, dir)
	wantAccepted(t, dir)
	if err := EnsureStateDir(dir); err != nil {
		t.Fatal(err)
	}
	wantContent(t, filepath.Join(dir, "link.json"), "{}")
	wantContent(t, filepath.Join(dir, "sub", "f"), "y")
}

func TestWindowsStateDirForeignOwnerIsReplaced(t *testing.T) {
	requireWindowsElevated(t)
	dir := newStateDir(t)
	writeTestFile(t, filepath.Join(dir, "link.json"), "old")
	giveAway(t, dir)
	if err := EnsureStateDir(dir); !errors.Is(err, ErrStateDir) {
		t.Fatalf("EnsureStateDir: %v, want ErrStateDir", err)
	}
	if aside := asideOf(t, dir); len(aside) != 0 {
		t.Fatalf("EnsureStateDir renamed: %v", aside)
	}
	old := wantReplaced(t, dir)
	wantContent(t, filepath.Join(old, "link.json"), "old")
}

func TestWindowsStateDirForeignFileIsReplaced(t *testing.T) {
	requireWindowsElevated(t)
	dir := newStateDir(t)
	f := filepath.Join(dir, "link.json")
	writeTestFile(t, f, "old")
	giveAway(t, f)
	old := wantReplaced(t, dir)
	wantContent(t, filepath.Join(old, "link.json"), "old")
}

func TestWindowsStateDirForeignNestedFileIsReplaced(t *testing.T) {
	requireWindowsElevated(t)
	dir := newStateDir(t)
	f := filepath.Join(dir, "a", "b", "f")
	writeTestFile(t, f, "old")
	giveAway(t, f)
	old := wantReplaced(t, dir)
	wantContent(t, filepath.Join(old, "a", "b", "f"), "old")
}

func TestWindowsStateDirJunctionIsReplaced(t *testing.T) {
	requireWindowsElevated(t)
	for _, tc := range []struct{ name, at string }{{"itself", ""}, {"inside", "sub"}} {
		t.Run(tc.name, func(t *testing.T) {
			target := filepath.Join(t.TempDir(), "target")
			writeTestFile(t, filepath.Join(target, "f"), "kept")
			before, beforeFile := sddl(t, target), sddl(t, filepath.Join(target, "f"))
			var dir string
			if tc.at == "" {
				dir = filepath.Join(t.TempDir(), "state")
				junction(t, dir, target)
			} else {
				dir = newStateDir(t)
				junction(t, filepath.Join(dir, tc.at), target)
			}
			wantReplaced(t, dir)
			if after := sddl(t, target); after != before {
				t.Errorf("rights of the target changed: %s -> %s", before, after)
			}
			if after := sddl(t, filepath.Join(target, "f")); after != beforeFile {
				t.Errorf("rights of the file in the target changed: %s -> %s", beforeFile, after)
			}
			wantContent(t, filepath.Join(target, "f"), "kept")
			if entries, err := os.ReadDir(target); err != nil || len(entries) != 1 {
				t.Errorf("target content: %v %v", entries, err)
			}
		})
	}
}

func TestWindowsStateDirHardLinkIsReplaced(t *testing.T) {
	requireWindowsElevated(t)
	outside := filepath.Join(t.TempDir(), "outside")
	writeTestFile(t, outside, "kept")
	before := sddl(t, outside)
	dir := newStateDir(t)
	if err := os.Link(outside, filepath.Join(dir, "daemon.log")); err != nil {
		t.Fatal(err)
	}
	wantReplaced(t, dir)
	if after := sddl(t, outside); after != before {
		t.Errorf("rights of the other name changed: %s -> %s", before, after)
	}
	wantContent(t, outside, "kept")
}

func TestWindowsStateDirOpenFileBelowStops(t *testing.T) {
	requireWindowsElevated(t)
	dir := newStateDir(t)
	foreign, held := filepath.Join(dir, "foreign"), filepath.Join(dir, "sub", "held")
	writeTestFile(t, foreign, "a")
	writeTestFile(t, held, "b")
	giveAway(t, foreign)
	h, err := os.Open(held)
	if err != nil {
		t.Fatal(err)
	}
	defer h.Close()
	res, err := PrepareStateDir(dir)
	if !errors.Is(err, ErrStateDir) {
		t.Fatalf("err %v, want ErrStateDir", err)
	}
	if len(res.MovedTo) != 0 || len(asideOf(t, dir)) != 0 {
		t.Fatalf("renamed: %v", res.MovedTo)
	}
	wantContent(t, foreign, "a")
	wantContent(t, held, "b")
}

func TestWindowsStateDirRightsAreRestored(t *testing.T) {
	requireWindowsElevated(t)
	dir := newStateDir(t)
	f, sub := filepath.Join(dir, "sub", "f"), filepath.Join(dir, "sub")
	writeTestFile(t, f, "x")
	winCmd(t, "icacls", dir, "/grant", otherSID+":(OI)(CI)R")
	for _, p := range []string{dir, sub, f} {
		if s := sddl(t, p); !strings.Contains(s, ";;;LS)") {
			t.Fatalf("setup: %s has no extra entry: %s", p, s)
		}
	}
	wantAccepted(t, dir)
	wantSystemAndAdmins(t, dir, false)
	wantSystemAndAdmins(t, sub, true)
	wantSystemAndAdmins(t, f, true)
}

// wantChangeRightIsFound: the entry belongs to Administrators, and the right of another account to change it is enough.
func wantChangeRightIsFound(t *testing.T, dir, entry string) {
	t.Helper()
	winCmd(t, "icacls", entry, "/setowner", "*S-1-5-32-544")
	if s := sddl(t, entry); !strings.HasPrefix(s, "O:BA") || !strings.Contains(s, ";;;LS)") {
		t.Fatalf("setup: %s: %s, want owner Administrators and an entry of the other account", entry, s)
	}
	rel, err := filepath.Rel(dir, entry)
	if err != nil {
		t.Fatal(err)
	}
	before := sddl(t, entry)
	if err := EnsureStateDir(dir); !errors.Is(err, ErrStateDir) {
		t.Fatalf("EnsureStateDir: %v, want ErrStateDir", err)
	}
	old := wantReplaced(t, dir)
	if after := sddl(t, filepath.Join(old, rel)); !strings.Contains(after, ";;;LS)") {
		t.Errorf("the rights of the renamed entry were changed: %s -> %s", before, after)
	}
}

func TestWindowsStateDirChangeRightOnDirectoryIsReplaced(t *testing.T) {
	requireWindowsElevated(t)
	for _, right := range []string{"F", "M", "W", "(WD)", "(AD)", "(WA)", "(WEA)", "(DC)", "(DE)", "(WDAC)", "(WO)"} {
		t.Run(right, func(t *testing.T) {
			dir := newStateDir(t)
			winCmd(t, "icacls", dir, "/grant", otherSID+":"+right)
			wantChangeRightIsFound(t, dir, dir)
		})
	}
}

func TestWindowsStateDirChangeRightOnNestedFileIsReplaced(t *testing.T) {
	requireWindowsElevated(t)
	for _, right := range []string{"F", "M", "W", "(WDAC)", "(WO)", "(DE)"} {
		t.Run(right, func(t *testing.T) {
			dir := newStateDir(t)
			f := filepath.Join(dir, "a", "b", "f")
			writeTestFile(t, f, "x")
			winCmd(t, "icacls", f, "/grant", otherSID+":"+right)
			wantChangeRightIsFound(t, dir, f)
		})
	}
}

func TestWindowsStateDirInheritedChangeRightIsReplaced(t *testing.T) {
	requireWindowsElevated(t)
	t.Run("on the directory", func(t *testing.T) {
		parent := t.TempDir()
		dir := filepath.Join(parent, "state")
		if _, err := PrepareStateDir(dir); err != nil {
			t.Fatal(err)
		}
		winCmd(t, "icacls", parent, "/grant", otherSID+":(OI)(CI)M")
		winCmd(t, "icacls", dir, "/inheritance:e")
		if s := sddl(t, dir); !strings.Contains(s, "ID;") || !strings.Contains(s, ";;;LS)") {
			t.Fatalf("setup: no inherited entry of the other account: %s", s)
		}
		wantChangeRightIsFound(t, dir, dir)
	})
	t.Run("on a nested file", func(t *testing.T) {
		dir := newStateDir(t)
		f := filepath.Join(dir, "f")
		writeTestFile(t, f, "x")
		// Inherit-only: the entry gives nothing on the directory itself, so the right that counts is the inherited one.
		winCmd(t, "icacls", dir, "/grant", otherSID+":(OI)(CI)(IO)M")
		if s := sddl(t, f); !strings.Contains(s, "ID;") || !strings.Contains(s, ";;;LS)") {
			t.Fatalf("setup: no inherited entry of the other account: %s", s)
		}
		wantChangeRightIsFound(t, dir, f)
	})
}

// installerSID is the account that owns the folders of Windows. The state directory check does not trust it.
const installerSID = "S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464"

func TestWindowsStateDirTrustedInstallerIsForeign(t *testing.T) {
	requireWindowsElevated(t)
	owner := func(t *testing.T, path string) { winCmd(t, "icacls", path, "/setowner", "*"+installerSID) }
	right := func(t *testing.T, path string) { winCmd(t, "icacls", path, "/grant", "*"+installerSID+":(M)") }
	for _, tc := range []struct {
		name   string
		at     string // "" is the directory itself
		spoil  func(t *testing.T, path string)
		reason string
	}{
		{"owner of the directory", "", owner, "is owned by"},
		{"owner of a file", "link.json", owner, "is owned by"},
		{"change right on the directory", "", right, "may be changed by"},
		{"change right on a file", "link.json", right, "may be changed by"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			dir := newStateDir(t)
			writeTestFile(t, filepath.Join(dir, "link.json"), "old")
			tc.spoil(t, filepath.Join(dir, tc.at))
			entry := tc.at // the text names an entry from the directory on, the directory by its path
			if entry == "" {
				entry = dir
			}
			want := fmt.Sprintf("%q %s %s", entry, tc.reason, installerSID)
			if err := CheckStateDirOnTrial(dir); !errors.Is(err, ErrStateDirUntrusted) || !strings.Contains(err.Error(), want) {
				t.Fatalf("on trial: %v, want ErrStateDirUntrusted with %s", err, want)
			}
			res, err := PrepareStateDir(dir)
			if err != nil || len(res.MovedTo) != 1 || res.Reason != want {
				t.Fatalf("PrepareStateDir: %+v %v, want it replaced because %s", res, err, want)
			}
			wantContent(t, filepath.Join(res.MovedTo[0], "link.json"), "old")
		})
	}
}

// setNullDACL leaves path without an access list.
func setNullDACL(t *testing.T, path string) {
	t.Helper()
	if err := windows.SetNamedSecurityInfo(path, windows.SE_FILE_OBJECT,
		windows.DACL_SECURITY_INFORMATION|windows.PROTECTED_DACL_SECURITY_INFORMATION, nil, nil, nil, nil); err != nil {
		t.Fatal(err)
	}
	sd, err := windows.GetNamedSecurityInfo(path, windows.SE_FILE_OBJECT, windows.DACL_SECURITY_INFORMATION)
	if err != nil {
		t.Fatal(err)
	}
	if dacl, _, err := sd.DACL(); dacl != nil && err == nil {
		t.Fatalf("setup: %s still has an access list: %s", path, sd)
	}
}

func TestWindowsStateDirNullDACLIsReplaced(t *testing.T) {
	requireWindowsElevated(t)
	for _, tc := range []struct{ name, at string }{{"itself", ""}, {"nested file", `sub\f`}} {
		t.Run(tc.name, func(t *testing.T) {
			dir := newStateDir(t)
			writeTestFile(t, filepath.Join(dir, "sub", "f"), "x")
			setNullDACL(t, filepath.Join(dir, tc.at))
			if err := EnsureStateDir(dir); !errors.Is(err, ErrStateDir) {
				t.Fatalf("EnsureStateDir: %v, want ErrStateDir", err)
			}
			wantContent(t, filepath.Join(wantReplaced(t, dir), "sub", "f"), "x")
		})
	}
}

// What appears between the first examination and the setting of the rights is found by the second one.
func TestWindowsStateDirEntryAddedBetweenChecksIsFound(t *testing.T) {
	requireWindowsElevated(t)
	for _, tc := range []struct {
		name string
		add  func(t *testing.T, f string)
	}{
		{"owned by another account", giveAway},
		{"may be changed by another account", func(t *testing.T, f string) { winCmd(t, "icacls", f, "/grant", otherSID+":M") }},
	} {
		t.Run(tc.name, func(t *testing.T) {
			dir := newStateDir(t)
			added := filepath.Join(dir, "added")
			calls := 0
			betweenStateDirChecks = func() {
				if calls++; calls == 1 {
					writeTestFile(t, added, "x")
					tc.add(t, added)
				}
			}
			t.Cleanup(func() { betweenStateDirChecks = nil })
			old := wantReplaced(t, dir)
			if calls == 0 {
				t.Fatal("the hook did not run")
			}
			wantContent(t, filepath.Join(old, "added"), "x")
		})
	}
}

func TestWindowsStateDirFileInPlaceOfDirectory(t *testing.T) {
	requireWindowsElevated(t)
	t.Run("trusted owner", func(t *testing.T) {
		dir := filepath.Join(t.TempDir(), "state")
		writeTestFile(t, dir, "a file")
		res, err := PrepareStateDir(dir)
		if !errors.Is(err, ErrStateDir) || len(res.MovedTo) != 0 {
			t.Fatalf("%+v %v, want ErrStateDir and nothing renamed", res, err)
		}
		wantContent(t, dir, "a file")
	})
	t.Run("foreign owner", func(t *testing.T) {
		dir := filepath.Join(t.TempDir(), "state")
		writeTestFile(t, dir, "a file")
		giveAway(t, dir)
		wantContent(t, wantReplaced(t, dir), "a file")
	})
}

// legacyStateDir returns a state directory as 0.1.0 left it. CI prepares one as the service account and names it
// in IT_SUPPORT_TEST_LEGACY_DIR (prepared true); otherwise one is made here the same way, by this account.
func legacyStateDir(t *testing.T) (dir string, prepared bool) {
	t.Helper()
	if d := os.Getenv("IT_SUPPORT_TEST_LEGACY_DIR"); d != "" {
		return d, true
	}
	requireWindowsElevated(t)
	dir = filepath.Join(t.TempDir(), "legacy")
	if err := os.MkdirAll(dir, 0o700); err != nil {
		t.Fatal(err)
	}
	sd, err := windows.SecurityDescriptorFromString("D:P(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)")
	if err != nil {
		t.Fatal(err)
	}
	dacl, _, err := sd.DACL()
	if err != nil {
		t.Fatal(err)
	}
	if err := windows.SetNamedSecurityInfo(dir, windows.SE_FILE_OBJECT,
		windows.DACL_SECURITY_INFORMATION|windows.PROTECTED_DACL_SECURITY_INFORMATION, nil, nil, dacl, nil); err != nil {
		t.Fatal(err)
	}
	for _, name := range []string{"link.json", "device_ed25519.key", "install_key.sealed", "update_state.json", "daemon.log", "daemon.log.1", "helper-crash.log"} {
		writeTestFile(t, filepath.Join(dir, name), "{}")
	}
	return dir, false
}

func TestWindowsLegacyStateDirIsAccepted(t *testing.T) {
	dir, _ := legacyStateDir(t)
	before, err := os.ReadDir(dir)
	if err != nil || len(before) == 0 {
		t.Fatalf("legacy directory: %v %v", before, err)
	}
	wantAccepted(t, dir)
	if after, err := os.ReadDir(dir); err != nil || len(after) != len(before) {
		t.Fatalf("content changed: %v -> %v %v", before, after, err)
	}
}

func TestWindowsLegacyStateDirWithForeignFileIsReplaced(t *testing.T) {
	dir, prepared := legacyStateDir(t)
	if !prepared { // CI has added the file and given it away already
		f := filepath.Join(dir, "added")
		writeTestFile(t, f, "x")
		giveAway(t, f)
	}
	already := len(asideOf(t, dir))
	res, err := PrepareStateDir(dir)
	if err != nil || len(res.MovedTo) != 1 || len(asideOf(t, dir)) != already+1 {
		t.Fatalf("%+v %v, want the directory replaced", res, err)
	}
	if entries, err := os.ReadDir(dir); err != nil || len(entries) != 0 {
		t.Fatalf("new directory is not empty: %v %v", entries, err)
	}
}

// treeState is every name below root with its owner, access list and content; a junction is listed, not entered.
func treeState(t *testing.T, root string) map[string]string {
	t.Helper()
	m := map[string]string{}
	err := filepath.WalkDir(root, func(path string, d fs.DirEntry, err error) error {
		if err != nil {
			return err
		}
		state := d.Type().String() + " " + sddl(t, path)
		if d.Type().IsRegular() {
			b, err := os.ReadFile(path)
			if err != nil {
				return err
			}
			state += " " + string(b)
		}
		m[path] = state
		return nil
	})
	if err != nil {
		t.Fatal(err)
	}
	return m
}

// On trial a finding changes nothing; without a trial the same directory is renamed.
func TestWindowsTrialCheckChangesNothing(t *testing.T) {
	requireWindowsElevated(t)
	for _, tc := range []struct {
		name  string
		spoil func(t *testing.T, dir, target string)
	}{
		{"owner of the directory", func(t *testing.T, dir, _ string) { giveAway(t, dir) }},
		{"owner of a file", func(t *testing.T, dir, _ string) { giveAway(t, filepath.Join(dir, "sub", "f")) }},
		{"change right on the directory", func(t *testing.T, dir, _ string) { winCmd(t, "icacls", dir, "/grant", otherSID+":(OI)(CI)M") }},
		{"junction inside", func(t *testing.T, dir, target string) { junction(t, filepath.Join(dir, "j"), target) }},
	} {
		t.Run(tc.name, func(t *testing.T) {
			dir := newStateDir(t)
			writeTestFile(t, filepath.Join(dir, "link.json"), "{}")
			writeTestFile(t, filepath.Join(dir, "sub", "f"), "x")
			target := filepath.Join(t.TempDir(), "target")
			writeTestFile(t, filepath.Join(target, "f"), "kept")
			tc.spoil(t, dir, target)
			before, beforeTarget := treeState(t, dir), treeState(t, target)
			err := CheckStateDirOnTrial(dir)
			if !errors.Is(err, ErrStateDir) || !errors.Is(err, ErrStateDirUntrusted) {
				t.Fatalf("err %v, want ErrStateDir and ErrStateDirUntrusted", err)
			}
			if after := treeState(t, dir); !maps.Equal(before, after) {
				t.Errorf("directory changed: %q -> %q", before, after)
			}
			if after := treeState(t, target); !maps.Equal(beforeTarget, after) {
				t.Errorf("target changed: %q -> %q", beforeTarget, after)
			}
			if aside := asideOf(t, dir); len(aside) != 0 {
				t.Fatalf("renamed: %v", aside)
			}
			wantReplaced(t, dir)
		})
	}
}

// holdKey writes a key file into a new state directory and locks its bytes so that no other handle can read them.
func holdKey(t *testing.T) (dir string, release func()) {
	t.Helper()
	dir = newStateDir(t)
	path := filepath.Join(dir, deviceKeyFile)
	writeTestFile(t, path, string(dpapiHeader(0)))
	p, err := windows.UTF16PtrFromString(path)
	if err != nil {
		t.Fatal(err)
	}
	h, err := windows.CreateFile(p, windows.GENERIC_READ, windows.FILE_SHARE_READ|windows.FILE_SHARE_WRITE, nil,
		windows.OPEN_EXISTING, windows.FILE_ATTRIBUTE_NORMAL, 0)
	if err != nil {
		t.Fatal(err)
	}
	ol := new(windows.Overlapped) // the lock starts at offset 0
	if err := windows.LockFileEx(h, windows.LOCKFILE_EXCLUSIVE_LOCK|windows.LOCKFILE_FAIL_IMMEDIATELY, 0, 1<<30, 0, ol); err != nil {
		_ = windows.CloseHandle(h)
		t.Fatal(err)
	}
	release = sync.OnceFunc(func() {
		_ = windows.UnlockFileEx(h, 0, 1<<30, 0, ol)
		_ = windows.CloseHandle(h)
	})
	t.Cleanup(release)
	if _, err := os.ReadFile(path); !errors.Is(err, windows.ERROR_LOCK_VIOLATION) {
		t.Fatalf("setup: read of the held key: %v, want a lock violation", err)
	}
	return dir, release
}

func TestWindowsTrialCheckRetriesAKeyRead(t *testing.T) {
	requireWindowsElevated(t)
	dir, release := holdKey(t)
	done := make(chan struct{})
	go func() {
		defer close(done)
		time.Sleep(stateDirPause / 2) // between the first read and the second
		release()
	}()
	start := time.Now()
	err := CheckStateDirOnTrial(dir)
	took := time.Since(start)
	<-done
	if err != nil {
		t.Fatalf("a key that a later read gets: %v", err)
	}
	if took < stateDirPause {
		t.Errorf("returned after %s: the first read did not fail", took)
	}
}

func TestWindowsTrialCheckKeyNeverReadIsNotCalledUntrusted(t *testing.T) {
	requireWindowsElevated(t)
	dir, _ := holdKey(t)
	start := time.Now()
	err := CheckStateDirOnTrial(dir)
	if !errors.Is(err, ErrStateDir) || errors.Is(err, ErrStateDirUntrusted) {
		t.Fatalf("err %v, want ErrStateDir only", err)
	}
	if took, want := time.Since(start), (stateDirTries-1)*stateDirPause; took < want {
		t.Errorf("gave up after %s, want %d tries over %s", took, stateDirTries, want)
	}
}

// untrustedDirWithSealedKey is a state directory as a start of an installed agent leaves it, with the key sealed and its
// source empty; it then gets an untrusted owner.
func untrustedDirWithSealedKey(t *testing.T, key string) string {
	t.Helper()
	dir := newStateDir(t)
	var source atomic.Value
	source.Store(key)
	installedLink(t, dir, &source)
	if got := (&store{dir: dir}).installKey(); got != key || source.Load() != "" {
		t.Fatalf("setup: sealed %q, source %q", got, source.Load())
	}
	giveAway(t, dir)
	return dir
}

// installedLink is New as the installed service calls it: the source is cleared once the key is sealed. Nothing is dialled.
func installedLink(t *testing.T, dir string, source *atomic.Value) *Link {
	t.Helper()
	l, err := New(Config{StateDir: dir, EnrollURL: "https://relay.invalid/support", Installed: true,
		InstallKey:         func() string { s, _ := source.Load().(string); return s },
		OnInstallKeySealed: func() { source.Store("") },
		Logf:               t.Logf})
	if err != nil {
		t.Fatal(err)
	}
	return l
}

// A repair wrote the key again: it is sealed into the directory that replaced the untrusted one, and the next start
// accepts what was written there.
func TestWindowsInstallKeyIsSealedIntoTheReplacedDirectory(t *testing.T) {
	requireWindowsElevated(t)
	dir := untrustedDirWithSealedKey(t, "sample-install-key-old")
	old := wantReplaced(t, dir)
	const key = "sample-install-key-new"
	var source atomic.Value
	source.Store(key)
	installedLink(t, dir, &source)
	if got := (&store{dir: dir}).installKey(); got != key || source.Load() != "" {
		t.Fatalf("sealed %q, source %q", got, source.Load())
	}
	res, err := PrepareStateDir(dir)
	if err != nil || len(res.MovedTo) != 0 || len(asideOf(t, dir)) != 1 {
		t.Fatalf("the next start: %+v %v", res, err)
	}
	installedLink(t, dir, &source)
	if got := (&store{dir: dir}).installKey(); got != key {
		t.Fatalf("after the next start: sealed %q", got)
	}
	if got := (&store{dir: old}).installKey(); got != "sample-install-key-old" {
		t.Errorf("the renamed directory was changed: %q", got)
	}
}

// The key left its source at an earlier start: nothing of the replaced directory is used, so there is no key.
func TestWindowsReplacedDirectoryWithoutAKey(t *testing.T) {
	requireWindowsElevated(t)
	dir := untrustedDirWithSealedKey(t, "sample-install-key-old")
	wantReplaced(t, dir)
	var source atomic.Value
	source.Store("")
	l := installedLink(t, dir, &source)
	if got := (&store{dir: dir}).installKey(); got != "" {
		t.Fatalf("a key from the replaced directory: %q", got)
	}
	if _, err := l.Dial(context.Background()); !errors.Is(err, ErrNoInstallKey) {
		t.Fatalf("Dial: %v, want ErrNoInstallKey", err)
	}
}
