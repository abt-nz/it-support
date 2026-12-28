// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package ops

import (
	"context"
	"crypto/rand"
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"fmt"
	"hash"
	"io"
	"io/fs"
	"net"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"sync"
	"time"

	"github.com/abt-nz/it-support/daemon/core/link"
	"github.com/google/uuid"
)

// Paths are NOT confined to a folder (support
// needs C:\ProgramData and the like). Every transfer is journaled by the
// relay before it is sent here. A path must be absolute; nothing is resolved
// against the service's working directory. On Windows, listing and download
// (not uploads) also reach only the PC's own drives (read_windows.go).

// Entry is one §A file_list entry.
type Entry struct {
	Name  string `json:"name"`
	Dir   bool   `json:"dir"`
	Size  int64  `json:"size"`
	MTime int64  `json:"mtime"` // unix seconds
}

func cleanAbs(p string) (string, error) {
	if p == "" || strings.ContainsRune(p, 0) {
		return "", errf("bad_request", "empty or invalid path")
	}
	if !filepath.IsAbs(p) {
		return "", errf("bad_request", "path must be absolute")
	}
	return filepath.Clean(p), nil
}

func mapFSErr(err error) error {
	switch {
	case err == nil:
		return nil
	case errors.Is(err, fs.ErrNotExist):
		return osErrf(err, "not_found", "no such file or folder")
	case errors.Is(err, fs.ErrPermission):
		return osErrf(err, "access_denied", "access denied")
	case errors.Is(err, fs.ErrExist):
		return osErrf(err, "exists", "file exists")
	}
	var e *Error
	if errors.As(err, &e) {
		return err
	}
	return osErrf(err, "io_error", err.Error())
}

// List returns up to MaxListEntries entries of dir, folders first, then by
// name. truncated reports that more existed.
func List(dir string) (entries []Entry, truncated bool, err error) {
	if err := checkRead(dir); err != nil {
		return nil, false, err
	}
	p, err := cleanAbs(dir)
	if err != nil {
		return nil, false, err
	}
	des, err := os.ReadDir(p)
	if err != nil {
		return nil, false, mapFSErr(err)
	}
	if len(des) > MaxListEntries {
		des, truncated = des[:MaxListEntries], true
	}
	for _, de := range des {
		e := Entry{Name: de.Name(), Dir: de.IsDir()}
		if info, ierr := de.Info(); ierr == nil {
			e.MTime = info.ModTime().Unix()
			if !e.Dir {
				e.Size = info.Size()
			}
		}
		entries = append(entries, e)
	}
	sort.SliceStable(entries, func(i, j int) bool {
		if entries[i].Dir != entries[j].Dir {
			return entries[i].Dir
		}
		return strings.ToLower(entries[i].Name) < strings.ToLower(entries[j].Name)
	})
	return entries, truncated, nil
}

// PrepareGet checks that path is a regular file within the limits and
// returns its size and sha256 (for the §A file_get res, which precedes the
// CHUNKs).
func PrepareGet(path string, maxBytes int64) (clean string, size int64, sum string, err error) {
	if err := checkRead(path); err != nil {
		return "", 0, "", err
	}
	p, err := cleanAbs(path)
	if err != nil {
		return "", 0, "", err
	}
	if maxBytes <= 0 || maxBytes > MaxTransferBytes {
		maxBytes = MaxTransferBytes
	}
	f, err := os.Open(p)
	if err != nil {
		return "", 0, "", mapFSErr(err)
	}
	defer f.Close()
	st, err := f.Stat()
	if err != nil {
		return "", 0, "", mapFSErr(err)
	}
	if !st.Mode().IsRegular() {
		return "", 0, "", errf("not_a_file", "not a regular file")
	}
	if st.Size() > maxBytes {
		return "", 0, "", errf("too_large", fmt.Sprintf("file is %d bytes; the limit is %d", st.Size(), maxBytes))
	}
	h := sha256.New()
	n, err := io.Copy(h, io.LimitReader(f, maxBytes+1))
	if err != nil {
		return "", 0, "", mapFSErr(err)
	}
	if n > maxBytes {
		return "", 0, "", errf("too_large", "file grew past the limit")
	}
	return p, n, hex.EncodeToString(h.Sum(nil)), nil
}

