// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build windows

package ops

import (
	"errors"
	"net"
	"os"
	"runtime"
	"strings"
	"sync"

	"golang.org/x/sys/windows"

	"github.com/abt-nz/it-support/daemon/core/winfs"
	"github.com/abt-nz/it-support/daemon/core/winusers"
)

// uploadHost is what an upload asks Windows about the signed-in user (tests replace it).
type uploadHost struct {
	// userToken is an impersonation token of the session's user; 0 with no error = nobody is signed in.
	userToken func(PutRequest) (windows.Token, error)
	profile   func(windows.Token) (string, error)
	desktop   func(windows.Token) (string, error)
}

var winHost = uploadHost{
	userToken: sessionUserToken,
	profile:   func(t windows.Token) (string, error) { return t.GetUserProfileDirectory() },
	desktop: func(t windows.Token) (string, error) {
		// DONT_VERIFY: only the setting is read; the folder is opened later, with the user's rights.
		return t.KnownFolderPath(windows.FOLDERID_Desktop, windows.KF_FLAG_DONT_VERIFY)
	},
}

func openUpload(req PutRequest) (uploadFile, error) { return winHost.open(req) }

// sessionUserToken takes the token of the user the session is for, once, and checks that it is still that user.
func sessionUserToken(req PutRequest) (windows.Token, error) {
	win := req.WinSession
	if win == 0 {
		var ok bool
		if win, ok = ActiveSessionID(); !ok {
			return 0, nil
		}
	}
	var prim windows.Token
	sid := ""
	err := windows.WTSQueryUserToken(win, &prim)
	switch {
	case errors.Is(err, windows.ERROR_NO_TOKEN):
		err = nil // nobody is signed in
	case err == nil:
		defer prim.Close()
		sid, err = winusers.TokenSID(prim)
	}
	if err := checkSessionUser(req.WinSession, req.TargetSID, sid, err); err != nil {
		return 0, err
	}
	if prim == 0 {
		return 0, nil
	}
	var imp windows.Token
	if err := windows.DuplicateTokenEx(prim, windows.TOKEN_QUERY|windows.TOKEN_IMPERSONATE|windows.TOKEN_DUPLICATE, nil,
		windows.SecurityImpersonation, windows.TokenImpersonation, &imp); err != nil {
		return 0, errf("no_user", "the user's rights are not available: "+err.Error())
	}
	return imp, nil
}

// withRights runs fn with the rights of tok (0 = the process's own). fn runs on a thread of its own: when the thread
// cannot be given its own rights back, it stays locked to the ending goroutine and the runtime ends it, so no other
// work ever runs on it. fn only works with handles: no os/exec, no lazily loaded DLL.
func withRights(tok windows.Token, fn func() error) error {
	if tok == 0 {
		return fn()
	}
	loadProcs()
	ch := make(chan error, 1)
	go func() {
		runtime.LockOSThread()
		if err := windows.SetThreadToken(nil, tok); err != nil {
			runtime.UnlockOSThread()
			ch <- errf("no_user", "the user's rights are not available: "+err.Error())
			return
		}
		err := fn()
		if windows.RevertToSelf() == nil {
			runtime.UnlockOSThread()
		}
		ch <- err
	}()
	return <-ch
}

