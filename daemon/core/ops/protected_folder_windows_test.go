// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package ops

// The relay's real script for the protected upload folder, run by the real Exec
// in Windows PowerShell 5.1. The command and the judgement of its output come
// from the relay's own module (server/tests/protected_folder_cli.py). The tests
// change the machine (a local user, folders under Program Files, two machine
// registry values), so they run only with IT_SUPPORT_TEST_WINDOWS_FOLDER=1: the
// `windows` job of CI, on a runner that is thrown away.

import (
	"bytes"
	"context"
	"crypto/rand"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"runtime"
	"slices"
	"strconv"
	"strings"
	"testing"
	"time"
	"unsafe"

	"github.com/abt-nz/it-support/daemon/core/internal/wintest"
	"github.com/abt-nz/it-support/daemon/core/link"
	"github.com/google/uuid"
	"golang.org/x/sys/windows"
	"golang.org/x/sys/windows/registry"
)

const (
	folderEnv      = "IT_SUPPORT_TEST_WINDOWS_FOLDER"
	folderChildEnv = "IT_SUPPORT_TEST_WINDOWS_FOLDER_CHILD" // set only in the scheduled task
	envKey         = `SYSTEM\CurrentControlSet\Control\Session Manager\Environment`
	versionKey     = `SOFTWARE\Microsoft\Windows\CurrentVersion`
)

type folderCommand struct {
	Root    string `json:"root"`
	Temp    string `json:"temp"`
	Folder  string `json:"folder"`
	Command string `json:"command"`
}

type folderVerdict struct {
	OK      bool     `json:"ok"`
	Path    string   `json:"path"`
	Mode    string   `json:"mode"`
	Removed []string `json:"removed"`
	// The journal's removed= value: "none" is an empty report, "unknown" alone is no readable report.
	RemovedField string `json:"removed_field"`
	Code         string `json:"code"`
	Reason       string `json:"reason"`
	Message      string `json:"message"`
}

func randHex(n int) string {
	b := make([]byte, n)
	_, _ = rand.Read(b)
	return hex.EncodeToString(b)
}

func needFolderRunner(t *testing.T) {
	t.Helper()
	if os.Getenv(folderEnv) != "1" {
		t.Skip(folderEnv + "=1 is not set: this test changes the machine")
	}
	// A PowerShell 7 parent may leave its module path here; the agent's service has none.
	old, had := os.LookupEnv("PSModulePath")
	_ = os.Unsetenv("PSModulePath")
	t.Cleanup(func() {
		if had {
			_ = os.Setenv("PSModulePath", old)
		}
	})
}

func relaySide(t *testing.T, req map[string]any, out any) {
	t.Helper()
	py := os.Getenv("IT_SUPPORT_TEST_PYTHON")
	if py == "" {
		t.Fatal("IT_SUPPORT_TEST_PYTHON is not set")
	}
	in, err := json.Marshal(req)
	if err != nil {
		t.Fatal(err)
	}
	c := exec.Command(py, "-B", filepath.Join("..", "..", "..", "server", "tests", "protected_folder_cli.py"))
	c.Env = append(os.Environ(), "PYTHONUTF8=1")
	c.Stdin = bytes.NewReader(in)
	var errb bytes.Buffer
	c.Stderr = &errb
	b, err := c.Output()
	if err != nil {
		t.Fatalf("the relay module: %v\n%s", err, errb.String())
	}
	if err := json.Unmarshal(b, out); err != nil {
		t.Fatalf("the relay module answered %q: %v", b, err)
	}
}

func folderCmd(t *testing.T, product string, live ...string) folderCommand {
	t.Helper()
	var c folderCommand
	relaySide(t, map[string]any{"op": "command", "product": product, "live": live}, &c)
	return c
}

// runFolder runs c as the relay sends it and returns the relay's judgement.
func runFolder(t *testing.T, c folderCommand) folderVerdict {
	t.Helper()
	res, err := Exec(context.Background(), ExecRequest{Shell: "powershell", Command: c.Command, RunAs: "system", TimeoutS: 90})
	if err != nil {
		t.Fatal(err)
	}
	t.Logf("timed out %v, %d ms\n%s%s", res.TimedOut, res.DurationMs, res.Stdout, res.Stderr)
	var v folderVerdict
	relaySide(t, map[string]any{"op": "judge", "root": c.Root, "temp": c.Temp, "folder": c.Folder,
		"stdout": res.Stdout, "stderr": res.Stderr, "timed_out": res.TimedOut}, &v)
	return v
}

