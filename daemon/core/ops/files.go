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
// against the service's working directory.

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
		return errf("not_found", "no such file or folder")
	case errors.Is(err, fs.ErrPermission):
		return errf("access_denied", "access denied")
	case errors.Is(err, fs.ErrExist):
		return errf("exists", "file exists")
	}
	var e *Error
	if errors.As(err, &e) {
		return err
	}
	return errf("io_error", err.Error())
}

// List returns up to MaxListEntries entries of dir, folders first, then by
// name. truncated reports that more existed.
func List(dir string) (entries []Entry, truncated bool, err error) {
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
			return errf("io_error", "file changed while it was read")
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

// uploadFile is one open upload (upload_windows.go, upload_other.go). After Commit or Abort it holds nothing.
type uploadFile interface {
	Write(p []byte) (int, error)
	Commit() (path string, err error) // the verified file gets its final name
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
type Uploads struct {
	mu   sync.Mutex
	byID map[[16]byte]*upload
	// IdleTimeout aborts a transfer that receives no chunk for this long.
	IdleTimeout time.Duration
	open        func(PutRequest) (uploadFile, error)
}

type upload struct {
	req   PutRequest
	f     uploadFile
	h     hash.Hash
	got   int64
	done  func(path string, err error)
	timer *time.Timer
}

// NewUploads returns an empty registry.
func NewUploads() *Uploads {
	return &Uploads{byID: map[[16]byte]*upload{}, IdleTimeout: 60 * time.Second, open: openUpload}
}

// Begin validates req and opens a temporary file next to the destination.
// done is called exactly once, with the final path or an error.
func (u *Uploads) Begin(req PutRequest, done func(path string, err error)) error {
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
	up := &upload{req: req, f: f, h: sha256.New(), done: done}
	u.mu.Lock()
	if _, dup := u.byID[[16]byte(tid)]; dup {
		u.mu.Unlock()
		f.Abort()
		return errf("bad_request", "duplicate transfer_id")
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
	if _, err := up.f.Write(ch.Data); err != nil {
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
	u.finish(ch.TransferID)
	return true
}

func (u *Uploads) take(id [16]byte) *upload {
	u.mu.Lock()
	defer u.mu.Unlock()
	up := u.byID[id]
	delete(u.byID, id)
	if up != nil {
		up.timer.Stop()
	}
	return up
}

func (u *Uploads) fail(id [16]byte, err error) {
	up := u.take(id)
	if up == nil {
		return
	}
	up.f.Abort()
	up.done("", err)
}

func (u *Uploads) finish(id [16]byte) {
	up := u.take(id)
	if up == nil {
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
		u.fail(id, errf("session_ended", "the support session ended"))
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
		u.fail(id, errf("session_ended", "the support session ended"))
	}
}

// Pending reports the number of open uploads.
func (u *Uploads) Pending() int {
	u.mu.Lock()
	defer u.mu.Unlock()
	return len(u.byID)
}
