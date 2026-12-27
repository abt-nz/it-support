// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build windows

package svchost

import (
	"crypto/rand"
	"encoding/hex"
	"errors"
	"fmt"
	"io/fs"
	"maps"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
	"unsafe"

	"github.com/abt-nz/it-support/daemon/brand"
	"github.com/abt-nz/it-support/daemon/core/internal/wintest"
	"github.com/abt-nz/it-support/daemon/core/winfs"
	"golang.org/x/sys/windows"
)

// The accounts of these tests. placeOther (LocalService) is neither trusted nor the account of the test.
const (
	placeSystem    = "S-1-5-18"
	placeAdmins    = "S-1-5-32-544"
	placeUsers     = "S-1-5-32-545"
	placeOther     = "S-1-5-19"
	placeInstaller = "S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464" // TrustedInstaller
)

func requirePlaceElevated(t *testing.T) {
	t.Helper()
	if !windows.GetCurrentProcessToken().IsElevated() {
		wintest.Unavailable(t, "the test process is not elevated")
	}
}

func placeRun(t *testing.T, name string, args ...string) {
	t.Helper()
	if out, err := exec.Command(name, args...).CombinedOutput(); err != nil {
		t.Fatalf("%s %v: %v: %s", name, args, err, out)
	}
}

func placeOwner(t *testing.T, path, sid string) {
	t.Helper()
	placeRun(t, "icacls", path, "/setowner", "*"+sid)
}

// placeGrant adds an entry to the access list of path; rights as icacls takes them.
func placeGrant(t *testing.T, path, sid, rights string) {
	t.Helper()
	placeRun(t, "icacls", path, "/grant", "*"+sid+":"+rights)
}

// placeNoAccessList leaves path without an access list and what lies below it as it was: SetNamedSecurityInfo would
// compute the inherited rights below a folder again, SetKernelObjectSecurity changes this one entry only.
func placeNoAccessList(t *testing.T, path string) {
	t.Helper()
	h, err := winfs.Open(path, windows.WRITE_DAC, winfs.ShareAll, windows.FILE_OPEN, 0)
	if err != nil {
		t.Fatal(err)
	}
	defer windows.CloseHandle(h)
	sd, err := windows.NewSecurityDescriptor()
	if err != nil {
		t.Fatal(err)
	}
	if err := sd.SetDACL(nil, true, false); err != nil {
		t.Fatal(err)
	}
	if err := windows.SetKernelObjectSecurity(h, windows.DACL_SECURITY_INFORMATION, sd); err != nil {
		t.Fatal(err)
	}
}

// placeDir makes a folder that belongs to Administrators, with the rights it inherits.
func placeDir(t *testing.T, path string) string {
	t.Helper()
	if err := os.Mkdir(path, 0o700); err != nil {
		t.Fatal(err)
	}
	placeOwner(t, path, placeAdmins)
	return path
}

// placeFile writes a file that belongs to Administrators, with the rights it inherits.
func placeFile(t *testing.T, path string) string {
	t.Helper()
	if err := os.WriteFile(path, []byte("MZ "+filepath.Base(path)), 0o700); err != nil {
		t.Fatal(err)
	}
	placeOwner(t, path, placeAdmins)
	return path
}

// testPlace is a pair of Program Files folders of the test's own and an exe in a folder of its own below the 64-bit one.
type testPlace struct {
	folders   programFolders
	root      string // above both
	dir, exe  string
	otherRoot string // a folder beside Program Files, for what lies outside
}

// newTestPlace: every folder belongs to Administrators, SYSTEM and Administrators may do everything, the test account may
// read. So the result does not depend on the account that runs the test.
func newTestPlace(t *testing.T, u *wintest.User) testPlace {
	t.Helper()
	requirePlaceElevated(t)
	root := wintest.Root(t, u)
	folder := func(path string) string {
		wintest.Folder(t, path, u, wintest.UserRead)
		placeOwner(t, path, placeAdmins)
		return path
	}
	p := testPlace{root: root}
	placeOwner(t, root, placeAdmins)
	p.folders.x64 = folder(filepath.Join(root, "Program Files"))
	p.folders.x86 = folder(filepath.Join(root, "Program Files (x86)"))
	p.otherRoot = folder(filepath.Join(root, "elsewhere"))
	p.dir = folder(filepath.Join(p.folders.x64, "agent"))
	p.exe = placeFile(t, filepath.Join(p.dir, "agent.exe"))
	return p
}

// placeLayout is a place two folders deep with something of every kind beside the exe. entries names what the check covers.
type placeLayout struct {
	testPlace
	entries map[string]string
}

var layoutEntries = []string{"Program Files", "a folder between", "the folder of the exe", "the exe", "a file beside the exe",
	"a folder beside the exe", "a file in a sub folder", "the previous exe of an update"}