func programFiles(t *testing.T) string {
	t.Helper()
	k, err := registry.OpenKey(registry.LOCAL_MACHINE, versionKey, registry.QUERY_VALUE)
	if err != nil {
		t.Fatal(err)
	}
	defer k.Close()
	s, _, err := k.GetStringValue("ProgramFilesDir")
	if err != nil {
		t.Fatal(err)
	}
	return s
}

// newProduct is a brand name of this test only; its folder goes at the end.
func newProduct(t *testing.T) (product, root string) {
	t.Helper()
	product = "it-support CI " + randHex(4)
	root = filepath.Join(programFiles(t), product+" Uploads")
	t.Cleanup(func() { _ = exec.Command(system32("cmd.exe"), "/d", "/c", "rd", "/s", "/q", root).Run() })
	return product, root
}

func mustRun(t *testing.T, name string, args ...string) {
	t.Helper()
	if out, err := exec.Command(system32(name), args...).CombinedOutput(); err != nil {
		t.Fatalf("%s %q: %v\n%s", name, args, err, out)
	}
}

func icacls(t *testing.T, args ...string) { t.Helper(); mustRun(t, "icacls.exe", args...) }

func securityOf(t *testing.T, path string, what windows.SECURITY_INFORMATION) *windows.SECURITY_DESCRIPTOR {
	t.Helper()
	sd, err := windows.GetNamedSecurityInfo(path, windows.SE_FILE_OBJECT, what)
	if err != nil {
		t.Fatalf("%s: %v", path, err)
	}
	return sd
}

func sddlOf(t *testing.T, path string) string {
	t.Helper()
	return securityOf(t, path, windows.OWNER_SECURITY_INFORMATION|windows.DACL_SECURITY_INFORMATION).String()
}

var (
	closedFolder = regexp.MustCompile(`^O:(SY|BA)D:P(AI)?(\(A;OICI;FA;;;SY\)\(A;OICI;FA;;;BA\)|\(A;OICI;FA;;;BA\)\(A;OICI;FA;;;SY\))$`)
	closedFile   = regexp.MustCompile(`^D:(AI)?(\(A;ID;FA;;;SY\)\(A;ID;FA;;;BA\)|\(A;ID;FA;;;BA\)\(A;ID;FA;;;SY\))$`)
)

func wantPrepared(t *testing.T, v folderVerdict, c folderCommand, mode string) {
	t.Helper()
	want := filepath.Join(programFiles(t), c.Root, c.Folder)
	if !v.OK || v.Path != want || v.Mode != mode {
		t.Fatalf("verdict %+v, want %s in %s", v, want, mode)
	}
	if len(v.Removed) != 0 || v.RemovedField != "none" { // nothing old to clean: the report is there and empty
		t.Fatalf("verdict %+v, want an empty removal report", v)
	}
	for _, p := range []string{want, filepath.Dir(want)} { // looked at without the script
		if s := sddlOf(t, p); !closedFolder.MatchString(s) {
			t.Fatalf("%s: %s", p, s)
		}
	}
	if _, err := os.Lstat(filepath.Join(programFiles(t), c.Temp)); !errors.Is(err, os.ErrNotExist) {
		t.Fatalf("the temporary folder is still there: %v", err)
	}
}

func wantRefused(t *testing.T, v folderVerdict, reason string) {
	t.Helper()
	if v.OK || v.Code != "protected_folder_refused" || v.Reason != reason {
		t.Fatalf("verdict %+v, want refused: %s", v, reason)
	}
	if v.RemovedField != "none" { // the script stopped before the cleaning and still reports
		t.Fatalf("verdict %+v, want an empty removal report", v)
	}
}

// wantClosedFile: the rights a file gets from the closed folder, and as its owner
// SYSTEM, Administrators or the user of this process (the agent's service is SYSTEM).
func wantClosedFile(t *testing.T, path string) {
	t.Helper()
	if s := securityOf(t, path, windows.DACL_SECURITY_INFORMATION).String(); !closedFile.MatchString(s) {
		t.Fatalf("%s: %s", path, s)
	}
	owner, _, err := securityOf(t, path, windows.OWNER_SECURITY_INFORMATION).Owner()
	if err != nil {
		t.Fatalf("%s: %v", path, err)
	}
	me, err := windows.GetCurrentProcessToken().GetTokenUser()
	if err != nil {
		t.Fatal(err)
	}
	if !owner.IsWellKnown(windows.WinLocalSystemSid) && !owner.IsWellKnown(windows.WinBuiltinAdministratorsSid) && !owner.Equals(me.User.Sid) {
		t.Fatalf("%s: owner %s", path, owner)
	}
}

