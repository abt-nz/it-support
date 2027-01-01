// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package ops

// The one command by which an agent unpacks a zip in the protected upload folder. It comes from the relay's own module
// (server/tests/protected_folder_cli.py, op "unpack") and runs as it is: in Windows PowerShell 5.1 in Full and in
// Constrained Language Mode, and as SYSTEM. The helpers and the guard are those of protected_folder_windows_test.go;
// the names start with TestProtectedFolder so that the same CI step runs these tests.

import (
	"archive/zip"
	"bytes"
	"context"
	"crypto/rand"
	"errors"
	"io/fs"
	"maps"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"slices"
	"strings"
	"testing"
	"time"

	"golang.org/x/sys/windows"
	"golang.org/x/sys/windows/registry"
)

const (
	treeDir  = "<dir>"
	treeLink = "<link>"
)

// A folder made below the closed one: the two full-access entries, inherited, and nothing else.
var closedSubfolder = regexp.MustCompile(`^D:(AI)?(\(A;OICIID;FA;;;SY\)\(A;OICIID;FA;;;BA\)|\(A;OICIID;FA;;;BA\)\(A;OICIID;FA;;;SY\))$`)

type zipEntry struct {
	name, data string
	mode       fs.FileMode // 0: an ordinary entry
}

func zipBytes(t *testing.T, entries ...zipEntry) []byte {
	t.Helper()
	var b bytes.Buffer
	w := zip.NewWriter(&b)
	for _, e := range entries {
		h := &zip.FileHeader{Name: e.name, Method: zip.Deflate, Modified: time.Now()}
		if e.mode != 0 {
			h.SetMode(e.mode)
		}
		// a folder has no content; a link's target is stored, as zip tools write it: not every unpacker reads a packed one
		if strings.HasSuffix(e.name, "/") || e.mode&fs.ModeSymlink != 0 {
			h.Method = zip.Store
		}
		f, err := w.CreateHeader(h)
		if err != nil {
			t.Fatal(err)
		}
		if e.data != "" {
			if _, err := f.Write([]byte(e.data)); err != nil {
				t.Fatal(err)
			}
		}
	}
	if err := w.Close(); err != nil {
		t.Fatal(err)
	}
	return b.Bytes()
}

func isReparse(t *testing.T, path string) bool {
	t.Helper()
	p, err := windows.UTF16PtrFromString(path)
	if err != nil {
		t.Fatal(err)
	}
	a, err := windows.GetFileAttributes(p)
	if err != nil {
		t.Fatalf("%s: %v", path, err)
	}
	return a&windows.FILE_ATTRIBUTE_REPARSE_POINT != 0
}

// treeOf is everything below root by its slash path: a file's content, or that it is a folder or a link. A link is not followed.
func treeOf(t *testing.T, root string) map[string]string {
	t.Helper()
	got := map[string]string{}
	err := filepath.WalkDir(root, func(path string, d fs.DirEntry, err error) error {
		if err != nil {
			return err
		}
		if path == root {
			return nil
		}
		rel, err := filepath.Rel(root, path)
		if err != nil {
			return err
		}
		rel = filepath.ToSlash(rel)
		if isReparse(t, path) {
			got[rel] = treeLink
			if d.IsDir() {
				return filepath.SkipDir
			}
			return nil
		}
		if d.IsDir() {
			got[rel] = treeDir
			return nil
		}
		b, err := os.ReadFile(path)
		got[rel] = string(b)
		return err
	})
	if err != nil {
		t.Fatalf("%s: %v", root, err)
	}
	return got
}

func namesIn(t *testing.T, dir string) []string {
	t.Helper()
	entries, err := os.ReadDir(dir)
	if err != nil {
		t.Fatal(err)
	}
	var names []string
	for _, e := range entries {
		names = append(names, e.Name())
	}
	slices.Sort(names)
	return names
}

