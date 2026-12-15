// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package ipc

import (
	"context"
	"crypto/rand"
	"encoding/hex"
	"errors"
	"fmt"
	"net"
	"regexp"
	"time"
)

// ErrWrongPeer is logged when a connection from a process other than the
// launched helper is refused.
var ErrWrongPeer = errors.New("ipc: peer is not the launched helper")

var sessionIDRe = regexp.MustCompile(`^[A-Za-z0-9_-]{1,64}$`)

// ValidSessionID reports whether id is safe to embed in a pipe name.
func ValidSessionID(id string) bool { return sessionIDRe.MatchString(id) }

var traySIDRe = regexp.MustCompile(`^S-1-[0-9-]{3,180}$`)

// ValidTraySID is the relay's SID rule; only a SID that passes goes into the tray pipe's SDDL.
func ValidTraySID(sid string) bool { return traySIDRe.MatchString(sid) }

// trayPipeLeaf is `tray-<wts>-<32 lowercase hex>` with a fresh 128-bit crypto/rand suffix.
func trayPipeLeaf(wts uint32) (string, error) {
	var b [16]byte
	if _, err := rand.Read(b[:]); err != nil {
		return "", fmt.Errorf("ipc: random pipe name: %w", err)
	}
	return fmt.Sprintf("tray-%d-%s", wts, hex.EncodeToString(b[:])), nil
}

// ListenTray creates the tray host pipe of Windows session wts: an unpredictable name, and (Windows) an ACL of
// SYSTEM plus exactly userSID, no network logons and no FILE_CREATE_PIPE_INSTANCE for the user. The first
// instance is created with FILE_FLAG_FIRST_PIPE_INSTANCE, so a name clash is an error. Off Windows it is a unix
// socket in a private directory.
func ListenTray(wts uint32, userSID string) (*Server, error) {
	if !ValidTraySID(userSID) {
		return nil, fmt.Errorf("ipc: invalid SID for the tray pipe")
	}
	leaf, err := trayPipeLeaf(wts)
	if err != nil {
		return nil, err
	}
	return listenTray(leaf, userSID)
}

// Server is a one-shot pipe server for one support session.
type Server struct {
	ln   net.Listener
	name string
	// Rejected counts refused peers (wrong PID); exposed for tests and logs.
	Rejected int
	cleanup  func()
}

// Listen creates the pipe for sessionID. On Windows the name is
// `\\.\pipe\<product>-<session_id>` (§E) with an ACL of SYSTEM only; on
// Linux it is a unix socket `<dir>/<product>-<session_id>.sock` in a
// private 0700 directory (the helper stub dials that path).
func Listen(sessionID string) (*Server, error) {
	if !ValidSessionID(sessionID) {
		return nil, fmt.Errorf("ipc: invalid session id")
	}
	return listen(sessionID)
}

// Name is the pipe path to hand to `<exe> --helper --pipe <name>`.
func (s *Server) Name() string { return s.name }

// Close stops listening and removes any filesystem entry.
func (s *Server) Close() error {
	err := s.ln.Close()
	if s.cleanup != nil {
		s.cleanup()
	}
	return err
}

// Accept waits for the helper with process id wantPID. A connection from any
// other process is closed immediately and Accept keeps waiting (fail closed:
// the pipe never talks to anyone but the launched PID). It gives up at ctx's
// deadline or cancellation.
func (s *Server) Accept(ctx context.Context, wantPID int) (*Conn, error) {
	return s.accept(ctx, wantPID, nil)
}

// AcceptSession is Accept for a tray host: the client must also live in Windows session wantWTS
// (ProcessIdToSessionId; the check is skipped off Windows). A wrong peer is closed, counted in Rejected, and
// the server keeps waiting.
func (s *Server) AcceptSession(ctx context.Context, wantPID int, wantWTS uint32) (*Conn, error) {
	return s.accept(ctx, wantPID, func(pid int) bool { return sessionOfPID(pid, wantWTS) })
}

func (s *Server) accept(ctx context.Context, wantPID int, extra func(pid int) bool) (*Conn, error) {
	if wantPID <= 0 {
		return nil, fmt.Errorf("ipc: no helper pid")
	}
	stop := make(chan struct{})
	defer close(stop)
	go func() {
		select {
		case <-ctx.Done():
			_ = s.ln.Close() // unblocks Accept
		case <-stop:
		}
	}()
	for {
		c, err := s.ln.Accept()
		if err != nil {
			if ctx.Err() != nil {
				return nil, ctx.Err()
			}
			return nil, err
		}
		pid, perr := peerPID(c)
		if perr != nil || pid != wantPID || (extra != nil && !extra(pid)) {
			s.Rejected++
			_ = c.Close()
			continue
		}
		// One helper per pipe: the listener is closed after the first good peer.
		_ = s.ln.Close()
		if dl, ok := ctx.Deadline(); ok && time.Until(dl) <= 0 {
			_ = c.Close()
			return nil, context.DeadlineExceeded
		}
		return NewConn(c, pid), nil
	}
}