// isSystem reports whether this process is SYSTEM, as the agent's service is. Only SYSTEM can take the token of the
// signed-in user; a run as administrator uploads with its own rights, like a quick run.
func isSystem(t *testing.T) bool {
	t.Helper()
	u, err := windows.GetCurrentProcessToken().GetTokenUser()
	if err != nil {
		t.Fatal(err)
	}
	return u.User.Sid.IsWellKnown(windows.WinLocalSystemSid)
}

// sendFile sends data through the agent's real upload path.
func sendFile(t *testing.T, dest string, data []byte) string {
	t.Helper()
	u := NewUploads()
	id := uuid.New()
	sum := sha256.Sum256(data)
	type end struct {
		path string
		err  error
	}
	done := make(chan end, 1)
	if err := u.Begin(context.Background(), PutRequest{TransferID: id.String(), Path: dest, Size: int64(len(data)), SHA256: hex.EncodeToString(sum[:]), Self: !isSystem(t)},
		func(p string, err error) { done <- end{p, err} }); err != nil {
		t.Fatal(err)
	}
	frame, err := link.EncodeChunk([16]byte(id), 0, data, true)
	if err != nil {
		t.Fatal(err)
	}
	u.Feed(frame)
	select {
	case e := <-done:
		if e.err != nil {
			t.Fatal(e.err)
		}
		return e.path
	case <-time.After(30 * time.Second):
		t.Fatal("the upload did not end")
		return ""
	}
}

// prepareAndUpload is the whole way of one upload: a stock Program Files, a new
// root, a second session on the existing root, a file and its rights.
func prepareAndUpload(t *testing.T, product, mode string) (folder, file string) {
	t.Helper()
	first := folderCmd(t, product)
	wantPrepared(t, runFolder(t, first), first, mode)
	second := folderCmd(t, product, first.Folder)
	v := runFolder(t, second)
	wantPrepared(t, v, second, mode)
	file = sendFile(t, filepath.Join(v.Path, "tool.exe"), []byte("MZ test"))
	if file != filepath.Join(v.Path, "tool.exe") {
		t.Fatalf("the agent named %q", file)
	}
	wantClosedFile(t, file)
	return v.Path, file
}

func TestProtectedFolderFullLanguage(t *testing.T) {
	needFolderRunner(t)
	product, root := newProduct(t)
	folder, file := prepareAndUpload(t, product, "FullLanguage")
	checkStandardUser(t, root, folder, file)
}

func TestProtectedFolderConstrainedLanguage(t *testing.T) {
	needFolderRunner(t)
	// Windows PowerShell reads this variable from the machine's registry at its start; the process environment does not count.
	k, err := registry.OpenKey(registry.LOCAL_MACHINE, envKey, registry.SET_VALUE)
	if err != nil {
		t.Fatal(err)
	}
	defer k.Close()
	if err := k.SetStringValue("__PSLockdownPolicy", "4"); err != nil {
		t.Fatal(err)
	}
	defer func() {
		if err := k.DeleteValue("__PSLockdownPolicy"); err != nil {
			t.Errorf("the machine variable stays: %v", err)
		}
	}()
	// The mode is real, not only named: a .NET call must fail. The script's own line names the mode of its own run.
	res, err := Exec(context.Background(), ExecRequest{Shell: "powershell", Command: "[string]$ExecutionContext.SessionState.LanguageMode; [IO.File]::Exists('x')", RunAs: "system", TimeoutS: 60})
	if err != nil {
		t.Fatal(err)
	}
	if strings.TrimSpace(res.Stdout) != "ConstrainedLanguage" || res.ExitCode == nil || *res.ExitCode != 1 {
		t.Fatalf("Constrained Language Mode is not on: exit %v, %q, %q", res.ExitCode, res.Stdout, res.Stderr)
	}
	product, _ := newProduct(t)
	prepareAndUpload(t, product, "ConstrainedLanguage")
	checkCleaning(t)
}

