// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package svchost

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"sync"
	"time"

	"github.com/abt-nz/it-support/daemon/core/ipc"
	"github.com/abt-nz/it-support/daemon/core/requests"
	"github.com/abt-nz/it-support/daemon/core/session"
)

// The tray manager (installed service only). It keeps ONE resident tray host process per Windows session
// with a logged-on user (PROTOCOL.md "Service <-> tray host pipe"): spawn it under the user's own token,
// accept on the random-named pipe (ACL: SYSTEM + that user's SID) from exactly the launched PID in that
// session, wait for tray_hello (10 s), resolve the user's identity from the WTS
// session (never from the tray), register the host with the request router, respawn with backoff, and
// terminate on logoff and at service stop. The OS side is a trayPlatform (tray_windows.go; nothing off
// Windows unless a test injects one).

// trayProc is a launched tray host process.
type trayProc interface {
	PID() int
	Done() <-chan struct{} // closed when the process exited
	Kill()                 // terminate (idempotent)
}

// trayPlatform is everything OS specific the manager needs.
type trayPlatform interface {
	// Sessions lists the Windows sessions with a logged-on user in state active or connected.
	Sessions() []uint32
	// LoggedOn reports whether a user is logged on to the session.
	LoggedOn(wts uint32) bool
	// Identity resolves SID and login of the session's user.
	Identity(wts uint32) (requests.Identity, error)
	// Spawn starts `<exe> --tray --pipe <pipe> [--ui-lang <tag>]` under the session user's own token.
	Spawn(wts uint32, pipe string) (trayProc, error)
}

// Tray manager tunables (contract values; tests shorten them).
type trayTimes struct {
	hello      time.Duration // tray_hello within this long of the launch
	minBackoff time.Duration
	maxBackoff time.Duration
	healthy    time.Duration // a run this long resets the backoff
	maxPerHour int
}

var defaultTrayTimes = trayTimes{hello: 10 * time.Second, minBackoff: 2 * time.Second, maxBackoff: 60 * time.Second,
	healthy: 2 * time.Minute, maxPerHour: 10}

type trayMgr struct {
	pf   trayPlatform
	rt   *requests.Router
	logf func(string, ...any)
	tm   trayTimes
	now  func() time.Time

	access *accessNotices // what each session's tray host is told about access

	mu    sync.Mutex
	ctx   context.Context
	slots map[uint32]*traySlot
	exits map[uint32]bool // sessions whose user chose Exit: no tray until the next logon there
	wg    sync.WaitGroup
}

// errTrayUserExit ends a slot without a respawn: the user chose Exit in the tray menu.
var errTrayUserExit = errors.New("the user chose Exit")

type traySlot struct {
	wts    uint32
	cancel context.CancelFunc
	host   *trayHost // connected host (nil while spawning / backing off)
	wasUp  bool      // a host has run in this slot (the user's token was there at least once)
}

func newTrayMgr(pf trayPlatform, rt *requests.Router, logf func(string, ...any)) *trayMgr {
	return &trayMgr{pf: pf, rt: rt, logf: logf, tm: defaultTrayTimes, now: time.Now, access: newAccessNotices(), slots: map[uint32]*traySlot{}, exits: map[uint32]bool{}}
}

// Start spawns a tray host into every session with a logged-on user and arms the manager for events.
func (m *trayMgr) Start(ctx context.Context) {
	m.mu.Lock()
	m.ctx = ctx
	m.mu.Unlock()
	for _, wts := range m.pf.Sessions() {
		m.ensure(wts)
	}
}

// Stop terminates every tray host and waits for the slots to finish.
func (m *trayMgr) Stop() {
	m.mu.Lock()
	for _, s := range m.slots {
		s.cancel()
	}
	m.mu.Unlock()
	m.wg.Wait()
}

// Event handles a Windows session change: logon, connect and unlock make sure a tray runs there; logoff
// terminates it.
func (m *trayMgr) Event(ev session.OSEvent, wts uint32) {
	switch ev {
	case session.EvLogoff:
		m.setExit(wts, false)
		m.kill(wts)
	case session.EvLogon:
		m.setExit(wts, false)
		m.ensure(wts) // the token may not be ready yet: the slot retries with backoff
	case session.EvConnect, session.EvUnlock:
		if m.pf.LoggedOn(wts) {
			m.ensure(wts)
		}
	}
}