// wantUnpackedClosed: the new folder and everything in it has only the rights of the closed folder, and no link is there.
func wantUnpackedClosed(t *testing.T, dir string) {
	t.Helper()
	folder := func(path string) {
		if s := securityOf(t, path, windows.DACL_SECURITY_INFORMATION).String(); !closedSubfolder.MatchString(s) {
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
	folder(dir)
	for rel, what := range treeOf(t, dir) {
		path := filepath.Join(dir, filepath.FromSlash(rel))
		switch what {
		case treeLink:
			t.Fatalf("%s is a link", path)
		case treeDir:
			folder(path)
		default:
			wantClosedFile(t, path)
		}
	}
}

// runUnpack runs the relay's command for this zip as support_exec does and returns the exit code, the output and the errors.
func runUnpack(t *testing.T, archive string) (int, string, string) {
	t.Helper()
	var c struct {
		Command string `json:"command"`
	}
	relaySide(t, map[string]any{"op": "unpack", "path": archive}, &c)
	if !strings.Contains(c.Command, archive) {
		t.Fatalf("the command %q does not name %s", c.Command, archive)
	}
	res, err := Exec(context.Background(), ExecRequest{Shell: "powershell", Command: c.Command, RunAs: "system", TimeoutS: 90})
	if err != nil {
		t.Fatal(err)
	}
	code := -1
	if res.ExitCode != nil {
		code = *res.ExitCode
	}
	t.Logf("%s: exit %d, timed out %v, %d ms\n%s%s", filepath.Base(archive), code, res.TimedOut, res.DurationMs, res.Stdout, res.Stderr)
	if res.ExitCode == nil || res.TimedOut {
		t.Fatalf("%s: the command did not end by itself", filepath.Base(archive))
	}
	return code, res.Stdout, res.Stderr
}

func lastLine(s string) string {
	lines := strings.Split(strings.TrimSpace(s), "\n")
	return strings.TrimSpace(lines[len(lines)-1])
}

// wantErrorID: the command ended with exit code 1 and the error that the command itself threw is the one shown.
func wantErrorID(t *testing.T, archive string, code int, stderr, id string) {
	t.Helper()
	if code != 1 || !strings.Contains(stderr, "FullyQualifiedErrorId : "+id) {
		t.Fatalf("%s: exit %d, want 1 with the error %q:\n%s", filepath.Base(archive), code, id, stderr)
	}
}

// wantRunAgain: a failed unpack left nothing in the way, so a good zip of the same name unpacks.
func wantRunAgain(t *testing.T, archive string) {
	t.Helper()
	if err := os.Remove(archive); err != nil {
		t.Fatal(err)
	}
	sendFile(t, archive, zipBytes(t, zipEntry{name: "again.txt", data: "again"}))
	code, out, _ := runUnpack(t, archive)
	if code != 0 || lastLine(out) != archive+".d" {
		t.Fatalf("%s again: exit %d, printed %q", filepath.Base(archive), code, lastLine(out))
	}
	if got := treeOf(t, archive+".d"); !maps.Equal(got, map[string]string{"again.txt": "again"}) {
		t.Fatalf("%s again: unpacked %q", filepath.Base(archive), got)
	}
}

// checkZipUnpack prepares a protected folder, sends zips there through the agent's upload path and unpacks each with the
// relay's command.
func checkZipUnpack(t *testing.T, mode string) {
	t.Helper()
	product, _ := newProduct(t)
	c := folderCmd(t, product)
	v := runFolder(t, c)
	wantPrepared(t, v, c, mode)
	folder, root := v.Path, filepath.Dir(v.Path)
	send := func(name string, data []byte) string { return sendFile(t, filepath.Join(folder, name), data) }

	good := send("good.zip", zipBytes(t,
		zipEntry{name: "tool.exe", data: "MZ test"},
		zipEntry{name: "deep/er/data.txt", data: "deep"},
		zipEntry{name: "empty/", mode: fs.ModeDir | 0o755},
		zipEntry{name: "with space.txt", data: "space"},
		zipEntry{name: "ro.txt", data: "read only", mode: 0o444},
	))
	want := map[string]string{"tool.exe": "MZ test", "deep": treeDir, "deep/er": treeDir, "deep/er/data.txt": "deep",
		"empty": treeDir, "with space.txt": "space", "ro.txt": "read only"}
	unpacked := good + ".d"
	code, out, _ := runUnpack(t, good)
	if code != 0 || lastLine(out) != unpacked {
		t.Fatalf("exit %d, printed %q, want %s", code, lastLine(out), unpacked)
	}
	if got := treeOf(t, unpacked); !maps.Equal(got, want) {
		t.Fatalf("unpacked %q, want %q", got, want)
	}
	wantUnpackedClosed(t, unpacked)

	// the folder is there already: nothing changes
	if code, _, _ := runUnpack(t, good); code != 1 {
		t.Fatalf("the same command again: exit %d", code)
	}
	if got := treeOf(t, unpacked); !maps.Equal(got, want) {
		t.Fatalf("after the second run %q, want %q", got, want)
	}

	// a zip cut in the middle; the content does not compress, so the cut is inside an entry
	noise := make([]byte, 16<<10)
	if _, err := rand.Read(noise); err != nil {
		t.Fatal(err)
	}
	whole := zipBytes(t, zipEntry{name: "noise.bin", data: string(noise)})
	cut := send("cut.zip", whole[:len(whole)/2])
	before := namesIn(t, folder)
	code, _, stderr := runUnpack(t, cut)
	wantErrorID(t, cut, code, stderr, "tar ")
	if got := namesIn(t, folder); !slices.Equal(got, before) {
		t.Fatalf("a cut zip: the session folder has %q, had %q", got, before)
	}
	wantRunAgain(t, cut)

	// names that lead out of the new folder
	outside := t.TempDir()
	slashed := filepath.ToSlash(outside)
	up := send("up.zip", zipBytes(t,
		zipEntry{name: "in.txt", data: "in"},
		zipEntry{name: "../evil.txt", data: "evil"},
		zipEntry{name: `..\evil2.txt`, data: "evil"},
		zipEntry{name: "../../evil3.txt", data: "evil"},
		zipEntry{name: strings.TrimPrefix(slashed, filepath.VolumeName(slashed)) + "/rooted.txt", data: "evil"},
		zipEntry{name: slashed + "/drive.txt", data: "evil"},
	))
	inFolder, inRoot := namesIn(t, folder), namesIn(t, root)
	code, _, _ = runUnpack(t, up)
	now := namesIn(t, folder)
	if code == 0 { // else the new folder is gone too
		now = slices.DeleteFunc(now, func(n string) bool { return n == "up.zip.d" })
	}
	if !slices.Equal(now, inFolder) {
		t.Fatalf("exit %d: the session folder has %q, had %q", code, now, inFolder)
	}
	if got := namesIn(t, root); !slices.Equal(got, inRoot) {
		t.Fatalf("exit %d: the root has %q, had %q", code, got, inRoot)
	}
	if got := namesIn(t, outside); len(got) != 0 {
		t.Fatalf("exit %d: %q was written into %s", code, got, outside)
	}
	if code == 0 {
		wantUnpackedClosed(t, up+".d")
	}

	// links to a folder and to a file outside, with and without a file written through them: the command fails, the new
	// folder is gone and the targets are as they were. With nothing written through the link the unpacker has no second
	// entry to fail on, so what refuses it is the command's own check.
	target := t.TempDir()
	if err := os.Mkdir(filepath.Join(target, "sub"), 0o700); err != nil {
		t.Fatal(err)
	}
	for _, name := range []string{"keep.txt", "sub/deep.txt"} {
		if err := os.WriteFile(filepath.Join(target, filepath.FromSlash(name)), []byte("outside"), 0o600); err != nil {
			t.Fatal(err)
		}
	}
	outsideTree := map[string]string{"keep.txt": "outside", "sub": treeDir, "sub/deep.txt": "outside"}
	dirTo, fileTo := filepath.ToSlash(target)+"/", filepath.ToSlash(filepath.Join(target, "keep.txt"))
	for _, l := range []struct{ name, to, through, id string }{
		{"link.zip", filepath.ToSlash(target), "out/through.txt", "tar "},
		{"dirlink.zip", dirTo, "", "link"},
		{"filelink.zip", fileTo, "", "link"},
	} {
		// the read-only file and the folder are there to be removed too
		entries := []zipEntry{{name: "deep/ro.txt", data: "read only", mode: 0o444}, {name: "out", data: l.to, mode: fs.ModeSymlink | 0o777}}
		if l.through != "" {
			entries = append(entries, zipEntry{name: l.through, data: "through"})
		}
		archive := send(l.name, zipBytes(t, entries...))
		before := namesIn(t, folder)
		code, _, stderr := runUnpack(t, archive)
		if got := treeOf(t, target); !maps.Equal(got, outsideTree) {
			t.Fatalf("%s: exit %d, the target of the link has %q", l.name, code, got)
		}
		wantErrorID(t, archive, code, stderr, l.id)
		if got := namesIn(t, folder); !slices.Equal(got, before) {
			t.Fatalf("%s: the session folder has %q, had %q", l.name, got, before)
		}
		wantRunAgain(t, archive)
	}

	// a name outside ASCII: exactly that name, or a failure
	const name = "\u043e\u0442\u0447\u0451\u0442.txt"
	cyrillic := send("names.zip", zipBytes(t, zipEntry{name: name, data: "report"}))
	before = namesIn(t, folder)
	code, _, _ = runUnpack(t, cyrillic)
	if code == 0 {
		if got := treeOf(t, cyrillic+".d"); !maps.Equal(got, map[string]string{name: "report"}) {
			t.Fatalf("exit 0 and %q, want %q", got, name)
		}
	} else if got := namesIn(t, folder); code != 1 || !slices.Equal(got, before) {
		t.Fatalf("a name outside ASCII: exit %d, the session folder has %q, had %q", code, got, before)
	}

	// what the cleaning of old folders does removes the unpacked folder whole, the read-only file too
	mustRun(t, "cmd.exe", "/d", "/c", "rd", "/s", "/q", unpacked)
	if _, err := os.Lstat(unpacked); !errors.Is(err, os.ErrNotExist) {
		t.Fatalf("%s is still there: %v", unpacked, err)
	}
}

func TestProtectedFolderUnpackFullLanguage(t *testing.T) {
	needFolderRunner(t)
	checkZipUnpack(t, "FullLanguage")
}

func TestProtectedFolderUnpackConstrainedLanguage(t *testing.T) {
	needFolderRunner(t)
	// As TestProtectedFolderConstrainedLanguage: the machine variable, and a proof that the mode is on.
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
	res, err := Exec(context.Background(), ExecRequest{Shell: "powershell", Command: "[string]$ExecutionContext.SessionState.LanguageMode; [IO.File]::Exists('x')", RunAs: "system", TimeoutS: 60})
	if err != nil {
		t.Fatal(err)
	}
	if strings.TrimSpace(res.Stdout) != "ConstrainedLanguage" || res.ExitCode == nil || *res.ExitCode != 1 {
		t.Fatalf("Constrained Language Mode is not on: exit %v, %q, %q", res.ExitCode, res.Stdout, res.Stderr)
	}
	checkZipUnpack(t, "ConstrainedLanguage")
}

// TestProtectedFolderUnpackAsSystem runs itself again as SYSTEM through the task scheduler, as TestProtectedFolderAsSystem does.
func TestProtectedFolderUnpackAsSystem(t *testing.T) {
	if os.Getenv(folderChildEnv) != "" {
		if !isSystem(t) {
			t.Fatal("not SYSTEM")
		}
		checkZipUnpack(t, "FullLanguage")
		t.Log("ran as SYSTEM")
		return
	}
	needFolderRunner(t)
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
	script := strings.Join([]string{"@echo off", "set " + folderEnv + "=1", "set " + folderChildEnv + "=1",
		"set IT_SUPPORT_TEST_PYTHON=" + os.Getenv("IT_SUPPORT_TEST_PYTHON"), `cd /d "` + wd + `"`,
		`"` + exe + `" -test.run=^^TestProtectedFolderUnpackAsSystem$ -test.v > "` + logFile + `" 2>&1`,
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
	if err != nil || strings.TrimSpace(string(code)) != "0" || !bytes.Contains(out, []byte("ran as SYSTEM")) || !bytes.Contains(out, []byte("--- PASS: TestProtectedFolderUnpackAsSystem")) {
		t.Fatalf("the run as SYSTEM: exit %q, %v\n%s", code, err, out)
	}
	t.Logf("%s", out)
}