// TestProtectedFolderAsSystem runs itself again as SYSTEM through the task scheduler.
func TestProtectedFolderAsSystem(t *testing.T) {
	if product := os.Getenv(folderChildEnv); product != "" {
		u, err := windows.GetCurrentProcessToken().GetTokenUser()
		if err != nil || !u.User.Sid.IsWellKnown(windows.WinLocalSystemSid) {
			t.Fatalf("not SYSTEM: %v", err)
		}
		prepareAndUpload(t, product, "FullLanguage")
		t.Log("ran as SYSTEM")
		return
	}
	needFolderRunner(t)
	product, _ := newProduct(t)
	exe, err := os.Executable()
	if err != nil {
		t.Fatal(err)
	}
	wd, err := os.Getwd()
	if err != nil {
		t.Fatal(err)
	}
	dir := t.TempDir()
	logFile, codeFile, batch := filepath.Join(dir, "log.txt"), filepath.Join(dir, "code.txt"), filepath.Join(dir, "run.cmd")
	script := strings.Join([]string{"@echo off", "set " + folderEnv + "=1", "set " + folderChildEnv + "=" + product,
		"set IT_SUPPORT_TEST_PYTHON=" + os.Getenv("IT_SUPPORT_TEST_PYTHON"), `cd /d "` + wd + `"`,
		`"` + exe + `" -test.run=^^TestProtectedFolderAsSystem$ -test.v > "` + logFile + `" 2>&1`,
		`> "` + codeFile + `.new" echo %errorlevel%`, // redirect first: "echo 0> file" would redirect handle 0
		`move /y "` + codeFile + `.new" "` + codeFile + `" >nul`, ""}, "\r\n")
	if err := os.WriteFile(batch, []byte(script), 0o600); err != nil {
		t.Fatal(err)
	}
	task := "it-support-ci-" + randHex(4)
	mustRun(t, "schtasks.exe", "/create", "/tn", task, "/tr", `cmd.exe /d /c "`+batch+`"`, "/sc", "once", "/st", "00:00", "/ru", "SYSTEM", "/rl", "HIGHEST", "/f")
	defer func() { _ = exec.Command(system32("schtasks.exe"), "/delete", "/tn", task, "/f").Run() }()
	mustRun(t, "schtasks.exe", "/run", "/tn", task)
	var code []byte
	for end := time.Now().Add(4 * time.Minute); time.Now().Before(end); time.Sleep(time.Second) {
		if code, err = os.ReadFile(codeFile); err == nil {
			break
		}
	}
	out, _ := os.ReadFile(logFile)
	if err != nil || strings.TrimSpace(string(code)) != "0" || !bytes.Contains(out, []byte("ran as SYSTEM")) || !bytes.Contains(out, []byte("--- PASS: TestProtectedFolderAsSystem")) {
		t.Fatalf("the run as SYSTEM: exit %q, %v\n%s", code, err, out)
	}
	t.Logf("%s", out)
}

// With a user signed in, the prepared folder lies outside every profile: the service writes there, the file gets the
// folder's closed rights, and the longest name the relay makes fits. A folder that is no longer the prepared one but
// leads elsewhere is refused.
func TestProtectedFolderWithAUserSignedIn(t *testing.T) {
	needFolderRunner(t)
	p := newWinPC(t)
	product, _ := newProduct(t)
	c := folderCmd(t, product)
	v := runFolder(t, c)
	wantPrepared(t, v, c, "FullLanguage")

	long := strings.Repeat("n", 196) + ".exe" // FILE_NAME_MAX of the relay's protected_folder.py
	for _, name := range []string{"tool.exe", long} {
		dest := filepath.Join(v.Path, name)
		if got := p.mustPut(PutRequest{Path: dest}, "MZ test"); got != dest {
			t.Fatalf("the agent named %q, want %q", got, dest)
		}
		winHolds(t, dest, "MZ test")
		p.ownedByUser(dest, false)
		wantClosedFile(t, dest)
		if err := p.user.Do(t, func() error { return os.WriteFile(dest, []byte("x"), 0o600) }); !errors.Is(err, os.ErrPermission) {
			t.Fatalf("the signed-in user, overwriting %s: %v", name, err)
		}
	}
	winNames(t, v.Path, long, "tool.exe")

	if err := os.Rename(v.Path, v.Path+"-moved"); err != nil {
		t.Fatal(err)
	}
	wintest.Junction(t, v.Path, p.desktop)
	_, err := p.put(PutRequest{Path: filepath.Join(v.Path, "tool.exe")}, "MZ test")
	if Code(err) != "path_redirected" || p.u.Pending() != 0 {
		t.Fatalf("%v, pending %d", err, p.u.Pending())
	}
	winNames(t, p.desktop)
}

