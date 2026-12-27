// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build windows

package ops

import (
	"context"
	"encoding/json"
	"errors"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"

	"github.com/abt-nz/it-support/daemon/core/link"
	"github.com/google/uuid"
	"golang.org/x/sys/windows"
)

const notLocalText = `give a local path with a drive letter, such as C:\folder\file; network paths, device paths and reserved device names are refused`

// readRefused asserts that listing, checking and sending path each answer code, with nothing sent; it returns the three messages.
func readRefused(t *testing.T, path, code string) []string {
	t.Helper()
	_, _, listErr := List(path)
	_, _, _, getErr := PrepareGet(path, 0)
	sent := 0
	sendErr := StreamGet(context.Background(), path, 1, uuid.NewString(), func([]byte) error { sent++; return nil })
	var out []string
	for i, err := range []error{listErr, getErr, sendErr} {
		var e *Error
		if !errors.As(err, &e) || e.Code != code {
			t.Errorf("%s(%q) = %v, want %s", []string{"List", "PrepareGet", "StreamGet"}[i], path, err, code)
			continue
		}
		out = append(out, e.Msg)
	}
	if sent != 0 {
		t.Errorf("StreamGet(%q) sent %d frames", path, sent)
	}
	return out
}

// readWorks asserts that the file of dir is listed, checked and sent whole.
func readWorks(t *testing.T, dir, name, content string) {
	t.Helper()
	entries, _, err := List(dir)
	if err != nil || len(entries) != 1 || entries[0].Name != name || entries[0].Size != int64(len(content)) {
		t.Fatalf("List(%q) = %v, %v", dir, entries, err)
	}
	clean, n, s, err := PrepareGet(dir+`\`+name, 0)
	if err != nil || n != int64(len(content)) || s != sum([]byte(content)) {
		t.Fatalf("PrepareGet in %q = %q, %d, %v", dir, clean, n, err)
	}
	var got []byte
	err = StreamGet(context.Background(), clean, n, uuid.NewString(), func(frame []byte) error {
		c, err := link.DecodeChunk(frame)
		got = append(got, c.Data...)
		return err
	})
	if err != nil || string(got) != content {
		t.Fatalf("StreamGet in %q = %q, %v", dir, got, err)
	}
}

// oneFile is a new folder that holds one file, data.txt.
func oneFile(t *testing.T) (dir, file string) {
	t.Helper()
	dir = t.TempDir()
	file = filepath.Join(dir, "data.txt")
	if err := os.WriteFile(file, []byte("hello"), 0o600); err != nil {
		t.Fatal(err)
	}
	return dir, file
}

// withDriveType answers every drive with *kind until the test ends; it returns the roots that were asked about.
func withDriveType(t *testing.T, kind *uint32) *[]string {
	t.Helper()
	saved := driveType
	t.Cleanup(func() { driveType = saved })
	var roots []string
	driveType = func(root string) uint32 {
		roots = append(roots, root)
		return *kind
	}
	return &roots
}

// The table of the text rule (the relay's too): every refused string stops before the drive is asked about.
func TestWindowsReadRefusesPathsThatAreNotLocal(t *testing.T) {
	b, err := os.ReadFile(filepath.Join("..", "..", "..", "server", "tests", "vectors", "local_paths_v1.json"))
	if err != nil {
		t.Fatal(err)
	}
	var table struct{ Refused []string }
	if err := json.Unmarshal(b, &table); err != nil || len(table.Refused) == 0 {
		t.Fatal(len(table.Refused), err)
	}
	kind := uint32(windows.DRIVE_FIXED)
	asked := withDriveType(t, &kind)
	for _, p := range table.Refused {
		for _, msg := range readRefused(t, p, "bad_request") {
			if msg != notLocalText {
				t.Errorf("%q: %q", p, msg)
			}
		}
	}
	if len(*asked) != 0 {
		t.Errorf("the drive was asked about: %q", *asked)
	}
}

// Share and device forms of a file and a folder that exist: what would open is refused too.
func TestWindowsReadRefusesShareAndDeviceForms(t *testing.T) {
	dir, file := oneFile(t)
	for _, p := range []string{dir, file} {
		volume := filepath.VolumeName(p) // "C:"
		share := `\\localhost\` + volume[:1] + `$` + p[len(volume):]
		if _, err := os.Stat(share); err != nil {
			t.Fatal(err)
		}
		for _, form := range []string{share, filepath.ToSlash(share), `\\?\` + p, `\\.\` + p, `\??\` + p, `\\?\UNC\` + share[2:]} {
			readRefused(t, form, "bad_request")
		}
	}
}

func TestWindowsReadByDriveType(t *testing.T) {
	dir, file := oneFile(t)
	missing := filepath.Join(dir, "missing")
	letter := filepath.VolumeName(dir)[:1]
	var kind uint32
	asked := withDriveType(t, &kind)
	for _, kind = range []uint32{windows.DRIVE_FIXED, windows.DRIVE_REMOVABLE, windows.DRIVE_CDROM, windows.DRIVE_RAMDISK} {
		readWorks(t, dir, "data.txt", "hello")
	}
	for _, root := range *asked {
		if !strings.EqualFold(root, letter+`:\`) {
			t.Fatalf("asked about %q, want the root of drive %s", root, letter)
		}
	}
	if len(*asked) == 0 {
		t.Fatal("the drive type was never asked for")
	}

	kind = windows.DRIVE_NO_ROOT_DIR
	for _, p := range []string{dir, file} {
		for _, msg := range readRefused(t, p, "not_found") {
			if msg != "no such drive" {
				t.Errorf("%q", msg)
			}
		}
	}

	want := "give a local path: drive " + letter + ": is not one of the PC's own drives (only fixed, removable, CD-ROM and RAM disks are read)"
	for _, kind = range []uint32{windows.DRIVE_REMOTE, windows.DRIVE_UNKNOWN, 7} {
		// a path that does not exist is refused the same way: nothing was opened to find out
		for _, p := range []string{dir, file, missing} {
			for _, msg := range readRefused(t, p, "bad_request") {
				if !strings.EqualFold(msg, want) {
					t.Errorf("type %d: %q, want %q", kind, msg, want)
				}
			}
		}
	}
}

// Uploads do not ask what the drive is.
func TestWindowsUploadDoesNotCheckTheDriveType(t *testing.T) {
	kind := uint32(windows.DRIVE_REMOTE)
	asked := withDriveType(t, &kind)
	u := NewUploads()
	dest := filepath.Join(t.TempDir(), "in.bin")
	tid := uuid.New()
	done := make(chan error, 1)
	req := PutRequest{TransferID: tid.String(), Path: dest, Size: 3, SHA256: sum([]byte("abc")), Self: true}
	if err := u.Begin(context.Background(), req, func(_ string, err error) { done <- err }); err != nil {
		t.Fatal(err)
	}
	frame, err := link.EncodeChunk([16]byte(tid), 0, []byte("abc"), true)
	if err != nil {
		t.Fatal(err)
	}
	u.Feed(frame)
	if err := <-done; err != nil {
		t.Fatal(err)
	}
	if got, err := os.ReadFile(dest); err != nil || string(got) != "abc" || len(*asked) != 0 {
		t.Fatal(string(got), *asked, err)
	}
}

// freeDrive is a drive letter nothing uses, as "X:". It looks from E upwards: the tests of core/svchost, which may run at the same
// time, take theirs from Z downwards.
func freeDrive(t *testing.T) string {
	t.Helper()
	used, err := windows.GetLogicalDrives()
	if err != nil {
		t.Fatal(err)
	}
	for c := 'E'; c <= 'Z'; c++ {
		if d := string(c) + ":"; used&(1<<(c-'A')) == 0 {
			if _, err := os.Stat(d + `\`); err != nil { // nor a mapping that is not connected
				return d
			}
		}
	}
	t.Fatal("no free drive letter")
	return ""
}

// mapDrive runs a command that makes a drive and removes it with undo when the test ends.
func mapDrive(t *testing.T, add, undo []string) {
	t.Helper()
	if out, err := exec.Command(add[0], add[1:]...).CombinedOutput(); err != nil {
		t.Fatalf("%q: %v: %s", add, err, out)
	}
	t.Cleanup(func() {
		if out, err := exec.Command(undo[0], undo[1:]...).CombinedOutput(); err != nil {
			t.Errorf("%q: %v: %s", undo, err, out)
		}
	})
}

// A drive letter mapped to a share of the runner itself, and a subst drive onto that share, with the real drive type.
func TestWindowsReadRefusesDrivesOntoAShare(t *testing.T) {
	dir, _ := oneFile(t)
	volume := filepath.VolumeName(dir)
	share := `\\localhost\` + volume[:1] + `$`
	rest := dir[len(volume):]

	mapped := freeDrive(t)
	mapDrive(t, []string{"net", "use", mapped, share, "/persistent:no"}, []string{"net", "use", mapped, "/delete", "/y"})
	subst := freeDrive(t)
	mapDrive(t, []string{"subst", subst, share}, []string{"subst", subst, "/d"})

	for _, drive := range []string{mapped, subst} {
		if b, err := os.ReadFile(drive + rest + `\data.txt`); err != nil || string(b) != "hello" { // the drive does work
			t.Fatalf("%s: %q, %v", drive, b, err)
		}
		root, err := windows.UTF16PtrFromString(drive + `\`)
		if err != nil {
			t.Fatal(err)
		}
		t.Logf("%s: GetDriveType = %d", drive, windows.GetDriveType(root))
		for _, p := range []string{drive + `\`, drive + rest, drive + rest + `\data.txt`, strings.ToLower(drive) + "/" + filepath.ToSlash(rest)[1:]} {
			readRefused(t, p, "bad_request")
		}
	}
}

func TestWindowsReadOfALocalFolder(t *testing.T) {
	dir, _ := oneFile(t)
	readWorks(t, dir, "data.txt", "hello")
	readWorks(t, filepath.ToSlash(dir), "data.txt", "hello")
}

func TestWindowsReadOfALongLocalPath(t *testing.T) {
	dir := t.TempDir()
	for len(dir) <= 300 {
		dir = filepath.Join(dir, strings.Repeat("long-name-", 5))
	}
	if err := os.MkdirAll(dir, 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dir, "data.txt"), []byte("hello"), 0o600); err != nil {
		t.Fatal(err)
	}
	readWorks(t, dir, "data.txt", "hello")
}