func (m *trayMgr) setExit(wts uint32, v bool) {
	m.mu.Lock()
	defer m.mu.Unlock()
	if v {
		m.exits[wts] = true
	} else {
		delete(m.exits, wts)
	}
}

func (m *trayMgr) kill(wts uint32) {
	m.mu.Lock()
	s := m.slots[wts]
	m.mu.Unlock()
	if s != nil {
		s.cancel()
	}
}

// ensure starts the slot of a session when none runs there.
func (m *trayMgr) ensure(wts uint32) {
	if wts == 0 || wts == 0xFFFFFFFF { // session 0 is the service's own, never a user
		return
	}
	m.mu.Lock()
	defer m.mu.Unlock()
	if m.ctx == nil || m.ctx.Err() != nil {
		return
	}
	if _, ok := m.slots[wts]; ok || m.exits[wts] {
		return
	}
	ctx, cancel := context.WithCancel(m.ctx)
	s := &traySlot{wts: wts, cancel: cancel}
	m.slots[wts] = s
	m.wg.Add(1)
	go func() {
		defer m.wg.Done()
		m.runSlot(ctx, s)
		cancel()
		m.mu.Lock()
		if m.slots[wts] == s {
			delete(m.slots, wts)
		}
		m.mu.Unlock()
	}()
}

// hostFor is the connected tray host of a session (nil when none).
func (m *trayMgr) hostFor(wts uint32) *trayHost {
	m.mu.Lock()
	defer m.mu.Unlock()
	if s := m.slots[wts]; s != nil && s.host != nil && !s.host.closed() {
		return s.host
	}
	return nil
}

func (m *trayMgr) setHost(s *traySlot, h *trayHost) {
	m.mu.Lock()
	if h != nil {
		s.wasUp = true
	}
	s.host = h
	m.mu.Unlock()
}

// runSlot keeps one tray host alive in a session until ctx ends or the restart budget is spent.
func (m *trayMgr) runSlot(ctx context.Context, s *traySlot) {
	backoff := m.tm.minBackoff
	var starts []time.Time
	for ctx.Err() == nil {
		now := m.now()
		keep := starts[:0]
		for _, t := range starts {
			if now.Sub(t) < time.Hour {
				keep = append(keep, t)
			}
		}
		starts = keep
		if len(starts) >= m.tm.maxPerHour {
			m.logf("svchost: tray of session %d restarted %d times in an hour: giving up until the next logon/connect", s.wts, len(starts))
			return
		}
		starts = append(starts, now)
		err := m.runOnce(ctx, s)
		if ctx.Err() != nil {
			return
		}
		if errors.Is(err, errTrayUserExit) {
			m.setExit(s.wts, true)
			m.logf("svchost: tray of session %d: the user chose Exit; no tray there until the next logon", s.wts)
			return
		}
		if m.now().Sub(now) >= m.tm.healthy {
			backoff = m.tm.minBackoff
		}
		m.mu.Lock()
		wasUp := s.wasUp
		m.mu.Unlock()
		// Logged off (the logoff event may come later): nothing to respawn into. Only after a host has run here:
		// at logon the token may not be ready yet (LoggedOn is false too), and the slot must keep retrying.
		if wasUp && !m.pf.LoggedOn(s.wts) {
			m.logf("svchost: tray of session %d ended: %v; nobody is logged on there: no respawn", s.wts, err)
			return
		}
		m.logf("svchost: tray of session %d ended: %v; respawn in %s", s.wts, err, backoff)
		select {
		case <-ctx.Done():
			return
		case <-time.After(backoff):
		}
		if backoff *= 2; backoff > m.tm.maxBackoff {
			backoff = m.tm.maxBackoff
		}
	}
}