func TestProtectedFolderCleaning(t *testing.T) {
	needFolderRunner(t)
	checkCleaning(t)
}

func makeOld(t *testing.T, dir string) {
	t.Helper()
	p, err := windows.UTF16PtrFromString(dir)
	if err != nil {
		t.Fatal(err)
	}
	h, err := windows.CreateFile(p, windows.FILE_WRITE_ATTRIBUTES, windows.FILE_SHARE_READ|windows.FILE_SHARE_WRITE|windows.FILE_SHARE_DELETE, nil,
		windows.OPEN_EXISTING, windows.FILE_FLAG_BACKUP_SEMANTICS, 0)
	if err != nil {
		t.Fatal(err)
	}
	defer windows.CloseHandle(h)
	ft := windows.NsecToFiletime(time.Now().Add(-8 * 24 * time.Hour).UnixNano())
	if err := windows.SetFileTime(h, &ft, nil, nil); err != nil {
		t.Fatal(err)
	}
}

func checkCleaning(t *testing.T) {
	t.Helper()
	product, root := newProduct(t)
	first := folderCmd(t, product)
	if v := runFolder(t, first); !v.OK {
		t.Fatalf("%+v", v)
	}
	outside := t.TempDir()
	keep := filepath.Join(outside, "keep.txt")
	if err := os.WriteFile(keep, []byte("keep"), 0o600); err != nil {
		t.Fatal(err)
	}
	folder := func(name string, old bool) string {
		d := filepath.Join(root, name)
		if err := os.Mkdir(d, 0o700); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(filepath.Join(d, "a.txt"), []byte("a"), 0o600); err != nil {
			t.Fatal(err)
		}
		if old {
			makeOld(t, d)
		}
		return d
	}
	name := func() string { return "u_" + randHex(8) }
	goneName, halfName, liveName, busyName := name(), name(), name(), name()
	gone := folder(goneName, false)
	mustRun(t, "cmd.exe", "/d", "/c", "mklink", "/J", filepath.Join(gone, "link"), outside)
	makeOld(t, gone)
	half := folder(halfName+".old", true) // a deletion that was cut short
	live, busy, young, foreign := folder(liveName, true), folder(busyName, true), folder(name(), false), folder("notes", true)
	p, _ := windows.UTF16PtrFromString(filepath.Join(busy, "a.txt"))
	h, err := windows.CreateFile(p, windows.GENERIC_READ, windows.FILE_SHARE_READ, nil, windows.OPEN_EXISTING, 0, 0)
	if err != nil {
		t.Fatal(err)
	}
	defer windows.CloseHandle(h)

	v := runFolder(t, folderCmd(t, product, first.Folder, liveName))
	slices.Sort(v.Removed)
	want := []string{goneName, halfName}
	slices.Sort(want)
	if !v.OK || !slices.Equal(v.Removed, want) {
		t.Fatalf("verdict %+v, want removed %v", v, want)
	}
	// a folder in use is skipped, not a stop in the middle: nothing is unknown
	named := strings.Split(v.RemovedField, ",")
	slices.Sort(named)
	if !slices.Equal(named, want) {
		t.Fatalf("removed_field %q, want %v", v.RemovedField, want)
	}
	for _, d := range []string{gone, gone + ".old", half} {
		if _, err := os.Lstat(d); !errors.Is(err, os.ErrNotExist) {
			t.Errorf("%s is still there: %v", d, err)
		}
	}
	for _, d := range []string{live, busy, young, foreign, filepath.Join(root, first.Folder)} {
		if _, err := os.Lstat(d); err != nil {
			t.Errorf("%s: %v", d, err)
		}
	}
	if b, err := os.ReadFile(keep); err != nil || string(b) != "keep" {
		t.Errorf("the folder behind the link was touched: %q, %v", b, err)
	}
}

