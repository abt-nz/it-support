// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build windows

package winfs

import (
	"errors"
	"io/fs"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/abt-nz/it-support/daemon/core/internal/wintest"
	"golang.org/x/sys/windows"
)

const fileAccess = windows.FILE_GENERIC_WRITE | windows.DELETE | windows.FILE_READ_ATTRIBUTES

func openDir(t *testing.T, path string) windows.Handle {
	t.Helper()
	h, err := Open(path, windows.FILE_TRAVERSE|windows.FILE_READ_ATTRIBUTES, ShareAll, windows.FILE_OPEN, windows.FILE_DIRECTORY_FILE)
	if err != nil {
		t.Fatalf("open %s: %v", path, err)
	}
	t.Cleanup(func() { _ = windows.CloseHandle(h) })
	return h
}

func createAt(t *testing.T, dir windows.Handle, name string) *os.File {
	t.Helper()
	h, err := OpenAt(dir, name, fileAccess, 0, windows.FILE_CREATE, windows.FILE_NON_DIRECTORY_FILE)
	if err != nil {
		t.Fatalf("create %s: %v", name, err)
	}
	return os.NewFile(uintptr(h), name)
}

func names(t *testing.T, dir string) string {
	t.Helper()
	ents, err := os.ReadDir(dir)
	if err != nil {
		t.Fatal(err)
	}
	var out []string
	for _, e := range ents {
		out = append(out, e.Name())
	}
	return strings.Join(out, ",")
}

func content(t *testing.T, path, want string) {
	t.Helper()
	b, err := os.ReadFile(path)
	if err != nil || string(b) != want {
		t.Fatalf("%s = %q, %v; want %q", path, b, err, want)
	}
}

func TestWindowsRenameInFolder(t *testing.T) {
	dir := t.TempDir()
	d := openDir(t, dir)
	rename := func(f *os.File, to windows.Handle, name string, replace bool) error {
		return Rename(windows.Handle(f.Fd()), to, name, replace)
	}

	f := createAt(t, d, "first.part")
	if _, err := f.WriteString("one"); err != nil {
		t.Fatal(err)
	}
	// A name of one character: the shortest rename buffer.
	if err := rename(f, d, "b", false); err != nil {
		t.Fatalf("rename: %v", err)
	}
	f.Close()
	content(t, filepath.Join(dir, "b"), "one")

	g := createAt(t, d, "second.part")
	if _, err := g.WriteString("two"); err != nil {
		t.Fatal(err)
	}
	if err := rename(g, d, "b", false); !errors.Is(err, fs.ErrExist) {
		t.Fatalf("rename onto an existing name = %v, want exists", err)
	}
	content(t, filepath.Join(dir, "b"), "one")
	if err := rename(g, d, "b", true); err != nil {
		t.Fatalf("rename with replace: %v", err)
	}
	g.Close()
	content(t, filepath.Join(dir, "b"), "two")

	// Without a folder handle: the folder the file is in.
	h := createAt(t, d, "third.part")
	if err := rename(h, 0, "Отчёт за год.txt", false); err != nil {
		t.Fatalf("rename in place: %v", err)
	}
	h.Close()
	if got := names(t, dir); got != "b,Отчёт за год.txt" {
		t.Fatalf("folder holds %q", got)
	}
}

func TestWindowsDeleteOnCloseAfterRename(t *testing.T) {
	dir := t.TempDir()
	d := openDir(t, dir)
	f := createAt(t, d, "a.part")
	if err := Rename(windows.Handle(f.Fd()), d, "final.txt", false); err != nil {
		t.Fatal(err)
	}
	if err := DeleteOnClose(windows.Handle(f.Fd())); err != nil {
		t.Fatal(err)
	}
	if err := f.Close(); err != nil {
		t.Fatal(err)
	}
	if got := names(t, dir); got != "" {
		t.Fatalf("left %q", got)
	}
}

