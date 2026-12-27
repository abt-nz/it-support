// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build windows

package ops

import (
	"context"
	"errors"
	"net"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strings"
	"sync"
	"testing"

	"github.com/abt-nz/it-support/daemon/core/internal/wintest"
	"github.com/abt-nz/it-support/daemon/core/link"
	"github.com/google/uuid"
	"golang.org/x/sys/windows"
)

// winPC is a PC with the test account signed in: a "profile" with a Desktop, and a folder outside of it, both in a
// root the account may only read. The registry opens files with the real code, on a fake uploadHost.
type winPC struct {
	t                               *testing.T
	user                            *wintest.User
	root, profile, desktop, outside string
	signedOut                       bool
	u                               *Uploads
}

func newWinPC(t *testing.T) *winPC {
	t.Helper()
	p := &winPC{t: t, user: wintest.Logon(t)}
	p.root = wintest.Root(t, p.user)
	p.profile = wintest.Folder(t, p.root+`\profile-of-the-user`, p.user, wintest.UserModify)
	p.desktop = wintest.Folder(t, p.profile+`\Desktop`, p.user, wintest.UserModify)
	p.outside = wintest.Folder(t, p.root+`\outside`, p.user, wintest.UserRead)
	host := uploadHost{
		userToken: func(PutRequest) (windows.Token, error) {
			if p.signedOut {
				return 0, nil
			}
			return p.user.Token()
		},
		profile: func(windows.Token) (string, error) { return p.profile, nil },
		desktop: func(windows.Token) (string, error) { return p.desktop, nil },
	}
	p.u = NewUploads()
	p.u.open = host.open
	t.Cleanup(p.u.CancelAll) // before the folders are removed
	return p
}

type winTransfer struct {
	t    *testing.T
	u    *Uploads
	tid  uuid.UUID
	data []byte
	done chan upRes
}

// begin starts an upload of data; req holds the destination (Path, or Name for the Desktop) and Overwrite.
func (p *winPC) begin(req PutRequest, data string) (*winTransfer, error) {
	tr := &winTransfer{t: p.t, u: p.u, tid: uuid.New(), data: []byte(data), done: make(chan upRes, 2)}
	req.TransferID, req.Size, req.SHA256 = tr.tid.String(), int64(len(data)), sum(tr.data)
	if err := p.u.Begin(context.Background(), req, func(path string, err error) { tr.done <- upRes{path, err} }); err != nil {
		return nil, err
	}
	return tr, nil
}

func (p *winPC) mustBegin(req PutRequest, data string) *winTransfer {
	p.t.Helper()
	tr, err := p.begin(req, data)
	if err != nil {
		p.t.Fatalf("begin %+v: %v", req, err)
	}
	return tr
}

func (tr *winTransfer) finish() (string, error) {
	tr.t.Helper()
	c, err := link.EncodeChunk([16]byte(tr.tid), 0, tr.data, true)
	if err != nil {
		tr.t.Fatal(err)
	}
	if !tr.u.Feed(c) {
		tr.t.Fatal("the upload is gone")
	}
	r := result(tr.t, tr.done)
	return r.path, r.err
}

func (p *winPC) put(req PutRequest, data string) (string, error) {
	p.t.Helper()
	tr, err := p.begin(req, data)
	if err != nil {
		return "", err
	}
	return tr.finish()
}

func (p *winPC) mustPut(req PutRequest, data string) string {
	p.t.Helper()
	path, err := p.put(req, data)
	if err != nil {
		p.t.Fatalf("upload %+v: %v", req, err)
	}
	return path
}

func winHolds(t *testing.T, path, want string) {
	t.Helper()
	b, err := os.ReadFile(path)
	if err != nil || string(b) != want {
		t.Fatalf("%s = %q, %v; want %q", path, b, err, want)
	}
}

// winNames checks what folder dir holds, partial files included.
func winNames(t *testing.T, dir string, want ...string) {
	t.Helper()
	ents, err := os.ReadDir(dir)
	if err != nil {
		t.Fatal(err)
	}
	var got []string
	for _, e := range ents {
		got = append(got, e.Name())
	}
	if strings.Join(got, ",") != strings.Join(want, ",") {
		t.Fatalf("%s holds %q, want %q", dir, got, want)
	}
}