// oldFolders makes a root with n folders old enough to be cleaned.
func oldFolders(t *testing.T, n int) (product, root string, names []string) {
	t.Helper()
	product, root = newProduct(t)
	if v := runFolder(t, folderCmd(t, product)); !v.OK {
		t.Fatalf("%+v", v)
	}
	for range n {
		name := "u_" + randHex(8)
		d := filepath.Join(root, name)
		if err := os.Mkdir(d, 0o700); err != nil {
			t.Fatal(err)
		}
		makeOld(t, d)
		names = append(names, name)
	}
	return product, root, names
}

// The limit of 20 folders is not a stop in the middle: the report names all 20 and nothing is unknown.
func TestProtectedFolderTwentyAtMost(t *testing.T) {
	needFolderRunner(t)
	product, _, names := oldFolders(t, 21)
	v := runFolder(t, folderCmd(t, product))
	if !v.OK || len(v.Removed) != 20 || v.RemovedField != strings.Join(v.Removed, ",") {
		t.Fatalf("%+v", v)
	}
	for _, n := range v.Removed {
		if !slices.Contains(names, n) {
			t.Fatalf("%s was not one of the old folders", n)
		}
	}
}

// A cleaning that stops in the middle. A function goes before a cmdlet of the
// same name, so a line in front of the relay's command makes the real script fail there.
func TestProtectedFolderStoppedCleaning(t *testing.T) {
	needFolderRunner(t)
	// Test-Path of a deleted folder fails on the given call: that folder's outcome is not known.
	lost := func(call int) string {
		return "function Test-Path{ param([string]$LiteralPath) if($LiteralPath -like '*.old'){ $global:injected++; if($global:injected -eq " +
			strconv.Itoa(call) + "){ throw 'injected' } }; Microsoft.PowerShell.Management\\Test-Path -LiteralPath $LiteralPath }\n"
	}
	for _, c := range []struct {
		name, shim    string
		folders, want int // old folders, and names the report must have; 0: no report
	}{
		{"the listing fails", "function Get-ChildItem{ throw 'injected' }\n", 1, 0},
		{"the only outcome is lost", lost(1), 1, 0},
		{"one outcome is lost after a removal", lost(2), 2, 1},
	} {
		t.Run(c.name, func(t *testing.T) {
			product, root, names := oldFolders(t, c.folders)
			cmd := folderCmd(t, product)
			cmd.Command = c.shim + cmd.Command
			v := runFolder(t, cmd)
			if !v.OK {
				t.Fatalf("%+v", v)
			}
			if c.want == 0 {
				if len(v.Removed) != 0 || v.RemovedField != "unknown" { // never an empty report
					t.Fatalf("verdict %+v, want no report", v)
				}
				return
			}
			if len(v.Removed) != c.want || v.RemovedField != strings.Join(v.Removed, ",") {
				t.Fatalf("verdict %+v, want %d removed", v, c.want)
			}
			for _, n := range v.Removed {
				if _, err := os.Lstat(filepath.Join(root, n)); !slices.Contains(names, n) || !errors.Is(err, os.ErrNotExist) {
					t.Fatalf("%s is named and was not removed: %v", n, err)
				}
			}
		})
	}
}

func TestProtectedFolderConcurrentAndInterrupted(t *testing.T) {
	needFolderRunner(t)
	product, _ := newProduct(t)
	// What a run killed before its move leaves behind: a closed temporary folder with the closed root still inside.
	cut := folderCmd(t, product)
	left := filepath.Join(programFiles(t), cut.Temp)
	if err := os.MkdirAll(filepath.Join(left, cut.Root), 0o700); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = exec.Command(system32("cmd.exe"), "/d", "/c", "rd", "/s", "/q", left).Run() })
	for _, p := range []string{filepath.Join(left, cut.Root), left} {
		icacls(t, p, "/inheritance:r", "/grant:r", "*S-1-5-18:(OI)(CI)F", "*S-1-5-32-544:(OI)(CI)F")
		icacls(t, p, "/setowner", "*S-1-5-32-544")
	}
	type run struct {
		c   folderCommand
		res ExecResult
		err error
	}
	runs := make(chan run, 2)
	for range 2 {
		c := folderCmd(t, product)
		go func() {
			res, err := Exec(context.Background(), ExecRequest{Shell: "powershell", Command: c.Command, RunAs: "system", TimeoutS: 90})
			runs <- run{c, res, err}
		}()
	}
	for range 2 {
		r := <-runs
		if r.err != nil {
			t.Fatal(r.err)
		}
		var v folderVerdict
		relaySide(t, map[string]any{"op": "judge", "root": r.c.Root, "temp": r.c.Temp, "folder": r.c.Folder,
			"stdout": r.res.Stdout, "stderr": r.res.Stderr, "timed_out": r.res.TimedOut}, &v)
		wantPrepared(t, v, r.c, "FullLanguage")
	}
}