func TestWindowsInfoTellsLinks(t *testing.T) {
	dir := t.TempDir()
	file := filepath.Join(dir, "file")
	sub := filepath.Join(dir, "sub")
	if err := os.WriteFile(file, []byte("x"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.Mkdir(sub, 0o700); err != nil {
		t.Fatal(err)
	}
	wintest.Junction(t, filepath.Join(dir, "junction"), sub)
	if err := os.Symlink(file, filepath.Join(dir, "filelink")); err != nil {
		wintest.Unavailable(t, "no symbolic links: %v", err)
	}
	if err := os.Symlink(sub, filepath.Join(dir, "dirlink")); err != nil {
		t.Fatal(err)
	}

	stat := func(name string) Info {
		t.Helper()
		h, err := Open(filepath.Join(dir, name), windows.FILE_READ_ATTRIBUTES, ShareAll, windows.FILE_OPEN, windows.FILE_OPEN_REPARSE_POINT)
		if err != nil {
			t.Fatalf("open %s: %v", name, err)
		}
		defer windows.CloseHandle(h)
		i, err := Stat(h)
		if err != nil {
			t.Fatalf("stat %s: %v", name, err)
		}
		return i
	}
	for _, c := range []struct {
		name      string
		dir, link bool
	}{{"file", false, false}, {"sub", true, false}, {"junction", true, true}, {"filelink", false, true}, {"dirlink", true, true}} {
		if i := stat(c.name); i.IsDir() != c.dir || i.IsLink() != c.link {
			t.Errorf("%s: dir %v link %v, want %v %v (%+v)", c.name, i.IsDir(), i.IsLink(), c.dir, c.link, i)
		}
	}
	if n := stat("file").Links; n != 1 {
		t.Fatalf("a new file has %d names", n)
	}
	if err := os.Link(file, filepath.Join(dir, "second")); err != nil {
		t.Fatal(err)
	}
	a, b := stat("file"), stat("second")
	if a.Links != 2 || !a.SameFile(b) || a.SameFile(stat("sub")) {
		t.Fatalf("hard link: %+v %+v", a, b)
	}

	// A reparse point that stands for no other name (a cloud file, deduplication) is not a link.
	for _, tag := range []uint32{0x9000001A, 0x80000013} {
		i := Info{Attributes: windows.FILE_ATTRIBUTE_REPARSE_POINT, ReparseTag: tag}
		if i.IsLink() {
			t.Errorf("tag %#x counts as a link", tag)
		}
	}
}

func TestWindowsOpenByHandle(t *testing.T) {
	dir := t.TempDir()
	if err := os.Mkdir(filepath.Join(dir, "sub"), 0o700); err != nil {
		t.Fatal(err)
	}
	d := openDir(t, dir)
	// Plain and prefixed forms open the same folder, and its real path is a plain one.
	real, err := FinalPath(openDir(t, filepath.Join(dir, "sub")))
	if err != nil {
		t.Fatal(err)
	}
	if strings.HasPrefix(real, `\\?\`) {
		t.Fatalf("FinalPath = %q", real)
	}
	again, err := FinalPath(openDir(t, `\\?\`+real))
	if err != nil || !strings.EqualFold(again, real) {
		t.Fatalf("prefixed: %q, %v; want %q", again, err, real)
	}
	wintest.Junction(t, filepath.Join(dir, "jct"), filepath.Join(dir, "sub"))
	through, err := FinalPath(openDir(t, filepath.Join(dir, "jct")))
	if err != nil || !strings.EqualFold(through, real) {
		t.Fatalf("through a junction: %q, %v; want %q", through, err, real)
	}

	if _, err := OpenAt(d, "missing", windows.FILE_READ_ATTRIBUTES, ShareAll, windows.FILE_OPEN, 0); !errors.Is(err, fs.ErrNotExist) {
		t.Fatalf("missing: %v", err)
	}
	// A name too long to be passed on is refused, not cut short.
	long := "sub" + strings.Repeat("a", 40000)
	if h, err := OpenAt(d, long, windows.FILE_READ_ATTRIBUTES, ShareAll, windows.FILE_OPEN, 0); err == nil {
		windows.CloseHandle(h)
		t.Fatal("an over-long name was opened")
	}

	h, err := OpenAt(d, "sub", windows.READ_CONTROL, ShareAll, windows.FILE_OPEN, windows.FILE_DIRECTORY_FILE)
	if err != nil {
		t.Fatal(err)
	}
	defer windows.CloseHandle(h)
	if o, err := Owner(h); err != nil || o == nil || !o.IsValid() {
		t.Fatalf("owner: %v, %v", o, err)
	}
}