// StreamGet sends exactly size bytes of path as §B CHUNKs with transferID
// (the last one flagged). A zero-byte file sends nothing (the relay completes
// it from the res alone). send must deliver frames in order.
func StreamGet(ctx context.Context, path string, size int64, transferID string, send func([]byte) error) error {
	if size == 0 {
		return nil
	}
	tid, err := uuid.Parse(transferID)
	if err != nil {
		return errf("bad_request", "bad transfer_id")
	}
	if err := checkRead(path); err != nil { // the file is opened again: the drive letter may mean something else by now
		return err
	}
	f, err := os.Open(path)
	if err != nil {
		return mapFSErr(err)
	}
	defer f.Close()
	buf := make([]byte, ChunkSize)
	var off int64
	for off < size {
		if err := ctx.Err(); err != nil {
			return errf("session_ended", "transfer cancelled")
		}
		want := int64(len(buf))
		if size-off < want {
			want = size - off
		}
		n, rerr := io.ReadFull(f, buf[:want])
		if rerr != nil {
			return osErrf(rerr, "io_error", "file changed while it was read")
		}
		last := off+int64(n) >= size
		frame, err := link.EncodeChunk([16]byte(tid), uint64(off), buf[:n], last)
		if err != nil {
			return err
		}
		if err := send(frame); err != nil {
			return err
		}
		off += int64(n)
	}
	return nil
}

// PutRequest is the §A file_put request.
type PutRequest struct {
	TransferID string
	Path       string // absolute; "" = the Desktop of the session's user, the file is then called Name
	Name       string
	Size       int64
	SHA256     string
	Overwrite  bool
	// Owner names who began the upload (the support session id); CancelOwner aborts only that owner's uploads.
	Owner string
	// WinSession and TargetSID name the session's user as in ExecRequest; Self (quick mode) = the process's own rights.
	WinSession uint32
	TargetSID  string
	Self       bool
}

// uploadFile is one open upload (upload_windows.go, upload_other.go). Its calls never overlap. After Commit or Abort it
// holds nothing.
type uploadFile interface {
	Write(p []byte) (int, error)
	Sync() error
	Commit() (path string, err error) // the synced file gets its final name; without Overwrite an existing one stays
	Abort()                           // the partial file is removed
}

func partName(name string) string {
	var rnd [6]byte
	_, _ = rand.Read(rnd[:])
	return "." + name + ".part-" + hex.EncodeToString(rnd[:])
}

// isThisHost reports a host name that means this PC (me = its own name).
func isThisHost(host, me string) bool {
	h := strings.TrimSuffix(strings.ToLower(host), ".")
	if i := strings.IndexByte(h, '@'); i >= 0 {
		h = h[:i]
	}
	if h == "localhost" || h == "" || strings.HasPrefix(h, "127.") || h == "--1.ipv6-literal.net" {
		return true
	}
	short, _, _ := strings.Cut(h, ".")
	return me != "" && strings.EqualFold(short, me)
}

// isLocalAddress reports a share host that is an IP address, written plainly or as a name under ipv6-literal.net, of
// one of the interfaces in local (loopback addresses always count).
func isLocalAddress(host string, local []net.Addr) bool {
	h := strings.TrimSuffix(strings.ToLower(host), ".")
	if i := strings.IndexByte(h, '@'); i >= 0 {
		h = h[:i]
	}
	if v6, ok := strings.CutSuffix(h, ".ipv6-literal.net"); ok {
		v6, _, _ = strings.Cut(v6, "s") // the zone
		h = strings.ReplaceAll(v6, "-", ":")
	}
	ip := net.ParseIP(h)
	if ip == nil {
		return false
	}
	if ip.IsLoopback() {
		return true
	}
	for _, a := range local {
		switch a := a.(type) {
		case *net.IPNet:
			if a.IP.Equal(ip) {
				return true
			}
		case *net.IPAddr:
			if a.IP.Equal(ip) {
				return true
			}
		}
	}
	return false
}