func TestProtectedFolderRefusals(t *testing.T) {
	needFolderRunner(t)
	me, err := windows.GetCurrentProcessToken().GetTokenUser()
	if err != nil {
		t.Fatal(err)
	}
	for _, c := range []struct {
		name, reason string
		spoil        func(t *testing.T, root string)
	}{
		{"owner", "owner", func(t *testing.T, root string) { icacls(t, root, "/setowner", "*"+me.User.Sid.String()) }},
		{"extra entry", "rights", func(t *testing.T, root string) { icacls(t, root, "/grant", "*S-1-5-32-545:(OI)(CI)RX") }},
		{"inherited entries", "rights", func(t *testing.T, root string) { icacls(t, root, "/inheritance:e") }},
		{"link", "link", func(t *testing.T, root string) {
			mustRun(t, "cmd.exe", "/d", "/c", "rd", "/s", "/q", root)
			mustRun(t, "cmd.exe", "/d", "/c", "mklink", "/J", root, t.TempDir())
			t.Cleanup(func() { _ = os.Remove(root) })
		}},
		{"file", "not_a_folder", func(t *testing.T, root string) {
			mustRun(t, "cmd.exe", "/d", "/c", "rd", "/s", "/q", root)
			if err := os.WriteFile(root, nil, 0o600); err != nil {
				t.Fatal(err)
			}
			t.Cleanup(func() { _ = os.Remove(root) })
		}},
	} {
		t.Run(c.name, func(t *testing.T) {
			product, root := newProduct(t)
			if v := runFolder(t, folderCmd(t, product)); !v.OK {
				t.Fatalf("%+v", v)
			}
			c.spoil(t, root)
			next := folderCmd(t, product)
			wantRefused(t, runFolder(t, next), c.reason)
			if _, err := os.Lstat(filepath.Join(root, next.Folder)); !errors.Is(err, os.ErrNotExist) {
				t.Fatalf("a folder was made in a refused root: %v", err)
			}
		})
	}
}

// TestProtectedFolderProgramFiles points the machine at another Program Files,
// whose rights the test may change.
func TestProtectedFolderProgramFiles(t *testing.T) {
	needFolderRunner(t)
	base := `C:\it-support-ci-` + randHex(4)
	dir := base + `\Programs`
	if err := os.MkdirAll(dir, 0o700); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = exec.Command(system32("cmd.exe"), "/d", "/c", "rd", "/s", "/q", base).Run() })
	point := func(t *testing.T, to string) {
		old := programFiles(t)
		k, err := registry.OpenKey(registry.LOCAL_MACHINE, versionKey, registry.SET_VALUE)
		if err != nil {
			t.Fatal(err)
		}
		if err := k.SetStringValue("ProgramFilesDir", to); err != nil {
			t.Fatal(err)
		}
		t.Cleanup(func() {
			if err := k.SetStringValue("ProgramFilesDir", old); err != nil {
				t.Errorf("ProgramFilesDir stays changed: %v", err)
			}
			_ = k.Close()
		})
	}
	stock := func(t *testing.T) {
		icacls(t, dir, "/remove:g", "*S-1-5-32-545") // what an earlier case granted
		icacls(t, dir, "/inheritance:r", "/grant:r", "*S-1-5-18:(OI)(CI)F", "*S-1-5-32-544:(OI)(CI)F", "*S-1-5-32-545:(OI)(CI)RX", "*S-1-3-0:(OI)(CI)(IO)F")
		icacls(t, dir, "/setowner", "*S-1-5-32-544")
	}
	for _, c := range []struct {
		name, reason string
		spoil        func(t *testing.T) string // returns the folder to use
	}{
		{"like the stock one", "", func(*testing.T) string { return dir }},
		{"users may write", "foreign_writer", func(t *testing.T) string { icacls(t, dir, "/grant", "*S-1-5-32-545:(WD,AD)"); return dir }},
		{"users may write in what is made there", "foreign_writer", func(t *testing.T) string {
			icacls(t, dir, "/grant", "*S-1-5-32-545:(OI)(CI)(IO)M")
			return dir
		}},
		{"link", "link", func(t *testing.T) string {
			mustRun(t, "cmd.exe", "/d", "/c", "mklink", "/J", base+`\Link`, dir)
			return base + `\Link`
		}},
		{"a path that is not the folder it names", "program_files:unexpected_path", func(*testing.T) string { return dir + `\..\Programs` }},
	} {
		t.Run(c.name, func(t *testing.T) {
			stock(t)
			point(t, c.spoil(t))
			cmd := folderCmd(t, "it-support CI "+randHex(4)) // a root of an earlier case does not count
			v := runFolder(t, cmd)
			if c.reason == "" {
				wantPrepared(t, v, cmd, "FullLanguage")
				return
			}
			if strings.HasPrefix(c.reason, "program_files:") { // the script stops before it makes anything
				if v.OK || v.Code != "protected_folder_failed" || v.Reason != c.reason {
					t.Fatalf("verdict %+v, want failed: %s", v, c.reason)
				}
				if v.RemovedField != "none" {
					t.Fatalf("verdict %+v, want an empty removal report", v)
				}
				if _, err := os.Lstat(filepath.Join(dir, cmd.Root)); !errors.Is(err, os.ErrNotExist) {
					t.Fatalf("a root was made: %v", err)
				}
				return
			}
			wantRefused(t, v, c.reason)
		})
	}
}