func newLayout(t *testing.T, u *wintest.User) placeLayout {
	t.Helper()
	p := newTestPlace(t, u)
	a := placeDir(t, filepath.Join(p.folders.x64, "a"))
	p.dir = placeDir(t, filepath.Join(a, "agent"))
	p.exe = placeFile(t, filepath.Join(p.dir, "agent.exe"))
	beside := placeFile(t, filepath.Join(p.dir, "beside.txt"))
	sub := placeDir(t, filepath.Join(p.dir, "sub"))
	deep := placeFile(t, filepath.Join(sub, "deep.txt"))
	old := placeFile(t, p.exe+".old")
	return placeLayout{testPlace: p, entries: map[string]string{
		"Program Files":                 p.folders.x64,
		"a folder between":              a,
		"the folder of the exe":         p.dir,
		"the exe":                       p.exe,
		"a file beside the exe":         beside,
		"a folder beside the exe":       sub,
		"a file in a sub folder":        deep,
		"the previous exe of an update": old,
	}}
}

func mustTrust(t *testing.T) winfs.Trusted {
	t.Helper()
	trusted, err := installTrust()
	if err != nil {
		t.Fatalf("installTrust: %v", err)
	}
	return trusted
}

func placeSID(t *testing.T, s string) *windows.SID {
	t.Helper()
	sid, err := windows.StringToSid(s)
	if err != nil {
		t.Fatal(err)
	}
	return sid
}