// Uploads receives R→D CHUNKs of file_put transfers. Begin must be called
// (synchronously, in the reader) before the chunks of that transfer are fed.
// An upload ends with its session: it can be cancelled until its rename begins.
type Uploads struct {
	mu   sync.Mutex
	byID map[[16]byte]*upload
	// IdleTimeout aborts a transfer that receives no chunk for this long.
	IdleTimeout time.Duration
	open        func(PutRequest) (uploadFile, error)

	// Set by NewUploads; tests wrap them to act at an exact step of an upload.
	beforeRegister func()
	write          func(uploadFile, []byte) (int, error)
	sync           func(uploadFile) error
	beforeRename   func()
}

type upload struct {
	ctx   context.Context // the owner's session
	req   PutRequest
	f     uploadFile
	h     hash.Hash
	got   int64
	done  func(path string, err error)
	timer *time.Timer

	// Guarded by Uploads.mu.
	busy  bool  // f is being written or synced: only the goroutine doing that closes and removes it
	cause error // why a busy upload has to end
}

// NewUploads returns an empty registry.
func NewUploads() *Uploads {
	return &Uploads{byID: map[[16]byte]*upload{}, IdleTimeout: 60 * time.Second, open: openUpload,
		beforeRegister: func() {}, write: uploadFile.Write, sync: uploadFile.Sync, beforeRename: func() {}}
}

func errSessionEnded() error { return errf("session_ended", "the support session ended") }

// Begin validates req and opens a temporary file next to the destination.
// ctx is the owner's session: when it is done, nothing is registered and the
// upload gets no final name. When Begin returns nil, done is called exactly
// once, with the final path or an error.
func (u *Uploads) Begin(ctx context.Context, req PutRequest, done func(path string, err error)) error {
	tid, err := uuid.Parse(req.TransferID)
	if err != nil {
		return errf("bad_request", "bad transfer_id")
	}
	if req.Path != "" {
		if req.Path, err = cleanAbs(req.Path); err != nil {
			return err
		}
	} else if req.Name == "" {
		return errf("bad_request", "empty or invalid path")
	}
	if req.Size < 0 || req.Size > MaxTransferBytes {
		return errf("too_large", fmt.Sprintf("the transfer limit is %d bytes", MaxTransferBytes))
	}
	want := strings.ToLower(req.SHA256)
	if len(want) != 64 {
		return errf("bad_request", "sha256 must be 64 hex characters")
	}
	if _, err := hex.DecodeString(want); err != nil {
		return errf("bad_request", "sha256 must be 64 hex characters")
	}
	req.SHA256 = want
	f, err := u.open(req)
	if err != nil {
		return err
	}
	up := &upload{ctx: ctx, req: req, f: f, h: sha256.New(), done: done}
	u.beforeRegister()
	u.mu.Lock()
	// Checked under mu: a session's context is cancelled before CancelOwner takes mu.
	var refused error
	if ctx.Err() != nil {
		refused = errSessionEnded()
	} else if _, dup := u.byID[[16]byte(tid)]; dup {
		refused = errf("bad_request", "duplicate transfer_id")
	}
	if refused != nil {
		u.mu.Unlock()
		f.Abort()
		return refused
	}
	u.byID[[16]byte(tid)] = up
	up.timer = time.AfterFunc(u.IdleTimeout, func() { u.fail([16]byte(tid), errf("timeout", "no data for the file")) })
	u.mu.Unlock()
	return nil
}

// Feed handles one R→D CHUNK frame. It reports false when the frame is not
// for a known upload (the caller may route it elsewhere).
func (u *Uploads) Feed(raw []byte) bool {
	ch, err := link.DecodeChunk(raw)
	if err != nil {
		return false
	}
	u.mu.Lock()
	up := u.byID[ch.TransferID]
	u.mu.Unlock()
	if up == nil {
		return false
	}
	if int64(ch.Offset) != up.got || up.got+int64(len(ch.Data)) > up.req.Size {
		u.fail(ch.TransferID, errf("bad_request", "chunk out of order or over the declared size"))
		return true
	}
	alive, err := u.step(ch.TransferID, up, func() error {
		_, err := u.write(up.f, ch.Data)
		return err
	})
	if !alive {
		return true
	}
	if err != nil {
		u.fail(ch.TransferID, mapFSErr(err))
		return true
	}
	up.h.Write(ch.Data)
	up.got += int64(len(ch.Data))
	up.timer.Reset(u.IdleTimeout)
	if !ch.Last() {
		return true
	}
	if up.got != up.req.Size {
		u.fail(ch.TransferID, errf("bad_request", "transfer ended before the declared size"))
		return true
	}
	if hex.EncodeToString(up.h.Sum(nil)) != up.req.SHA256 {
		u.fail(ch.TransferID, errf("sha256_mismatch", "sha256 mismatch"))
		return true
	}
	u.finish(ch.TransferID, up)
	return true
}