var procLogonUser = windows.NewLazySystemDLL("advapi32.dll").NewProc("LogonUserW")

// checkStandardUser: an ordinary local user can neither read nor write there.
func checkStandardUser(t *testing.T, root, folder, file string) {
	t.Helper()
	user, pass := "itsup"+randHex(4), "aA1!"+randHex(5) // 14 characters: `net user` asks a question about a longer one
	mustRun(t, "net.exe", "user", user, pass, "/add")
	defer func() { _ = exec.Command(system32("net.exe"), "user", user, "/delete").Run() }()
	open := t.TempDir()
	icacls(t, open, "/grant", user+":(OI)(CI)M")
	own := filepath.Join(open, "mine.txt")

	u16 := func(s string) *uint16 {
		p, err := windows.UTF16PtrFromString(s)
		if err != nil {
			t.Fatal(err)
		}
		return p
	}
	var tok windows.Token
	const logonNetwork, providerDefault = 3, 0 // an impersonation token of the user
	if r, _, err := procLogonUser.Call(uintptr(unsafe.Pointer(u16(user))), uintptr(unsafe.Pointer(u16("."))), uintptr(unsafe.Pointer(u16(pass))),
		logonNetwork, providerDefault, uintptr(unsafe.Pointer(&tok))); r == 0 {
		t.Fatalf("LogonUser: %v", err)
	}
	defer tok.Close()

	runtime.LockOSThread()
	defer runtime.UnlockOSThread()
	if err := windows.SetThreadToken(nil, tok); err != nil {
		t.Fatal(err)
	}
	got := map[string]error{}
	_, got["list the root"] = os.ReadDir(root)
	_, got["list the folder"] = os.ReadDir(folder)
	_, got["read the file"] = os.ReadFile(file)
	got["write a new file"] = os.WriteFile(filepath.Join(folder, "new.dll"), []byte("x"), 0o600)
	got["overwrite the file"] = os.WriteFile(file, []byte("x"), 0o600)
	got["make a folder"] = os.Mkdir(filepath.Join(root, "new"), 0o700)
	got["rename the file"] = os.Rename(file, file+"2")
	got["rename the folder"] = os.Rename(folder, folder+"2")
	got["rename the root"] = os.Rename(root, root+"2")
	got["delete the file"] = os.Remove(file)
	_, listErr := os.ReadDir(filepath.Dir(root)) // the token works: these two must succeed
	writeErr := os.WriteFile(own, []byte("x"), 0o600)
	if err := windows.RevertToSelf(); err != nil {
		panic(err) // the thread must not go on as that user
	}
	if listErr != nil || writeErr != nil {
		t.Fatalf("the user's own rights do not work: %v, %v", listErr, writeErr)
	}
	for what, err := range got {
		if !errors.Is(err, os.ErrPermission) {
			t.Errorf("an ordinary user, %s: %v", what, err)
		}
	}
}
