// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package session

import (
	"encoding/json"
	"fmt"
	"strings"
	"sync/atomic"

	"github.com/abt-nz/it-support/daemon/core/link"
)

// Why the PC sends no screen image (PROTOCOL.md "screen_error"): the helper says which stage failed, the service
// forwards it to the relay and writes what it knows about the PC to its own log.

// pictureCount is what happened to the tiles of one session, over all its helpers.
type pictureCount struct{ in, dropped, sent, failed atomic.Uint64 }

func (p *pictureCount) String() string {
	return fmt.Sprintf("from the helper %d, dropped %d, sent %d, send errors %d",
		p.in.Load(), p.dropped.Load(), p.sent.Load(), p.failed.Load())
}

// onScreenError handles H→S screen_error. It is dropped unless it comes from the live helper of an active session
// with a confirmed indicator and names a pair of link.ScreenErrorSteps. Every accepted one goes to the relay, with
// the session id of the service's own state; a log line is written when the cause differs from the last logged one,
// or tiles came from the helper since then.
func (m *Manager) onScreenError(s *sess, hc *helperConn, raw []byte) {
	var e struct {
		Code  string `json:"code"`
		Step  string `json:"step"`
		Errno uint32 `json:"errno"` // a negative or too large number fails to decode
	}
	if json.Unmarshal(raw, &e) != nil || !link.ValidScreenError(e.Code, e.Step) || !m.current(s, hc, true) {
		return
	}
	cause := fmt.Sprintf("%s/%s errno=%d", e.Code, e.Step, e.Errno)
	in := s.pics.in.Load()
	m.mu.Lock()
	logIt := cause != s.screenErrLog || in != s.screenErrIn
	s.screenErrLog, s.screenErrIn = cause, in
	m.mu.Unlock()
	if logIt {
		m.logf("session %s: no picture: %s; %s", s.id, cause, m.screenContext(s, hc))
	}
	_ = m.up.Send(map[string]any{"t": "screen_error", "session_id": s.id, "code": e.Code, "step": e.Step, "errno": e.Errno})
}

// screenContext is the state of the PC around a failed picture, for the service's own log: the streamed monitor and
// the helper's last monitor list, the Windows session, the input desktop, the tile counters. No user name.
func (m *Manager) screenContext(s *sess, hc *helperConn) string {
	m.mu.Lock()
	raw, desktop := s.monitors, s.desktop
	win, pinned := s.win, s.winSet
	monitor := 0
	if s.cfg != nil {
		monitor = s.cfg.Monitor
	}
	m.mu.Unlock()

	var list []link.Monitor
	_ = json.Unmarshal(raw, &list)
	each := make([]string, 0, len(list))
	for _, mon := range list {
		d := fmt.Sprintf("%d: %dx%d%+d%+d", mon.I, mon.W, mon.H, mon.X, mon.Y)
		if mon.Primary {
			d += " primary"
		}
		each = append(each, d)
	}

	var winState string
	if tl, ok := m.launcher.(TargetLauncher); ok && pinned {
		winState = fmt.Sprintf("Windows session %d, no user listed", win)
		for _, u := range tl.Users() {
			if u.WinSession != win {
				continue
			}
			winState = fmt.Sprintf("Windows session %d %s", win, u.State)
			if u.Console {
				winState += " console"
			}
			winState += fmt.Sprintf(" locked=%t", u.Locked)
			break
		}
	} else {
		winState = fmt.Sprintf("Windows session %d", hc.h.OSSession())
	}
	if desktop == "" {
		desktop = "unknown"
	}
	return fmt.Sprintf("monitor %d of %d (%s); %s; input desktop %s; pictures: %s",
		monitor, len(list), strings.Join(each, ", "), winState, desktop, &s.pics)
}