// removeLocked takes up out of the registry; whoever does so ends the upload. Caller holds u.mu.
func (u *Uploads) removeLocked(id [16]byte, up *upload) {
	delete(u.byID, id)
	up.timer.Stop()
}

// discard removes the partial file of a removed upload and reports err.
func (up *upload) discard(err error) {
	up.f.Abort()
	up.done("", err)
}

// fail ends the upload with err. It does not wait for a running write or sync: the upload is only marked, and
// step ends it when the operation returns (on Windows a file in use cannot be removed).
func (u *Uploads) fail(id [16]byte, err error) {
	u.mu.Lock()
	up := u.byID[id]
	if up == nil {
		u.mu.Unlock()
		return
	}
	if up.busy {
		if up.cause == nil {
			up.cause = err
		}
		u.mu.Unlock()
		return
	}
	u.removeLocked(id, up)
	u.mu.Unlock()
	up.discard(err)
}

// step runs op, an operation on the upload's file, unless the session has ended. It reports false when the
// upload is over (cancelled or the session ended, before or during op); otherwise err is op's result.
func (u *Uploads) step(id [16]byte, up *upload, op func() error) (alive bool, err error) {
	u.mu.Lock()
	if u.byID[id] != up {
		u.mu.Unlock()
		return false, nil
	}
	up.busy = true
	u.mu.Unlock()
	if up.ctx.Err() == nil {
		err = op()
	}
	u.mu.Lock()
	up.busy = false
	cause := up.cause
	if cause == nil && up.ctx.Err() != nil {
		cause = errSessionEnded()
	}
	if cause == nil {
		u.mu.Unlock()
		return true, err
	}
	u.removeLocked(id, up)
	u.mu.Unlock()
	up.discard(cause)
	return false, nil
}

// finish syncs the received file and renames it into place. The upload stays registered, so it can be
// cancelled, until the rename begins.
func (u *Uploads) finish(id [16]byte, up *upload) {
	up.timer.Stop() // all data is here
	alive, err := u.step(id, up, func() error { return u.sync(up.f) })
	if !alive {
		return
	}
	if err != nil {
		u.fail(id, mapFSErr(err))
		return
	}
	u.beforeRename()
	u.mu.Lock()
	if u.byID[id] != up {
		u.mu.Unlock()
		return // cancelled: the canceller has removed the file and answered
	}
	u.removeLocked(id, up)
	u.mu.Unlock()
	if up.ctx.Err() != nil {
		up.discard(errSessionEnded())
		return
	}
	up.done(up.f.Commit())
}

// CancelAll aborts every open upload (session end).
func (u *Uploads) CancelAll() {
	u.mu.Lock()
	ids := make([][16]byte, 0, len(u.byID))
	for id := range u.byID {
		ids = append(ids, id)
	}
	u.mu.Unlock()
	for _, id := range ids {
		u.fail(id, errSessionEnded())
	}
}

// CancelOwner aborts the open uploads begun with owner (one session ended; other sessions' uploads go on).
func (u *Uploads) CancelOwner(owner string) {
	u.mu.Lock()
	ids := make([][16]byte, 0, len(u.byID))
	for id, up := range u.byID {
		if up.req.Owner == owner {
			ids = append(ids, id)
		}
	}
	u.mu.Unlock()
	for _, id := range ids {
		u.fail(id, errSessionEnded())
	}
}

// Pending reports the number of open uploads.
func (u *Uploads) Pending() int {
	u.mu.Lock()
	defer u.mu.Unlock()
	return len(u.byID)
}