// loadProcs resolves every function that is called with a user's rights while the thread still has the service's.
var loadProcs = sync.OnceFunc(func() {
	if h, err := openFolder(strings.TrimSuffix(system32(""), `\`)); err == nil {
		_, _ = winfs.Stat(h)
		_, _ = winfs.FinalPath(h)
		_ = windows.CloseHandle(h)
	}
	_ = winfs.Rename(0, 0, "x", false) // fails: no such handle
	_ = windows.RevertToSelf()
})

const folderAccess = windows.FILE_TRAVERSE | windows.FILE_READ_ATTRIBUTES

// openFolder opens a folder the usual way: links on the way are followed.
func openFolder(p string) (windows.Handle, error) {
	return winfs.Open(p, folderAccess, winfs.ShareAll, windows.FILE_OPEN, windows.FILE_DIRECTORY_FILE)
}

var errLink = errors.New("a link or a mounted volume on the way")

// openNamedFolder opens exactly the folder that is named: component by component, each one relative to the open one
// before it. A junction, symbolic link or volume mounted in a folder on the way is errLink. A share is opened in one step: its links are the
// server's business.
func openNamedFolder(p string) (windows.Handle, error) {
	if strings.HasPrefix(p, `\\`) {
		return openFolder(p)
	}
	root, parts, ok := winfs.Split(p)
	if !ok {
		return 0, errf("bad_request", "bad folder")
	}
	if len(parts) == 0 {
		return openFolder(root)
	}
	// The last folder is asked for the right to traverse, the ones above it only for their attributes. Every open also
	// asks for SYNCHRONIZE (winfs.OpenAt), so the rights in use need that and the attributes on each folder of the way:
	// the bypass of traverse checking alone is not enough.
	cur, err := winfs.Open(root, windows.FILE_READ_ATTRIBUTES, winfs.ShareAll, windows.FILE_OPEN, windows.FILE_DIRECTORY_FILE)
	if err != nil {
		return 0, err
	}
	for i, c := range parts {
		access := uint32(windows.FILE_READ_ATTRIBUTES)
		if i == len(parts)-1 {
			access = folderAccess
		}
		next, err := winfs.OpenAt(cur, c, access, winfs.ShareAll, windows.FILE_OPEN, windows.FILE_OPEN_REPARSE_POINT)
		_ = windows.CloseHandle(cur)
		if err != nil {
			return 0, err
		}
		cur = next
		info, err := winfs.Stat(cur)
		if err == nil && info.IsLink() {
			err = errLink
		} else if err == nil && !info.IsDir() {
			err = windows.ERROR_PATH_NOT_FOUND
		}
		if err != nil {
			_ = windows.CloseHandle(cur)
			return 0, err
		}
	}
	return cur, nil
}

type winUpload struct {
	f     *os.File       // the temporary file, open from its creation to the end, shared with nobody
	dir   windows.Handle // the destination folder
	tok   windows.Token  // the user's rights, or 0 for the process's own
	name  string
	final string
	over  bool
	once  sync.Once
}

func (h uploadHost) open(req PutRequest) (_ uploadFile, err error) {
	var tok windows.Token
	if !req.Self {
		if tok, err = h.userToken(req); err != nil {
			return nil, err
		}
	}
	u := &winUpload{over: req.Overwrite, tok: tok}
	defer func() {
		if err != nil {
			u.release()
			if tok != u.tok && tok != 0 {
				_ = tok.Close()
			}
		}
	}()
	if req.Path == "" {
		err = h.openDesktop(u, req)
	} else {
		err = h.openNamed(u, req)
	}
	if err != nil {
		return nil, mapFSErr(err)
	}
	if tok != u.tok && tok != 0 { // the service's own rights were chosen
		_ = tok.Close()
		tok = 0
	}
	if err := u.create(); err != nil {
		return nil, err
	}
	return u, nil
}

// openDesktop opens the user's Desktop, wherever it is, with the user's rights.
func (h uploadHost) openDesktop(u *winUpload, req PutRequest) error {
	if u.tok == 0 && !req.Self {
		return errf("no_user", "nobody is signed in: give a destination folder")
	}
	if !winfs.ValidLeaf(req.Name) {
		return errf("bad_request", "bad file name")
	}
	desk, err := h.desktop(u.tok)
	if err != nil {
		return errf("desktop_unknown", "the user's Desktop folder could not be found; give a destination folder")
	}
	desk, ok := plainFull(desk)
	if !ok {
		return errf("desktop_unknown", "the user's Desktop folder is not usable; give a destination folder")
	}
	if _, ok := plainFull(joinWin(desk, req.Name)); !ok { // a device name
		return errf("bad_request", "bad file name")
	}
	return withRights(u.tok, func() (err error) {
		if u.dir, err = openFolder(desk); err != nil {
			return err
		}
		if p, ferr := winfs.FinalPath(u.dir); ferr == nil {
			desk = p
		}
		u.name, u.final = req.Name, joinWin(desk, req.Name)
		return nil
	})
}

func joinWin(dir, name string) string { return strings.TrimRight(dir, `\`) + `\` + name }

// plainFull is the absolute path p as Win32 reads it (dots, trailing spaces, device names), without the \\?\ prefix.
func plainFull(p string) (string, bool) {
	p, ok := winfs.Plain(p)
	if !ok {
		return "", false
	}
	if _, _, abs := winfs.Split(p); !abs {
		return "", false
	}
	full, err := windows.FullPath(p)
	if err != nil {
		return "", false
	}
	return winfs.Plain(full)
}

// openNamed opens the folder of an explicit path. Inside the profile of the session's user the user's rights are used,
// elsewhere the service's (u.tok becomes 0).
func (h uploadHost) openNamed(u *winUpload, req PutRequest) error {
	p, ok := plainFull(req.Path)
	i := strings.LastIndexByte(p, '\\')
	if !ok || i < 2 || !winfs.ValidLeaf(p[i+1:]) {
		return errf("bad_request", "not a usable file path")
	}
	folder := p[:i]
	if len(folder) == 2 {
		folder += `\` // C:
	}
	if ownShare(folder) {
		return errf("bad_request", "name a folder of this PC by its local path")
	}
	u.name, u.final = p[i+1:], p
	user := u.tok
	var profile, real string
	if user != 0 {
		var err error
		if profile, err = h.profile(user); err != nil {
			return errf("no_user", "the user's profile folder could not be found")
		}
		if err := withRights(user, func() error { real = finalOf(profile); return nil }); err != nil {
			return err
		}
	}
	inProfile := func(p string) bool {
		return user != 0 && (winfs.Within(p, profile) || real != "" && winfs.Within(p, real))
	}
	if !inProfile(folder) {
		u.tok = 0
	}
	for {
		err := withRights(u.tok, func() (err error) { u.dir, err = openNamedFolder(folder); return err })
		if errors.Is(err, errLink) {
			var where string
			_ = withRights(user, func() error { where = finalOf(folder); return nil })
			return &Error{Code: "path_redirected", Msg: "the folder is reached through a link or a volume mounted in a folder; " +
				"name the real folder, or a folder on a drive letter", RealPath: where}
		}
		if err != nil {
			return err
		}
		if user == 0 || u.tok != 0 || strings.HasPrefix(folder, `\\`) {
			return nil
		}
		at, err := winfs.FinalPath(u.dir)
		if err != nil {
			return errf("io_error", "Windows does not tell the real path of the folder on this drive, so nothing is written "+
				"there while a user is signed in: "+err.Error())
		}
		if !inProfile(at) {
			return nil
		}
		// The profile under another name (an 8.3 name, a second drive letter): once more, with the user's rights.
		_ = windows.CloseHandle(u.dir)
		u.dir, u.tok = 0, user
	}
}

// finalOf is where folder p really is, "" when it cannot be told.
func finalOf(p string) string {
	h, err := openFolder(p)
	if err != nil {
		return ""
	}
	defer windows.CloseHandle(h)
	s, _ := winfs.FinalPath(h)
	return s
}

// ownShare reports a share path that names this PC: by name, or by an IP address of one of its interfaces.
func ownShare(p string) bool {
	if !strings.HasPrefix(p, `\\`) {
		return false
	}
	host, _, _ := strings.Cut(p[2:], `\`)
	me, _ := os.Hostname()
	local, _ := net.InterfaceAddrs() // on an error only the loopback addresses are known
	return isThisHost(host, me) || isLocalAddress(host, local)
}

// create makes the temporary file in the open folder.
func (u *winUpload) create() error {
	err := withRights(u.tok, func() error {
		h, err := winfs.OpenAt(u.dir, u.name, windows.FILE_READ_ATTRIBUTES, winfs.ShareAll, windows.FILE_OPEN, windows.FILE_OPEN_REPARSE_POINT)
		if err == nil {
			info, serr := winfs.Stat(h)
			_ = windows.CloseHandle(h)
			if serr == nil && info.IsDir() {
				return errf("is_a_directory", "destination is a folder")
			}
			if !u.over {
				return errf("exists", "file exists")
			}
		}
		h, err = winfs.OpenAt(u.dir, partName(u.name), windows.FILE_GENERIC_WRITE|windows.DELETE|windows.FILE_READ_ATTRIBUTES, 0,
			windows.FILE_CREATE, windows.FILE_NON_DIRECTORY_FILE|windows.FILE_OPEN_REPARSE_POINT)
		if err != nil {
			return err
		}
		u.f = os.NewFile(uintptr(h), u.name) // the name is in the text of write errors: not the folders of this PC
		return nil
	})
	if err != nil {
		u.release()
	}
	return mapFSErr(err)
}

func (u *winUpload) Write(p []byte) (int, error) { return u.f.Write(p) }
func (u *winUpload) Sync() error                 { return u.f.Sync() }

// Commit gives the file its name in the open folder. The file stays open and unshared until that is done.
func (u *winUpload) Commit() (string, error) {
	err := withRights(u.tok, func() error {
		return u.withHandle(func(h windows.Handle) error { return winfs.Rename(h, u.dir, u.name, u.over) })
	})
	if err != nil {
		u.Abort()
		return "", mapFSErr(err)
	}
	u.release()
	return u.final, nil
}

// Abort removes the temporary file through its open handle. It is emptied and its attributes (read-only) are cleared
// first, so that nothing of it stays even where the name cannot be removed.
func (u *winUpload) Abort() {
	_ = u.withHandle(func(h windows.Handle) error {
		_ = windows.Ftruncate(h, 0)
		_ = winfs.ClearAttributes(h)
		return winfs.DeleteOnClose(h)
	})
	u.release()
}

func (u *winUpload) withHandle(fn func(windows.Handle) error) error {
	rc, err := u.f.SyscallConn()
	if err != nil {
		return err
	}
	var ferr error
	if err := rc.Control(func(fd uintptr) { ferr = fn(windows.Handle(fd)) }); err != nil {
		return err
	}
	return ferr
}

func (u *winUpload) release() {
	u.once.Do(func() {
		if u.f != nil {
			_ = u.f.Close()
		}
		if u.dir != 0 {
			_ = windows.CloseHandle(u.dir)
		}
		if u.tok != 0 {
			_ = u.tok.Close()
		}
	})
}