func winSamePath(t *testing.T, got, want string) {
	t.Helper()
	if !strings.EqualFold(got, want) {
		t.Fatalf("path = %q, want %q", got, want)
	}
}

func (p *winPC) ownedByUser(path string, want bool) {
	p.t.Helper()
	if got := wintest.OwnerOf(p.t, path); (got == p.user.SID.String()) != want {
		p.t.Fatalf("owner of %s = %s; owned by the user: want %v (%s)", path, got, want, p.user.SID)
	}
}

func TestWindowsUploadDesktopBelongsToTheUser(t *testing.T) {
	p := newWinPC(t)
	path := p.mustPut(PutRequest{Name: "report.txt"}, "hello")
	winSamePath(t, path, p.desktop+`\report.txt`)
	winHolds(t, path, "hello")
	p.ownedByUser(path, true)
	winNames(t, p.desktop, "report.txt")

	empty := p.mustPut(PutRequest{Name: "empty"}, "")
	winHolds(t, empty, "")
	p.ownedByUser(empty, true)

	// A file name that is not one: nothing is written.
	for _, name := range []string{`..\x`, `a\b`, "a:b", "..", "trailing.", "NUL"} {
		if _, err := p.put(PutRequest{Name: name}, "x"); Code(err) != "bad_request" {
			t.Errorf("name %q: %v", name, err)
		}
	}
	winNames(t, p.desktop, "empty", "report.txt")
}

func TestWindowsUploadDesktopThroughJunction(t *testing.T) {
	p := newWinPC(t)
	real := wintest.Folder(t, p.root+`\redirected`, p.user, wintest.UserModify)
	p.desktop = p.profile + `\moved-desktop`
	wintest.Junction(t, p.desktop, real)
	path := p.mustPut(PutRequest{Name: "a.txt"}, "data")
	winSamePath(t, path, real+`\a.txt`)
	winHolds(t, real+`\a.txt`, "data")
	p.ownedByUser(path, true)

	// The link is followed with the user's rights: a place the user may not write stays closed.
	closed := wintest.Folder(t, p.root+`\closed`, p.user, wintest.UserRead)
	p.desktop = p.profile + `\closed-desktop`
	wintest.Junction(t, p.desktop, closed)
	if _, err := p.put(PutRequest{Name: "a.txt"}, "data"); Code(err) != "access_denied" {
		t.Fatalf("%v, want access_denied", err)
	}
	winNames(t, closed)
}

func TestWindowsUploadInProfileUsesUserRights(t *testing.T) {
	p := newWinPC(t)
	open := wintest.Folder(t, p.profile+`\open`, p.user, wintest.UserModify)
	locked := wintest.Folder(t, p.profile+`\locked`, p.user, wintest.UserRead)
	path := p.mustPut(PutRequest{Path: open + `\a.txt`}, "a")
	winSamePath(t, path, open+`\a.txt`)
	p.ownedByUser(path, true)

	for _, folder := range []string{locked, strings.ToUpper(locked)} {
		if _, err := p.put(PutRequest{Path: folder + `\a.txt`}, "a"); Code(err) != "access_denied" {
			t.Fatalf("%s: %v, want access_denied", folder, err)
		}
	}
	winNames(t, locked)
}

func TestWindowsUploadProfileByShortName(t *testing.T) {
	p := newWinPC(t)
	open := wintest.Folder(t, p.profile+`\open`, p.user, wintest.UserModify)
	locked := wintest.Folder(t, p.profile+`\locked`, p.user, wintest.UserRead)
	short := wintest.ShortName(t, p.profile)
	if strings.EqualFold(short, p.profile) {
		t.Fatalf("short name %q", short)
	}
	path := p.mustPut(PutRequest{Path: short + `\open\a.txt`}, "a")
	winHolds(t, open+`\a.txt`, "a")
	p.ownedByUser(path, true)
	if _, err := p.put(PutRequest{Path: short + `\locked\a.txt`}, "a"); Code(err) != "access_denied" {
		t.Fatalf("%v, want access_denied", err)
	}
	winNames(t, locked)
}