// runOnce is one tray host's life: spawn, accept, hello, serve until its pipe closes.
func (m *trayMgr) runOnce(ctx context.Context, s *traySlot) error {
	id, err := m.pf.Identity(s.wts)
	if err != nil {
		return fmt.Errorf("identity: %w", err)
	}
	srv, err := ipc.ListenTray(s.wts, id.SID)
	if err != nil {
		return err
	}
	defer srv.Close()
	proc, err := m.pf.Spawn(s.wts, srv.Name())
	if err != nil {
		return fmt.Errorf("spawn: %w", err)
	}
	defer proc.Kill() // never leave an orphan; the tray also exits by itself on pipe EOF

	actx, acancel := context.WithTimeout(ctx, m.tm.hello)
	started := m.now()
	exited := make(chan struct{})
	go func() {
		select {
		case <-proc.Done():
			acancel() // died before connecting: do not wait out the timeout
		case <-exited:
		}
	}()
	defer close(exited)
	conn, err := srv.AcceptSession(actx, proc.PID(), s.wts)
	acancel()
	if err != nil {
		return fmt.Errorf("pipe accept: %w", err)
	}
	defer conn.Close()
	conn.SetMaxFrame(ipc.TrayMaxFrame) // everything from the tray host is user input
	// tray_hello within 10 s of the launch, else the process is terminated.
	left := m.tm.hello - m.now().Sub(started)
	if left < time.Second {
		left = time.Second
	}
	t := time.AfterFunc(left, func() { _ = conn.Close() })
	fr, err := conn.Recv()
	t.Stop()
	if err != nil || fr.Kind != ipc.KindJSON {
		return fmt.Errorf("no tray_hello: %v", err)
	}
	var hello requests.TrayHello
	if json.Unmarshal(fr.Payload, &hello) != nil || hello.T != "tray_hello" {
		return errors.New("first frame is not tray_hello")
	}
	if hello.PID != proc.PID() || hello.WTSSession != s.wts {
		return fmt.Errorf("tray_hello of another process or session (pid %d session %d)", hello.PID, hello.WTSSession)
	}
	go func() { // a dead process closes the pipe at once
		select {
		case <-proc.Done():
			_ = conn.Close()
		case <-ctx.Done():
			_ = conn.Close()
		case <-exited:
		}
	}()
	host := newTrayHost(conn, proc.PID())
	stored := ""
	if hello.FullName != nil {
		stored = *hello.FullName // validated by the router (ValidName); never logged
	}
	storedCompany := ""
	if hello.Company != nil {
		storedCompany = *hello.Company // validated by the router (ValidCompany); never logged
	}
	ref := m.rt.Attach(id, host, stored, storedCompany)
	m.setHost(s, host)
	m.access.attach(s.wts, host)
	m.logf("svchost: tray host pid %d of session %d is up", proc.PID(), s.wts)
	defer func() {
		m.access.detach(s.wts, host)
		m.setHost(s, nil)
		m.rt.Detach(ref)
		host.close()
	}()
	for {
		fr, err := conn.Recv()
		if err != nil {
			if ctx.Err() != nil {
				return ctx.Err()
			}
			if errors.Is(err, ipc.ErrFrameTooLarge) {
				return fmt.Errorf("tray frame above %d bytes: host terminated", ipc.TrayMaxFrame)
			}
			return fmt.Errorf("pipe: %w", err)
		}
		if fr.Kind == ipc.KindJSON {
			var env struct {
				T string `json:"t"`
			}
			if json.Unmarshal(fr.Payload, &env) == nil && env.T == "tray_exit" {
				return errTrayUserExit
			}
			m.rt.FromTray(ref, fr.Payload)
		}
	}
}

// ---- tray host ----

var errTrayBusy = errors.New("svchost: tray host is not reading")

// trayHost is the service's end of one tray pipe, with its own writer so a stuck tray never blocks the router.
type trayHost struct {
	conn *ipc.Conn
	pid  int
	out  chan any
	done chan struct{}
	once sync.Once
}

func newTrayHost(conn *ipc.Conn, pid int) *trayHost {
	h := &trayHost{conn: conn, pid: pid, out: make(chan any, 128), done: make(chan struct{})}
	go func() {
		for {
			select {
			case v := <-h.out:
				if err := conn.Send(v); err != nil {
					h.close()
					return
				}
			case <-h.done:
				return
			}
		}
	}()
	return h
}

// Send implements requests.Host.
func (h *trayHost) Send(v any) error {
	select {
	case <-h.done:
		return errTrayBusy
	default:
	}
	select {
	case h.out <- v:
		return nil
	default:
		h.close() // 128 frames behind: fail closed, the tray respawns
		return errTrayBusy
	}
}

// offer hands v to the writer without waiting. A tray host that is 128 frames behind is given up, as in Send.
func (h *trayHost) offer(v any) {
	select {
	case h.out <- v:
	default:
		go h.close() // the caller holds locks, and closing a pipe waits for the cancelled write
	}
}

func (h *trayHost) close() {
	h.once.Do(func() {
		close(h.done)
		_ = h.conn.Close()
	})
}

func (h *trayHost) closed() bool {
	select {
	case <-h.done:
		return true
	default:
		return false
	}
}