// placeAccount is how a refusal names the account of sid: DOMAIN\name (SID), or the SID alone.
func placeAccount(t *testing.T, sid string) string {
	t.Helper()
	name, domain, _, err := placeSID(t, sid).LookupAccount("")
	if err != nil {
		return sid
	}
	if domain != "" {
		name = domain + `\` + name
	}
	return name + " (" + sid + ")"
}

func ownedBy(t *testing.T, entry, sid string) string {
	t.Helper()
	return `"` + entry + `" is owned by ` + placeAccount(t, sid)
}

func changedBy(t *testing.T, entry, sid string) string {
	t.Helper()
	return `"` + entry + `" may be changed by ` + placeAccount(t, sid)
}

// wantPlaceAccepted: the check passes and gives the real path, spelled as it is on the disk.
func wantPlaceAccepted(t *testing.T, folders programFolders, trusted winfs.Trusted, exe, real string) {
	t.Helper()
	got, err := checkPlace(exe, folders, trusted)
	if err != nil {
		t.Fatalf("checkPlace(%s): %v", exe, err)
	}
	if got != real {
		t.Fatalf("checkPlace(%s) = %q, want %q", exe, got, real)
	}
}

// wantPlaceRefused: the check refuses, gives no path, has every text, and says where the exe belongs. It returns the text.
func wantPlaceRefused(t *testing.T, folders programFolders, trusted winfs.Trusted, exe string, texts ...string) string {
	t.Helper()
	got, err := checkPlace(exe, folders, trusted)
	if !errors.Is(err, errPlace) {
		t.Fatalf("checkPlace(%s) = %q, %v; want a refusal with %q", exe, got, err, texts)
	}
	if got != "" {
		t.Errorf("a refusal gave the path %q", got)
	}
	msg := err.Error()
	want := append([]string{
		"refused, nothing was changed: ",
		"into a folder of its own below the 64-bit Program Files folder",
		`, for example "` + filepath.Join(folders.x64, brand.DisplayName, brand.ExeName) + `"`,
		"--install-service",
		"TrustedInstaller",
	}, texts...)
	for _, s := range want {
		if !strings.Contains(msg, s) {
			t.Errorf("the refusal of %s has no %q: %s", exe, s, msg)
		}
	}
	// A network path starts with two backslashes of its own.
	if !strings.HasPrefix(exe, `\\`) && !strings.Contains(msg, "is not on a local drive") && strings.Contains(msg, `\\`) {
		t.Errorf("doubled backslashes: %s", msg)
	}
	return msg
}

func TestWindowsPlaceIsAccepted(t *testing.T) {
	u := wintest.Logon(t)
	accepted := func(t *testing.T, p testPlace) {
		t.Helper()
		wantPlaceAccepted(t, p.folders, mustTrust(t), p.exe, p.exe)
	}
	t.Run("a folder of its own", func(t *testing.T) { accepted(t, newTestPlace(t, u)) })
	t.Run("two folders deep with all that belongs there", func(t *testing.T) { accepted(t, newLayout(t, u).testPlace) })
	t.Run("left by updates of SYSTEM", func(t *testing.T) {
		p := newTestPlace(t, u)
		for _, ext := range []string{".old", ".new", ".bad"} {
			placeOwner(t, placeFile(t, p.exe+ext), placeSystem)
		}
		accepted(t, p)
	})
	t.Run("owned and changed by TrustedInstaller and SYSTEM", func(t *testing.T) {
		p := newTestPlace(t, u)
		for _, path := range []string{p.folders.x64, p.dir, p.exe} {
			placeGrant(t, path, placeInstaller, "F")
			placeOwner(t, path, placeInstaller)
		}
		placeOwner(t, placeFile(t, filepath.Join(p.dir, "system.txt")), placeSystem)
		accepted(t, p)
	})
	t.Run("others may read and run", func(t *testing.T) {
		p := newTestPlace(t, u)
		// Users, all application packages, all restricted application packages.
		for _, sid := range []string{placeUsers, "S-1-15-2-1", "S-1-15-2-2", placeOther} {
			placeGrant(t, p.folders.x64, sid, "(OI)(CI)RX")
			placeGrant(t, p.dir, sid, "(OI)(CI)RX")
		}
		accepted(t, p)
	})
	t.Run("a denial", func(t *testing.T) {
		p := newTestPlace(t, u)
		placeRun(t, "icacls", p.dir, "/deny", "*"+placeOther+":(M)")
		placeRun(t, "icacls", p.exe, "/deny", "*"+placeOther+":(M)")
		accepted(t, p)
	})
	t.Run("entries that are only inherited", func(t *testing.T) {
		p := newTestPlace(t, u)
		empty := placeDir(t, filepath.Join(p.dir, "empty"))
		// As Program Files has them for CREATOR OWNER and TrustedInstaller. The folder of the exe does not inherit
		// (wintest.Folder protects it), and the empty one has nothing to hand them on to.
		for _, path := range []string{p.folders.x64, empty} {
			placeGrant(t, path, placeOther, "(OI)(CI)(IO)F")
			placeGrant(t, path, "S-1-3-0", "(OI)(CI)(IO)F")
			if s := sddlOf(t, path); !strings.Contains(s, "OICIIO;FA;;;LS)") {
				t.Fatalf("setup: %s: %s", path, s)
			}
		}
		if s := sddlOf(t, p.dir); strings.Contains(s, ";;;LS)") {
			t.Fatalf("setup: the folder of the exe inherited: %s", s)
		}
		accepted(t, p)
	})
	// Only the folders up to Program Files count, not what else is in them or above them.
	t.Run("what lies beside the folders up to the exe", func(t *testing.T) {
		p := newLayout(t, u).testPlace
		between := filepath.Dir(p.dir)
		for _, at := range []string{p.folders.x64, between} {
			other := placeDir(t, filepath.Join(at, "other"))
			f := placeFile(t, filepath.Join(at, "other.txt"))
			placeGrant(t, other, placeUsers, "(OI)(CI)M")
			placeOwner(t, other, placeOther)
			placeOwner(t, f, placeOther)
			wintest.Junction(t, filepath.Join(at, "j"), p.otherRoot)
		}
		placeGrant(t, p.root, placeOther, "M")
		placeOwner(t, p.root, placeOther)
		accepted(t, p)
	})
	t.Run("the 32-bit folder is not known", func(t *testing.T) {
		p := newTestPlace(t, u)
		p.folders.x86 = ""
		accepted(t, p)
	})
	// "Below Program Files" is the identity of the folder, not the text of its path.
	t.Run("Program Files named otherwise", func(t *testing.T) {
		p := newTestPlace(t, u)
		alias := filepath.Join(p.root, "alias")
		wintest.Junction(t, alias, p.folders.x64)
		for _, x64 := range []string{alias, strings.ToUpper(p.folders.x64)} {
			wantPlaceAccepted(t, programFolders{x64: x64, x86: p.folders.x86}, mustTrust(t), p.exe, p.exe)
		}
	})
}

// driveLetter is a drive letter that is not in use.
func driveLetter(t *testing.T) string {
	t.Helper()
	used, err := windows.GetLogicalDrives()
	if err != nil {
		t.Fatal(err)
	}
	for c := 'Z'; c > 'D'; c-- {
		if used&(1<<uint(c-'A')) == 0 {
			return string(c) + ":"
		}
	}
	t.Fatal("no free drive letter")
	return ""
}

func TestWindowsPlaceRealPath(t *testing.T) {
	u := wintest.Logon(t)
	p := newTestPlace(t, u)
	symlink := func(t *testing.T, at, target string) {
		t.Helper()
		if err := os.Symlink(target, at); err != nil {
			wintest.Unavailable(t, "symbolic link: %v", err)
		}
	}
	rest, ok := strings.CutPrefix(p.exe, p.root)
	if !ok {
		t.Fatalf("setup: %s is not below %s", p.exe, p.root)
	}
	for _, tc := range []struct {
		name string
		exe  func(t *testing.T) string
	}{
		{"a junction to the folder", func(t *testing.T) string {
			at := filepath.Join(p.root, "junction")
			wintest.Junction(t, at, p.dir)
			return filepath.Join(at, "agent.exe")
		}},
		{"a symbolic link to the folder", func(t *testing.T) string {
			at := filepath.Join(p.root, "dirlink")
			symlink(t, at, p.dir)
			return filepath.Join(at, "agent.exe")
		}},
		{"a symbolic link to the exe", func(t *testing.T) string {
			at := filepath.Join(p.otherRoot, "link.exe")
			symlink(t, at, p.exe)
			return at
		}},
		{"a substituted drive", func(t *testing.T) string {
			drive := driveLetter(t)
			placeRun(t, "subst", drive, p.root)
			t.Cleanup(func() { placeRun(t, "subst", drive, "/D") })
			return drive + rest
		}},
		{"another letter case", func(t *testing.T) string { return strings.ToUpper(p.exe) }},
		{"short names", func(t *testing.T) string { return filepath.Join(wintest.ShortName(t, p.dir), "agent.exe") }},
	} {
		t.Run(tc.name, func(t *testing.T) {
			exe := tc.exe(t)
			if exe == p.exe {
				t.Fatalf("setup: %s is the plain path", exe)
			}
			wantPlaceAccepted(t, p.folders, mustTrust(t), exe, p.exe)
		})
	}
}

func TestWindowsPlaceOutside(t *testing.T) {
	u := wintest.Logon(t)
	p := newTestPlace(t, u)
	trusted := mustTrust(t)
	// exeIn makes the folders of the path below at, as the fixture makes them, and an exe in the last one.
	exeIn := func(t *testing.T, at string, names ...string) string {
		t.Helper()
		for _, n := range names {
			at = placeDir(t, filepath.Join(at, n))
		}
		return placeFile(t, filepath.Join(at, "agent.exe"))
	}
	notBelow := func(real string) string { return `"` + real + `" does not lie below "` + p.folders.x64 + `"` }
	outside := exeIn(t, p.otherRoot, "agent")
	direct := placeFile(t, filepath.Join(p.folders.x64, "agent.exe"))
	in32 := exeIn(t, p.folders.x86, "agent")

	t.Run("beside Program Files", func(t *testing.T) {
		wantPlaceRefused(t, p.folders, trusted, outside, notBelow(outside))
	})
	t.Run("a name that only starts like Program Files", func(t *testing.T) {
		wintest.Folder(t, filepath.Join(p.root, "Program Files2"), u, wintest.UserRead)
		exe := exeIn(t, filepath.Join(p.root, "Program Files2"), "agent")
		wantPlaceRefused(t, p.folders, trusted, exe, notBelow(exe))
	})
	t.Run("directly in Program Files", func(t *testing.T) {
		wantPlaceRefused(t, p.folders, trusted, direct,
			`"`+direct+`" lies directly in "`+p.folders.x64+`", not in a folder of its own`)
	})
	t.Run("the 32-bit Program Files", func(t *testing.T) {
		wantPlaceRefused(t, p.folders, trusted, in32,
			`"`+in32+`" lies below "`+p.folders.x86+`", the folder for 32-bit programs, and this is a 64-bit program`)
	})
	t.Run("the 32-bit folder is not known", func(t *testing.T) {
		msg := wantPlaceRefused(t, programFolders{x64: p.folders.x64}, trusted, in32, notBelow(in32))
		if strings.Contains(msg, "32-bit programs") {
			t.Errorf("the text of the 32-bit folder: %s", msg)
		}
	})
	t.Run("a junction in Program Files that leads outside", func(t *testing.T) {
		at := filepath.Join(p.folders.x64, "jump")
		wintest.Junction(t, at, filepath.Dir(outside))
		wantPlaceRefused(t, p.folders, trusted, filepath.Join(at, "agent.exe"), notBelow(outside))
	})
	t.Run("another volume", func(t *testing.T) {
		temp := os.Getenv("RUNNER_TEMP")
		if temp == "" || strings.EqualFold(filepath.VolumeName(temp), filepath.VolumeName(p.root)) {
			t.Logf("no second volume (RUNNER_TEMP %q): not run", temp)
			return
		}
		dir, err := os.MkdirTemp(temp, "its-test-")
		if err != nil {
			t.Fatal(err)
		}
		t.Cleanup(func() { _ = os.RemoveAll(dir) })
		exe := placeFile(t, filepath.Join(dir, "agent.exe"))
		wantPlaceRefused(t, p.folders, trusted, exe, "does not lie below")
	})
}

func TestWindowsPlaceNotLocal(t *testing.T) {
	u := wintest.Logon(t)
	p := newTestPlace(t, u)
	drive, rest, ok := strings.Cut(p.exe, ":")
	if !ok {
		t.Fatalf("setup: %s", p.exe)
	}
	unc := `\\localhost\` + drive + `$` + rest
	// Where the share cannot be read at all, the refusal is that the path could not be examined.
	if _, err := os.Stat(unc); err != nil {
		t.Logf("%s cannot be read (%v): only the refusal is checked", unc, err)
		wantPlaceRefused(t, p.folders, mustTrust(t), unc)
		return
	}
	wantPlaceRefused(t, p.folders, mustTrust(t), unc, "is not on a local drive")
	t.Run("a mapped drive", func(t *testing.T) {
		letter := driveLetter(t)
		placeRun(t, "net", "use", letter, `\\localhost\`+drive+`$`, "/persistent:no")
		t.Cleanup(func() { placeRun(t, "net", "use", letter, "/delete", "/y") })
		wantPlaceRefused(t, p.folders, mustTrust(t), letter+rest, "is not on a local drive")
	})
}

func TestWindowsPlaceForeignOwner(t *testing.T) {
	u := wintest.Logon(t)
	for _, name := range layoutEntries {
		t.Run(name, func(t *testing.T) {
			l := newLayout(t, u)
			entry := l.entries[name]
			placeOwner(t, entry, placeOther)
			wantPlaceRefused(t, l.folders, mustTrust(t), l.exe, ownedBy(t, entry, placeOther))
		})
	}
	// Users as a group, and an ordinary account, whose name the text has.
	for _, sid := range []string{placeUsers, u.SID.String()} {
		t.Run("the exe of "+sid, func(t *testing.T) {
			p := newTestPlace(t, u)
			placeOwner(t, p.exe, sid)
			wantPlaceRefused(t, p.folders, mustTrust(t), p.exe, ownedBy(t, p.exe, sid))
		})
	}
}

func TestWindowsPlaceForeignRights(t *testing.T) {
	u := wintest.Logon(t)
	for _, name := range layoutEntries {
		t.Run(name, func(t *testing.T) {
			l := newLayout(t, u)
			entry := l.entries[name]
			placeGrant(t, entry, placeOther, "(M)")
			wantPlaceRefused(t, l.folders, mustTrust(t), l.exe, changedBy(t, entry, placeOther))
		})
	}
	for _, right := range []string{"F", "W", "(WD)", "(AD)", "(DC)", "(DE)", "(WDAC)", "(WO)", "(WA)", "(WEA)"} {
		t.Run("on the folder "+right, func(t *testing.T) {
			p := newTestPlace(t, u)
			placeGrant(t, p.dir, placeOther, right)
			wantPlaceRefused(t, p.folders, mustTrust(t), p.exe, changedBy(t, p.dir, placeOther))
		})
	}
	t.Run("an ordinary account by name", func(t *testing.T) {
		p := newTestPlace(t, u)
		placeGrant(t, p.dir, u.SID.String(), "(M)")
		msg := wantPlaceRefused(t, p.folders, mustTrust(t), p.exe, changedBy(t, p.dir, u.SID.String()))
		if name := os.Getenv(wintest.EnvUser); !strings.Contains(strings.ToLower(msg), `\`+strings.ToLower(name)+" (") {
			t.Errorf("the refusal does not name the account %s: %s", name, msg)
		}
	})
	t.Run("inherited from Program Files", func(t *testing.T) {
		p := newTestPlace(t, u)
		placeGrant(t, p.folders.x64, placeUsers, "(OI)(CI)M")
		dir := placeDir(t, filepath.Join(p.folders.x64, "made-later"))
		exe := placeFile(t, filepath.Join(dir, "agent.exe"))
		wantPlaceRefused(t, p.folders, mustTrust(t), exe, changedBy(t, p.folders.x64, placeUsers))
	})
	for _, name := range []string{"the folder of the exe", "the exe", "a file beside the exe"} {
		t.Run("no access list on "+name, func(t *testing.T) {
			l := newLayout(t, u)
			entry := l.entries[name]
			before := map[string]string{}
			for _, other := range l.entries {
				if other != entry {
					before[other] = sddlOf(t, other)
				}
			}
			placeNoAccessList(t, entry)
			for other, sddl := range before {
				if got := sddlOf(t, other); got != sddl {
					t.Fatalf("setup: the rights of %s changed from %s to %s", other, sddl, got)
				}
			}
			wantPlaceRefused(t, l.folders, mustTrust(t), l.exe, `"`+entry+`" has no access list: everyone may change it`)
		})
	}
}

// Rights that cannot be read refuse, with the name of the entry and what Windows said.
func TestWindowsPlaceUnreadableRights(t *testing.T) {
	u := wintest.Logon(t)
	denied := windows.ERROR_ACCESS_DENIED.Error()
	// hide gives path to SYSTEM; Administrators may still read and synchronize, but not read its access list.
	hide := func(t *testing.T, path string) {
		t.Helper()
		placeOwner(t, path, placeSystem)
		sd, err := windows.SecurityDescriptorFromString("D:P(A;;FA;;;SY)(A;;0x100081;;;BA)")
		if err != nil {
			t.Fatal(err)
		}
		dacl, _, err := sd.DACL()
		if err != nil {
			t.Fatal(err)
		}
		if err := windows.SetNamedSecurityInfo(path, windows.SE_FILE_OBJECT,
			windows.DACL_SECURITY_INFORMATION|windows.PROTECTED_DACL_SECURITY_INFORMATION, nil, nil, dacl, nil); err != nil {
			t.Fatal(err)
		}
	}
	t.Run("the exe", func(t *testing.T) {
		p := newTestPlace(t, u)
		hide(t, p.exe)
		wantPlaceRefused(t, p.folders, mustTrust(t), p.exe, `"`+p.exe+`" could not be examined: `+denied)
	})
	t.Run("a file in a sub folder", func(t *testing.T) {
		p := newTestPlace(t, u)
		f := placeFile(t, filepath.Join(placeDir(t, filepath.Join(p.dir, "sub")), "f"))
		hide(t, f)
		wantPlaceRefused(t, p.folders, mustTrust(t), p.exe, `open "`+f+`": `+denied)
	})
}

func TestWindowsPlaceLinks(t *testing.T) {
	u := wintest.Logon(t)
	symlink := func(t *testing.T, at, target string) {
		t.Helper()
		if err := os.Symlink(target, at); err != nil {
			wintest.Unavailable(t, "symbolic link: %v", err)
		}
	}
	hardLink := func(t *testing.T, at, target string) {
		t.Helper()
		if err := os.Link(target, at); err != nil {
			t.Fatal(err)
		}
	}
	for _, tc := range []struct {
		name string
		// add makes a link and returns the entry that the refusal names.
		add    func(t *testing.T, p testPlace, sub, outside, file string) string
		reason string
	}{
		{"a junction beside the exe", func(t *testing.T, p testPlace, _, outside, _ string) string {
			at := filepath.Join(p.dir, "j")
			wintest.Junction(t, at, outside)
			return at
		}, "is a link"},
		{"a junction in a sub folder", func(t *testing.T, _ testPlace, sub, outside, _ string) string {
			at := filepath.Join(sub, "j")
			wintest.Junction(t, at, outside)
			return at
		}, "is a link"},
		{"a symbolic link to a folder", func(t *testing.T, p testPlace, _, outside, _ string) string {
			at := filepath.Join(p.dir, "d")
			symlink(t, at, outside)
			return at
		}, "is a link"},
		{"a symbolic link to a file beside the exe", func(t *testing.T, p testPlace, _, _, file string) string {
			at := filepath.Join(p.dir, "s.dll")
			symlink(t, at, file)
			return at
		}, "is a link"},
		{"a symbolic link to a file in a sub folder", func(t *testing.T, _ testPlace, sub, _, file string) string {
			at := filepath.Join(sub, "s.dll")
			symlink(t, at, file)
			return at
		}, "is a link"},
		{"a hard link beside the exe", func(t *testing.T, p testPlace, _, _, file string) string {
			at := filepath.Join(p.dir, "h.dll")
			hardLink(t, at, file)
			return at
		}, "is a hard link"},
		{"a second name of the exe outside", func(t *testing.T, p testPlace, _, outside, _ string) string {
			hardLink(t, filepath.Join(outside, "second.exe"), p.exe)
			return p.exe
		}, "is a hard link"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			p := newTestPlace(t, u)
			sub := placeDir(t, filepath.Join(p.dir, "sub"))
			file := placeFile(t, filepath.Join(p.otherRoot, "file.dll"))
			entry := tc.add(t, p, sub, p.otherRoot, file)
			wantPlaceRefused(t, p.folders, mustTrust(t), p.exe, `"`+entry+`" `+tc.reason)
		})
	}
}

// With a split token the account's ordinary programs run without administrator rights and could change what it owns.
func TestWindowsPlaceSplitToken(t *testing.T) {
	u := wintest.Logon(t)
	const full, limited = 2, 3
	owned := func(t *testing.T) (testPlace, string) {
		p := newTestPlace(t, u)
		placeOwner(t, p.exe, u.SID.String())
		return p, ownedBy(t, p.exe, u.SID.String())
	}
	changeable := func(t *testing.T) (testPlace, string) {
		p := newTestPlace(t, u)
		placeGrant(t, p.dir, u.SID.String(), "(M)")
		return p, changedBy(t, p.dir, u.SID.String())
	}
	for name, spoiled := range map[string]func(*testing.T) (testPlace, string){"its own exe": owned, "its own right": changeable} {
		t.Run(name, func(t *testing.T) {
			p, text := spoiled(t)
			for _, tc := range []struct {
				elevation uint32
				admin     bool
			}{{full, true}, {limited, false}, {limited, true}, {tokenElevationTypeDefault, false}, {full, false}} {
				wantPlaceRefused(t, p.folders, trustedFor(u.SID, tc.elevation, tc.admin), p.exe, text)
			}
			// An administrator whose token is not split: the account itself is trusted.
			wantPlaceAccepted(t, p.folders, trustedFor(u.SID, tokenElevationTypeDefault, true), p.exe, p.exe)
			// ... and no other account with it.
			wantPlaceRefused(t, p.folders, trustedFor(placeSID(t, placeOther), tokenElevationTypeDefault, true), p.exe, text)
		})
	}
}

func TestWindowsPlaceTrustedAccounts(t *testing.T) {
	const user = "S-1-5-21-1111111111-2222222222-3333333333-1001"
	if tokenElevationTypeDefault != 1 {
		t.Errorf("tokenElevationTypeDefault = %d, TokenElevationTypeDefault is 1", tokenElevationTypeDefault)
	}
	if trustedInstallerSID != placeInstaller {
		t.Errorf("trustedInstallerSID = %s", trustedInstallerSID)
	}
	for _, elevation := range []uint32{1, 2, 3} {
		for _, admin := range []bool{false, true} {
			trusted := trustedFor(placeSID(t, user), elevation, admin)
			want := map[string]bool{
				placeSystem: true, placeAdmins: true, placeInstaller: true,
				user: admin && elevation == 1,
				// Users, Authenticated Users, Everyone, CREATOR OWNER, OWNER RIGHTS, LocalService, NetworkService,
				// all services, all application packages, another account of the same PC.
				placeUsers: false, "S-1-5-11": false, "S-1-1-0": false, "S-1-3-0": false, "S-1-3-4": false,
				placeOther: false, "S-1-5-20": false, "S-1-5-80-0": false, "S-1-15-2-1": false,
				"S-1-5-21-1111111111-2222222222-3333333333-1002": false,
			}
			for sid, ok := range want {
				if got := trusted(placeSID(t, sid)); got != ok {
					t.Errorf("elevation %d, admin %v: trusted(%s) = %v, want %v", elevation, admin, sid, got, ok)
				}
			}
		}
	}
}

// installTrust is the rule applied to this process.
func TestWindowsInstallTrust(t *testing.T) {
	u := wintest.Logon(t)
	trusted := mustTrust(t)
	token := windows.GetCurrentProcessToken()
	var elevation, n uint32
	if err := windows.GetTokenInformation(token, windows.TokenElevationType, (*byte)(unsafe.Pointer(&elevation)),
		uint32(unsafe.Sizeof(elevation)), &n); err != nil {
		t.Fatal(err)
	}
	admin, err := windows.Token(0).IsMember(placeSID(t, placeAdmins))
	if err != nil {
		t.Fatal(err)
	}
	self, err := token.GetTokenUser()
	if err != nil {
		t.Fatal(err)
	}
	t.Logf("this process: %s, token elevation type %d, administrator %v", self.User.Sid, elevation, admin)
	for _, sid := range []string{placeSystem, placeAdmins, placeInstaller} {
		if !trusted(placeSID(t, sid)) {
			t.Errorf("%s is not trusted", sid)
		}
	}
	for _, sid := range []*windows.SID{placeSID(t, placeUsers), placeSID(t, placeOther), u.SID} {
		if trusted(sid) {
			t.Errorf("%s is trusted", sid)
		}
	}
	if want := admin && elevation == 1 || self.User.Sid.String() == placeSystem; trusted(self.User.Sid) != want {
		t.Errorf("the own account: trusted %v, want %v", !want, want)
	}
}

// A running service has its exe open: the check needs no share of the data.
func TestWindowsPlaceExeInUse(t *testing.T) {
	u := wintest.Logon(t)
	p := newTestPlace(t, u)
	other := placeFile(t, filepath.Join(placeDir(t, filepath.Join(p.dir, "sub")), "held"))
	for _, path := range []string{p.exe, other} {
		name, err := windows.UTF16PtrFromString(path)
		if err != nil {
			t.Fatal(err)
		}
		h, err := windows.CreateFile(name, windows.GENERIC_READ|windows.GENERIC_WRITE, 0, nil, windows.OPEN_EXISTING,
			windows.FILE_ATTRIBUTE_NORMAL, 0)
		if err != nil {
			t.Fatal(err)
		}
		t.Cleanup(func() { _ = windows.CloseHandle(h) })
		if _, err := os.ReadFile(path); !errors.Is(err, windows.ERROR_SHARING_VIOLATION) {
			t.Fatalf("setup: read of the held file: %v, want a sharing violation", err)
		}
	}
	wantPlaceAccepted(t, p.folders, mustTrust(t), p.exe, p.exe)
}

// sddlOf returns the owner and the access list of path as SDDL.
func sddlOf(t *testing.T, path string) string {
	t.Helper()
	sd, err := windows.GetNamedSecurityInfo(path, windows.SE_FILE_OBJECT,
		windows.OWNER_SECURITY_INFORMATION|windows.DACL_SECURITY_INFORMATION)
	if err != nil {
		t.Fatalf("security of %s: %v", path, err)
	}
	return sd.String()
}

// placeState is every name below root with its owner, access list and content; a junction is listed, not entered.
func placeState(t *testing.T, root string) map[string]string {
	t.Helper()
	m := map[string]string{}
	err := filepath.WalkDir(root, func(path string, d fs.DirEntry, err error) error {
		if err != nil {
			return err
		}
		state := d.Type().String() + " " + sddlOf(t, path)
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

func TestWindowsPlaceChangesNothing(t *testing.T) {
	u := wintest.Logon(t)
	for _, tc := range []struct {
		name  string
		spoil func(t *testing.T, p testPlace)
		text  string // of the refusal, "" when the place is accepted
	}{
		{"accepted", func(*testing.T, testPlace) {}, ""},
		{"a file of another account", func(t *testing.T, p testPlace) {
			placeOwner(t, placeFile(t, filepath.Join(p.dir, "sub", "f")), placeOther)
		}, "is owned by"},
		{"a right of another account", func(t *testing.T, p testPlace) { placeGrant(t, p.dir, placeOther, "(OI)(CI)M") },
			"may be changed by"},
		{"a junction", func(t *testing.T, p testPlace) { wintest.Junction(t, filepath.Join(p.dir, "j"), p.otherRoot) },
			"is a link"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			p := newTestPlace(t, u)
			placeDir(t, filepath.Join(p.dir, "sub"))
			placeFile(t, filepath.Join(p.otherRoot, "kept"))
			tc.spoil(t, p)
			before := placeState(t, p.root)
			if tc.text == "" {
				wantPlaceAccepted(t, p.folders, mustTrust(t), p.exe, p.exe)
			} else {
				wantPlaceRefused(t, p.folders, mustTrust(t), p.exe, tc.text)
			}
			if after := placeState(t, p.root); !maps.Equal(before, after) {
				t.Errorf("changed: %q -> %q", before, after)
			}
		})
	}
}

func TestWindowsPlaceMissing(t *testing.T) {
	u := wintest.Logon(t)
	p := newTestPlace(t, u)
	trusted := mustTrust(t)
	t.Run("no exe", func(t *testing.T) {
		exe := filepath.Join(p.dir, "none.exe")
		wantPlaceRefused(t, p.folders, trusted, exe, `"`+exe+`" could not be examined: `)
	})
	t.Run("no Program Files", func(t *testing.T) {
		x64 := filepath.Join(p.root, "none")
		wantPlaceRefused(t, programFolders{x64: x64}, trusted, p.exe, `"`+x64+`" could not be examined: `)
	})
}

// The folders are what Windows says, not what the environment of the command says.
func TestWindowsKnownProgramFolders(t *testing.T) {
	want, err := knownProgramFolders()
	if err != nil {
		t.Fatal(err)
	}
	other := t.TempDir()
	for _, name := range []string{"ProgramFiles", "ProgramW6432", "ProgramFiles(x86)"} {
		t.Setenv(name, other)
	}
	got, err := knownProgramFolders()
	if err != nil || got != want {
		t.Fatalf("with another environment: %+v %v, want %+v", got, err, want)
	}
	if !strings.HasSuffix(got.x64, `\Program Files`) || !strings.HasSuffix(got.x86, `\Program Files (x86)`) {
		t.Errorf("folders %+v", got)
	}
	for _, dir := range []string{got.x64, got.x86} {
		if fi, err := os.Stat(dir); err != nil || !fi.IsDir() {
			t.Errorf("%s: %v", dir, err)
		}
	}
}

// A folder made the ordinary way below the real Program Files, with the rights Windows gives it, passes.
func TestWindowsOrdinaryFolderInProgramFiles(t *testing.T) {
	requirePlaceElevated(t)
	folders, err := knownProgramFolders()
	if err != nil {
		t.Fatal(err)
	}
	b := make([]byte, 6)
	if _, err := rand.Read(b); err != nil {
		t.Fatal(err)
	}
	dir := filepath.Join(folders.x64, "its-test-"+hex.EncodeToString(b))
	if err := os.Mkdir(dir, 0o700); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() {
		if err := os.RemoveAll(dir); err != nil {
			t.Logf("cleanup: %v", err)
		}
	})
	if err := os.Mkdir(filepath.Join(dir, "sub"), 0o700); err != nil {
		t.Fatal(err)
	}
	exe := filepath.Join(dir, "agent.exe")
	for _, path := range []string{exe, filepath.Join(dir, "sub", "f")} {
		if err := os.WriteFile(path, []byte("x"), 0o700); err != nil {
			t.Fatal(err)
		}
	}
	for _, path := range []string{folders.x64, dir, exe} {
		t.Logf("%s: %s", path, sddlOf(t, path))
	}
	wantPlaceAccepted(t, folders, mustTrust(t), exe, exe)
}

// testBinaryRefusal: the text of a refusal of the test binary, which does not lie below Program Files.
func testBinaryRefusal(t *testing.T) string {
	t.Helper()
	folders, err := knownProgramFolders()
	if err != nil {
		t.Fatal(err)
	}
	exe, err := os.Executable()
	if err != nil {
		t.Fatal(err)
	}
	return fmt.Sprintf(`\%s" does not lie below "%s"`, filepath.Base(exe), folders.x64)
}

func TestWindowsServicePathRefusesTheTestBinary(t *testing.T) {
	real, err := servicePath()
	if !errors.Is(err, errPlace) || real != "" {
		t.Fatalf("servicePath() = %q, %v; want a refusal", real, err)
	}
	if want := testBinaryRefusal(t); !strings.Contains(err.Error(), want) {
		t.Errorf("err %q, want %q in it", err, want)
	}
}

// InstallService checks before it does anything: the refusal comes from the check, not from the service manager.
func TestWindowsInstallServiceRefusesTheTestBinary(t *testing.T) {
	// Without the check this would register the test binary as the service: only where the machine is thrown away.
	if os.Getenv(wintest.EnvRequire) != "1" {
		t.Skipf("set %s=1 on a machine that is thrown away", wintest.EnvRequire)
	}
	_, err := InstallService()
	if err == nil {
		_ = exec.Command("sc.exe", "stop", ServiceName).Run()
		_ = exec.Command("sc.exe", "delete", ServiceName).Run()
		t.Fatal("InstallService registered the test binary")
	}
	if !errors.Is(err, errPlace) {
		t.Fatalf("InstallService: %v, want a refusal of the place", err)
	}
	if want := testBinaryRefusal(t); !strings.Contains(err.Error(), want) {
		t.Errorf("err %q, want %q in it", err, want)
	}
}