func TestWindowsUploadElsewhereIsWrittenByTheProcess(t *testing.T) {
	p := newWinPC(t)
	path := p.mustPut(PutRequest{Path: p.outside + `\a.txt`}, "a")
	winSamePath(t, path, p.outside+`\a.txt`)
	winHolds(t, path, "a")
	p.ownedByUser(path, false)

	// Other spellings of the same folder; an empty file.
	slashed := p.mustPut(PutRequest{Path: strings.ReplaceAll(p.outside, `\`, "/") + "/b.txt"}, "b")
	winHolds(t, slashed, "b")
	long := p.mustPut(PutRequest{Path: `\\?\` + p.outside + `\c.txt`}, "")
	winSamePath(t, long, p.outside+`\c.txt`)
	winNames(t, p.outside, "a.txt", "b.txt", "c.txt")

	// The root of a drive is a folder too.
	inRoot := p.root + ".txt"
	t.Cleanup(func() { _ = os.Remove(inRoot) })
	winSamePath(t, p.mustPut(PutRequest{Path: inRoot}, "r"), inRoot)

	// Another user's profile is "elsewhere" as well.
	other := wintest.Folder(t, p.root+`\profile-of-another`, p.user, wintest.UserNone)
	p.ownedByUser(p.mustPut(PutRequest{Path: other + `\a.txt`}, "a"), false)

	// The temporary name of a very long name does not fit.
	if _, err := p.put(PutRequest{Path: p.outside + `\` + strings.Repeat("n", 245)}, "x"); Code(err) != "io_error" {
		t.Fatalf("long name: %v, want io_error", err)
	}
	for _, path := range []string{
		`\\.\C:\a.txt`,
		`\\?\GLOBALROOT\Device\Null\a.txt`,
		p.outside + `\a.txt:stream`,
		p.outside + `\NUL`,
		`\\localhost\` + p.outside[:1] + `$` + p.outside[2:] + `\d.txt`,
		`\\127.0.0.1\` + p.outside[:1] + `$` + p.outside[2:] + `\d.txt`,
	} {
		if _, err := p.put(PutRequest{Path: path}, "x"); Code(err) != "bad_request" {
			t.Errorf("%s: %v, want bad_request", path, err)
		}
	}
	winNames(t, p.outside, "a.txt", "b.txt", "c.txt")
}

func TestWindowsUploadLinkInPathIsRefused(t *testing.T) {
	p := newWinPC(t)
	target := wintest.Folder(t, p.root+`\target`, p.user, wintest.UserModify)
	if err := os.Mkdir(target+`\sub`, 0o700); err != nil {
		t.Fatal(err)
	}
	hidden := wintest.Folder(t, p.root+`\hidden`, p.user, wintest.UserNone)
	wintest.Junction(t, p.outside+`\jct`, target)
	wintest.Junction(t, p.profile+`\jct`, target)
	wintest.Junction(t, p.profile+`\tohidden`, hidden)

	refused := func(path, real string) {
		t.Helper()
		_, err := p.put(PutRequest{Path: path, Overwrite: true}, "x")
		var e *Error
		if !errors.As(err, &e) || e.Code != "path_redirected" {
			t.Fatalf("%s (signed out %v): %v, want path_redirected", path, p.signedOut, err)
		}
		if !strings.EqualFold(e.RealPath, real) {
			t.Fatalf("%s: real path %q, want %q", path, e.RealPath, real)
		}
		if real != "" && strings.Contains(strings.ToLower(e.Error()), strings.ToLower(real)) {
			t.Fatalf("the error text holds the path: %q", e.Error())
		}
	}
	for _, signedOut := range []bool{false, true} {
		p.signedOut = signedOut
		refused(p.outside+`\jct\a.txt`, target)
		refused(p.outside+`\jct\sub\a.txt`, target+`\sub`)
		refused(p.profile+`\jct\a.txt`, target)
	}
	// The real place is told only when the user can reach it; with nobody signed in the process looks.
	p.signedOut = false
	refused(p.profile+`\tohidden\a.txt`, "")
	p.signedOut = true
	refused(p.profile+`\tohidden\a.txt`, hidden)
	winNames(t, target, "sub")
	winNames(t, target+`\sub`)
	winNames(t, hidden)

	// A profile reached through a junction: the answer names the real folder, and that one works.
	p.signedOut = false
	real := p.profile
	p.profile = p.root + `\profile-link`
	wintest.Junction(t, p.profile, real)
	refused(p.profile+`\Desktop\a.txt`, real+`\Desktop`)
	p.ownedByUser(p.mustPut(PutRequest{Path: real + `\Desktop\a.txt`}, "a"), true)
}

func TestWindowsUploadFolderReplacedDuringTransfer(t *testing.T) {
	// check: the file is in the folder that was opened, or the upload failed; the other place stays empty.
	check := func(t *testing.T, err error, opened, other string) {
		t.Helper()
		winNames(t, other)
		if err != nil {
			winNames(t, opened)
			return
		}
		winNames(t, opened, "a.txt")
		winHolds(t, opened+`\a.txt`, "data")
	}
	t.Run("the folder is renamed away", func(t *testing.T) {
		p := newWinPC(t)
		folder := wintest.Folder(t, p.outside+`\in`, p.user, wintest.UserRead)
		tr := p.mustBegin(PutRequest{Path: folder + `\a.txt`}, "data")
		away := p.outside + `\away`
		if err := os.Rename(folder, away); err != nil {
			// Windows keeps a folder with an open file in place.
			_, err := tr.finish()
			if err != nil {
				t.Fatal(err)
			}
			winHolds(t, folder+`\a.txt`, "data")
			return
		}
		if err := os.Mkdir(folder, 0o700); err != nil {
			t.Fatal(err)
		}
		_, err := tr.finish()
		check(t, err, away, folder)
	})
	t.Run("another folder under the same path", func(t *testing.T) {
		p := newWinPC(t)
		a := wintest.Folder(t, p.root+`\a`, p.user, wintest.UserModify)
		b := wintest.Folder(t, p.root+`\b`, p.user, wintest.UserModify)
		for _, d := range []string{a + `\Desktop`, b + `\Desktop`} {
			if err := os.Mkdir(d, 0o700); err != nil {
				t.Fatal(err)
			}
		}
		above := p.profile + `\above`
		wintest.Junction(t, above, a)
		p.desktop = above + `\Desktop`
		tr := p.mustBegin(PutRequest{Name: "a.txt"}, "data")
		if err := os.Remove(above); err != nil {
			t.Fatal(err)
		}
		wintest.Junction(t, above, b)
		_, err := tr.finish()
		check(t, err, a+`\Desktop`, b+`\Desktop`)
	})
}

func TestWindowsUploadPartFileIsNotShared(t *testing.T) {
	p := newWinPC(t)
	for _, req := range []PutRequest{{Name: "a.txt"}, {Path: p.outside + `\a.txt`}} {
		dir := p.desktop
		if req.Path != "" {
			dir = p.outside
		}
		tr := p.mustBegin(req, "data")
		ents, err := os.ReadDir(dir)
		if err != nil || len(ents) != 1 || !strings.HasPrefix(ents[0].Name(), ".a.txt.part-") {
			t.Fatalf("during the upload %s holds %v, %v", dir, ents, err)
		}
		part, err := windows.UTF16PtrFromString(filepath.Join(dir, ents[0].Name()))
		if err != nil {
			t.Fatal(err)
		}
		for name, access := range map[string]uint32{"read": windows.GENERIC_READ, "write": windows.GENERIC_WRITE, "delete": windows.DELETE} {
			h, err := windows.CreateFile(part, access,
				windows.FILE_SHARE_READ|windows.FILE_SHARE_WRITE|windows.FILE_SHARE_DELETE, nil, windows.OPEN_EXISTING, 0, 0)
			if err == nil {
				windows.CloseHandle(h)
				t.Fatalf("the partial file could be opened for %s", name)
			}
			if !errors.Is(err, windows.ERROR_SHARING_VIOLATION) {
				t.Fatalf("open for %s: %v, want a sharing violation", name, err)
			}
		}
		if _, err := tr.finish(); err != nil {
			t.Fatal(err)
		}
		winHolds(t, dir+`\a.txt`, "data")
	}
}

func TestWindowsUploadExistingFile(t *testing.T) {
	p := newWinPC(t)
	for _, c := range []struct {
		dir string
		req PutRequest
	}{{p.desktop, PutRequest{Name: "a.txt"}}, {p.outside, PutRequest{Path: p.outside + `\a.txt`}}} {
		p.mustPut(c.req, "old")
		if _, err := p.put(c.req, "new"); Code(err) != "exists" {
			t.Fatalf("%v, want exists", err)
		}
		winHolds(t, c.dir+`\a.txt`, "old")
		winNames(t, c.dir, "a.txt")

		// A file that appears during the transfer is not replaced either.
		if err := os.Remove(c.dir + `\a.txt`); err != nil {
			t.Fatal(err)
		}
		tr := p.mustBegin(c.req, "new")
		if err := os.WriteFile(c.dir+`\a.txt`, []byte("came later"), 0o600); err != nil {
			t.Fatal(err)
		}
		if _, err := tr.finish(); Code(err) != "exists" {
			t.Fatalf("%v, want exists", err)
		}
		winHolds(t, c.dir+`\a.txt`, "came later")
		winNames(t, c.dir, "a.txt")
	}
	if err := os.Mkdir(p.outside+`\folder`, 0o700); err != nil {
		t.Fatal(err)
	}
	if _, err := p.put(PutRequest{Path: p.outside + `\folder`, Overwrite: true}, "x"); Code(err) != "is_a_directory" {
		t.Fatalf("%v, want is_a_directory", err)
	}
}

func TestWindowsUploadOverwrite(t *testing.T) {
	p := newWinPC(t)
	for _, c := range []struct {
		dir  string
		req  PutRequest
		user bool
	}{{p.desktop, PutRequest{Name: "a.txt", Overwrite: true}, true},
		{p.outside, PutRequest{Path: p.outside + `\a.txt`, Overwrite: true}, false}} {
		file := c.dir + `\a.txt`
		p.mustPut(c.req, "old")
		p.mustPut(c.req, "new")
		winHolds(t, file, "new")
		p.ownedByUser(file, c.user)
		winNames(t, c.dir, "a.txt")

		refused := func(what string, tr *winTransfer, err error) {
			t.Helper()
			if err == nil {
				_, err = tr.finish()
			}
			if Code(err) != "access_denied" {
				t.Fatalf("%s: %v, want access_denied", what, err)
			}
		}
		if err := os.Chmod(file, 0o400); err != nil { // the read-only attribute
			t.Fatal(err)
		}
		tr, err := p.begin(c.req, "newer")
		refused("a read-only file", tr, err)
		if err := os.Chmod(file, 0o600); err != nil {
			t.Fatal(err)
		}
		winHolds(t, file, "new")
		winNames(t, c.dir, "a.txt")

		// A folder that takes the name during the transfer.
		if err := os.Remove(file); err != nil {
			t.Fatal(err)
		}
		tr = p.mustBegin(c.req, "newer")
		if err := os.Mkdir(file, 0o700); err != nil {
			t.Fatal(err)
		}
		refused("a folder", tr, nil)
		winNames(t, c.dir, "a.txt")
		if err := os.Remove(file); err != nil {
			t.Fatal(err)
		}
	}

	// A running program.
	exe, err := os.ReadFile(os.Getenv("SystemRoot") + `\System32\cmd.exe`)
	if err != nil {
		t.Fatal(err)
	}
	busy := p.outside + `\busy.exe`
	if err := os.WriteFile(busy, exe, 0o700); err != nil {
		t.Fatal(err)
	}
	cmd := exec.Command(busy, "/d", "/c", "pause")
	stdin, err := cmd.StdinPipe()
	if err != nil {
		t.Fatal(err)
	}
	if err := cmd.Start(); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() {
		_ = stdin.Close()
		_ = cmd.Process.Kill()
		_ = cmd.Wait()
	})
	if _, err := p.put(PutRequest{Path: busy, Overwrite: true}, "x"); Code(err) != "access_denied" {
		t.Fatalf("a running file: %v, want access_denied", err)
	}
	winNames(t, p.outside, "busy.exe")
}

func TestWindowsUploadAbortLeavesNothing(t *testing.T) {
	p := newWinPC(t)
	for _, c := range []struct {
		dir string
		req PutRequest
	}{{p.desktop, PutRequest{Name: "a.txt"}}, {p.outside, PutRequest{Path: p.outside + `\a.txt`}}} {
		p.mustBegin(c.req, "data")
		p.u.CancelAll()
		winNames(t, c.dir)

		tr := p.mustBegin(c.req, "data")
		tr.data = []byte("dat!")
		if _, err := tr.finish(); Code(err) != "sha256_mismatch" {
			t.Fatalf("%v, want sha256_mismatch", err)
		}
		winNames(t, c.dir)

		// An existing file survives an abandoned overwrite.
		p.mustPut(c.req, "old")
		req := c.req
		req.Overwrite = true
		p.mustBegin(req, "newer")
		p.u.CancelAll()
		winHolds(t, c.dir+`\a.txt`, "old")
		winNames(t, c.dir, "a.txt")
	}
}

func TestWindowsUploadAbortRemovesAReadOnlyPart(t *testing.T) {
	p := newWinPC(t)
	// readOnly sets the attribute on the only file of dir, the partial one of the running upload.
	readOnly := func(dir string) {
		t.Helper()
		ents, err := os.ReadDir(dir)
		if err != nil || len(ents) != 1 || !strings.Contains(ents[0].Name(), ".part-") {
			t.Fatalf("during the upload %s holds %v, %v", dir, ents, err)
		}
		part := filepath.Join(dir, ents[0].Name())
		if err := os.Chmod(part, 0o400); err != nil {
			t.Fatal(err)
		}
		if fi, err := os.Stat(part); err != nil || fi.Mode().Perm()&0o200 != 0 {
			t.Fatalf("setup: not read-only: %v %v", fi, err)
		}
	}
	for _, c := range []struct {
		dir string
		req PutRequest
	}{{p.desktop, PutRequest{Name: "a.txt"}}, {p.outside, PutRequest{Path: p.outside + `\a.txt`}}} {
		p.mustBegin(c.req, "data")
		readOnly(c.dir)
		p.u.CancelAll()
		winNames(t, c.dir)

		tr := p.mustBegin(c.req, "data")
		readOnly(c.dir)
		tr.data = []byte("dat!")
		if _, err := tr.finish(); Code(err) != "sha256_mismatch" {
			t.Fatalf("%v, want sha256_mismatch", err)
		}
		winNames(t, c.dir)
	}
}

func TestWindowsOwnShareByAddress(t *testing.T) {
	addrs, err := net.InterfaceAddrs()
	if err != nil {
		t.Fatal(err)
	}
	var own int
	for _, a := range addrs {
		n, ok := a.(*net.IPNet)
		if !ok || n.IP.IsLoopback() || n.IP.To4() == nil {
			continue
		}
		own++
		if path := `\\` + n.IP.String() + `\share\a.txt`; !ownShare(path) {
			t.Errorf("ownShare(%s) = false", path)
		}
	}
	if own == 0 {
		t.Fatal("no IPv4 address on any interface")
	}
	if ownShare(`\\192.0.2.1\share\a.txt`) {
		t.Error("an address of no interface is taken for this PC")
	}
}

func TestWindowsUploadNobodySignedIn(t *testing.T) {
	p := newWinPC(t)
	p.signedOut = true
	if _, err := p.put(PutRequest{Name: "a.txt"}, "x"); Code(err) != "no_user" {
		t.Fatalf("%v, want no_user", err)
	}
	winNames(t, p.desktop)
	for _, dir := range []string{p.outside, p.desktop} {
		p.ownedByUser(p.mustPut(PutRequest{Path: dir + `\a.txt`}, "a"), false)
	}
}

// The real userToken: a session pinned to a user gets nothing when that user is not the one found there (or it cannot
// be told, as for a process without the right to ask).
func TestWindowsUploadOtherUserIsRefused(t *testing.T) {
	dir := t.TempDir()
	win, ok := ActiveSessionID()
	if !ok || win == 0 {
		win = 1
	}
	for _, req := range []PutRequest{
		{Name: "a.txt"},
		{Path: dir + `\a.txt`},
	} {
		req.TransferID, req.Size, req.SHA256 = uuid.NewString(), 1, sum([]byte("x"))
		req.WinSession, req.TargetSID = win, "S-1-5-21-1111111111-2222222222-3333333333-4444"
		u := NewUploads()
		err := u.Begin(context.Background(), req, func(string, error) { t.Error("done called for an upload that never began") })
		if Code(err) != "no_user" {
			u.CancelAll()
			t.Fatalf("%+v: %v, want no_user", req, err)
		}
	}
	winNames(t, dir)
}

func TestWindowsUploadInheritedRights(t *testing.T) {
	p := newWinPC(t)
	// A folder outside the profile where the user may work: the file the process writes there is the user's to use.
	shared := wintest.Folder(t, p.root+`\shared`, p.user, wintest.UserModify)
	for _, path := range []string{p.mustPut(PutRequest{Name: "a.txt"}, "data"), p.mustPut(PutRequest{Path: shared + `\a.txt`}, "data")} {
		err := p.user.Do(t, func() error {
			b, err := os.ReadFile(path)
			if err != nil || string(b) != "data" {
				return errors.Join(errors.New("read: "+string(b)), err)
			}
			if err := os.WriteFile(path, []byte("changed"), 0o600); err != nil {
				return err
			}
			return os.Remove(path)
		})
		if err != nil {
			t.Fatalf("%s: %v", path, err)
		}
	}
}

// winThreadUser is the SID of the calling thread's own token, "" when it has none.
func winThreadUser() (string, error) {
	var tok windows.Token
	err := windows.OpenThreadToken(windows.CurrentThread(), windows.TOKEN_QUERY, true, &tok)
	if errors.Is(err, windows.ERROR_NO_TOKEN) {
		return "", nil
	}
	if err != nil {
		return "", err
	}
	defer tok.Close()
	tu, err := tok.GetTokenUser()
	if err != nil {
		return "", err
	}
	return tu.User.Sid.String(), nil
}

func TestWindowsRightsAreGivenBack(t *testing.T) {
	user := wintest.Logon(t)
	tok, err := user.Token()
	if err != nil {
		t.Fatal(err)
	}
	defer tok.Close()
	fail := errors.New("fn failed")

	for i := range 200 {
		var want error
		if i%2 == 1 {
			want = fail
		}
		var inside string
		var insideErr error
		err := withRights(tok, func() error {
			inside, insideErr = winThreadUser()
			return want
		})
		if err != want {
			t.Fatalf("call %d: %v, want %v", i, err, want)
		}
		if insideErr != nil || inside != user.SID.String() {
			t.Fatalf("call %d ran as %q, %v; want %s", i, inside, insideErr, user.SID)
		}
	}
	// Without a token the process's own rights are used.
	if err := withRights(0, func() error {
		s, err := winThreadUser()
		if s != "" {
			t.Errorf("a thread token without a user: %s", s)
		}
		return err
	}); err != nil {
		t.Fatal(err)
	}

	// Many threads at the same time, so that they are distinct ones: none holds a token.
	const n = 64
	var ready, done sync.WaitGroup
	release := make(chan struct{})
	ready.Add(n)
	done.Add(n)
	for range n {
		go func() {
			defer done.Done()
			runtime.LockOSThread()
			defer runtime.UnlockOSThread()
			s, err := winThreadUser()
			if s != "" || err != nil {
				t.Errorf("a thread keeps a token: %q, %v", s, err)
			}
			ready.Done()
			<-release
		}()
	}
	ready.Wait()
	close(release)
	done.Wait()
}
