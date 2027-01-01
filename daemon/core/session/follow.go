// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package session

import (
	"context"
	"errors"
	"fmt"
	"strings"
	"time"

	"github.com/abt-nz/it-support/daemon/core/winusers"
)

// The logon screen and following the console (feature "logon_screen"; PROTOCOL.md "Logon screen").
//
// A session started with logon:true FOLLOWS the console: it is pinned to the console's Windows session (nobody
// signed in = a pin at the logon screen, SID ""), and when the console changes hands the helper goes with it.
// Placement table (all through relocate / followReconcile; the 2 s poll catches events the service missed):
//
//	logon at the pinned console session        -> the pin takes that user (same helper, same Windows session)
//	another session X becomes the console      -> relocate to X
//	logoff / disconnect of the pinned session  -> wait <= FollowWait for a console id, relocate there (the logon
//	                                              screen when nobody is on it), else end user_logoff
//	helper lost                                -> the same routine (a logoff often kills the helper first)
//	an RDS user's own (non-console) session    -> never followed; its logoff relocates to the console only when
//	                                              nobody is on the console, else end user_logoff
//	the target Windows session is taken        -> end user_logoff, detail target_taken
//
// Every move re-confirms the indicator and sends session_target. When FollowWait is over and the last helper
// could not show the indicator or was lost after it had confirmed it, the session ends helper_lost.
//
// A following session was opened without consent, so the PC's consent policy (consent.go) ends it. The policy is read
// again before the session takes a user or moves, and a session it no longer allows does neither.

// Screens a session can show (session_target.screen, res.screen).
const (
	ScreenDesktop = "desktop"
	ScreenLogon   = "logon"
	ScreenLocked  = "locked"
)

// DetailTargetTaken is the session_ended detail of a relocation into a Windows session another support session
// already holds.
const DetailTargetTaken = "target_taken"

// targetState is what the last session_target said.
type targetState struct {
	set    bool
	win    uint32
	sid    string
	login  string
	screen string
}

// logonOK reports whether this daemon has the logon_screen feature (its launcher knows the console).
func (m *Manager) logonOK() bool {
	_, ok := m.launcher.(ConsoleLauncher)
	return ok
}

// screenFor is the screen a pinned session shows: nobody signed in = the logon screen; the helper on the Winlogon
// desktop of a signed-in user = the lock screen (UAC's secure desktop is named Winlogon too: it reads as locked
// while it is up); else the desktop.
func screenFor(sid, desktop string) string {
	switch {
	case sid == "":
		return ScreenLogon
	case desktop == "winlogon":
		return ScreenLocked
	default:
		return ScreenDesktop
	}
}

// screenOf is s's current screen.
func (m *Manager) screenOf(s *sess) string {
	m.mu.Lock()
	defer m.mu.Unlock()
	return screenFor(s.targetSID, s.desktop)
}

// sendTarget sends D→R session_target with s's CURRENT pin and screen. Unless force, an unchanged one is not sent.
// Only a pinned session of a daemon with the feature, past its start (start() sends its own after the answer).
func (m *Manager) sendTarget(s *sess, force bool) {
	if !m.logonOK() {
		return
	}
	s.tgtMu.Lock()
	defer s.tgtMu.Unlock()
	m.mu.Lock()
	if !s.winSet || s.state == stEnded || s.state == stStarting {
		m.mu.Unlock()
		return
	}
	cur := targetState{set: true, win: s.win, sid: s.targetSID, login: s.targetLogin, screen: screenFor(s.targetSID, s.desktop)}
	m.mu.Unlock()
	if !force && cur == s.sentTgt {
		return
	}
	s.sentTgt = cur
	var sid, login any // null: nobody is there
	if cur.sid != "" {
		sid = cur.sid
	}
	if cur.login != "" {
		login = cur.login
	}
	err := m.up.Send(map[string]any{"t": "session_target", "session_id": s.id,
		"target": map[string]any{"win_session": cur.win, "sid": sid, "login": login}, "screen": cur.screen})
	if err != nil {
		m.logf("session %s: session_target: %v", s.id, err)
	}
}

// onDesktop: the helper says its input desktop changed (H→S desktop).
func (m *Manager) onDesktop(s *sess, hc *helperConn, d string) {
	if d != "default" && d != "winlogon" {
		return
	}
	m.mu.Lock()
	if s.hc != hc || s.state == stEnded {
		m.mu.Unlock()
		return
	}
	s.desktop = d
	m.mu.Unlock()
	m.sendTarget(s, false)
}

// helperFollowsDesktop reports whether s's live helper follows the input desktop itself (a lock or unlock of its
// Windows session then needs no respawn).
func (m *Manager) helperFollowsDesktop(s *sess) bool {
	m.mu.Lock()
	hc := s.hc
	m.mu.Unlock()
	if hc == nil {
		return false
	}
	r, ok := hc.h.(DesktopReporter)
	return ok && r.ReportsDesktop()
}

// endNoted ends s telling the relay `by` with an optional detail.
func (m *Manager) endNoted(s *sess, by, note string) {
	m.mu.Lock()
	if s.state != stEnded {
		s.endNote = note
	}
	m.mu.Unlock()
	m.end(s, by, true)
}

// repin moves s's pin to u (a Windows session that holds the console now, or the logon screen: u.SID "") under
// m.mu, atomically with the one-support-session-per-Windows-session check. It reports a clash, or that the PC's consent
// policy no longer allows s (the pin then stays).
func (m *Manager) repin(s *sess, u winusers.User, onConsole bool) (taken, banned bool) {
	m.mu.Lock()
	defer m.mu.Unlock()
	if !m.consentOKLocked(s) {
		return false, true
	}
	for _, o := range m.sessions {
		if o != s && o.winSet && o.win == u.WinSession {
			return true, false
		}
	}
	s.win, s.winSet, s.targetSID, s.targetLogin, s.onConsole = u.WinSession, true, u.SID, u.Login, onConsole
	s.actions.target(u.SID)
	return false, false
}

// followPoll runs the console poll of a follow session until it ends.
func (m *Manager) followPoll(s *sess) {
	t := time.NewTicker(m.t.followPoll())
	defer t.Stop()
	for {
		select {
		case <-s.ctx.Done():
			return
		case <-t.C:
			m.followReconcile(s)
		}
	}
}

// followReconcile compares where a follow session is with where the console is, and acts: a user who signed in on
// the pinned console session is taken into the pin; another session that became the console is moved to.
func (m *Manager) followReconcile(s *sess) {
	cl, ok := m.launcher.(ConsoleLauncher)
	if !ok {
		return
	}
	m.mu.Lock()
	run := s.follow && s.state == stActive && s.indicatorOK && !s.moving
	win, sid, on := s.win, s.targetSID, s.onConsole
	m.mu.Unlock()
	if !run {
		return
	}
	c, cok := cl.ConsoleSession()
	if !cok {
		return // a transition: no console id at this moment
	}
	if c == win {
		u, r := winusers.ConsolePick(cl.Users(), c)
		if r != nil {
			return
		}
		if !on {
			m.mu.Lock()
			s.onConsole = true // the user came back to the console
			m.mu.Unlock()
		}
		if strings.EqualFold(u.SID, sid) || u.SID == "" {
			// unchanged, or the user is gone from the list while the Windows session is not: the logoff event
			// (or the helper's loss) says what happens next
			return
		}
		m.CheckConsentPolicy() // before the session takes a user
		m.mu.Lock()
		if s.win != win || s.moving || s.state != stActive || !m.consentOKLocked(s) {
			m.mu.Unlock()
			return
		}
		s.targetSID, s.targetLogin = u.SID, u.Login
		s.actions.target(u.SID)
		m.mu.Unlock()
		m.logf("session %s: a user signed in to Windows session %d", s.id, win)
		m.sendTarget(s, false)
		return
	}
	if !on {
		return // an RDS user's own session: the console moving does not move us
	}
	m.relocate(s, fmt.Sprintf("the console moved to Windows session %d", c), false, false)
}

type placeVerdict int

const (
	placeWait placeVerdict = iota // not decidable yet
	placeGo
	placeEnd
)

// relocate moves a follow session's helper to where the console is now: it stops serving (the state is
// stRespawning), closes the old helper, waits up to FollowWait for a place, launches there and re-confirms the
// indicator. gone: the pinned Windows session logged off or disconnected (the console id must move on from it).
// counted: a lost helper, which counts toward MaxRespawns. No-op unless the session is active and not already
// moving.
func (m *Manager) relocate(s *sess, why string, gone, counted bool) {
	m.mu.Lock()
	if s.state != stActive || s.moving || !s.follow {
		m.mu.Unlock()
		return
	}
	s.moving = true
	s.state = stRespawning
	s.indicatorOK = false
	old := s.hc
	oldWin, wasConsole := s.win, s.onConsole
	if counted {
		s.respawns++
	}
	n := s.respawns
	m.mu.Unlock()
	s.gate.reset()
	m.resetScreen(s)
	m.logf("session %s: following the console (%s; Windows session %d, #%d)", s.id, why, oldWin, n)
	if n > MaxRespawns {
		if old != nil {
			old.close()
		}
		m.end(s, "helper_lost", true)
		return
	}
	go func() {
		if old != nil {
			old.close() // may take seconds: not on the caller's thread (the SCM's session-change callback)
		}
		m.followLoop(s, oldWin, wasConsole, gone)
	}()
}

// followLoop is relocate's goroutine: decide the place, pin it, launch, retry until FollowWait is over.
func (m *Manager) followLoop(s *sess, oldWin uint32, wasConsole, gone bool) {
	cl, _ := m.launcher.(ConsoleLauncher)
	started := time.Now()
	deadline := started.Add(m.t.followWait())
	step := min(m.t.followPoll(), 250*time.Millisecond)
	var lastErr error
	placed := false // a place was found and pinned by an earlier try
	for {
		if s.ctx.Err() != nil {
			return
		}
		u, onConsole, verdict := m.followPlace(cl, s, oldWin, wasConsole, gone, placed, time.Since(started))
		switch verdict {
		case placeEnd:
			m.endNoted(s, "user_logoff", "")
			return
		case placeGo:
			m.CheckConsentPolicy() // before the session reaches another place
			if s.ctx.Err() != nil {
				return // the policy ended it
			}
			taken, banned := m.repin(s, u, onConsole)
			if banned {
				m.endUnconsented(s)
				return
			}
			if taken {
				m.logf("session %s: Windows session %d already has a support session", s.id, u.WinSession)
				m.endNoted(s, "user_logoff", DetailTargetTaken)
				return
			}
			placed = true
			hc, err := m.bringUpFollow(s)
			if err == nil {
				switch m.followUp(s, hc) {
				case upLost:
					if !m.lostBeforeActive(s, hc) {
						return
					}
					lastErr = errLostBeforeActive
				case upHidden:
					m.hiddenBeforeActive(s)
					return
				default:
					return
				}
			} else {
				if s.ctx.Err() != nil {
					return
				}
				lastErr = err
				m.logf("session %s: follow: launch in Windows session %d: %v", s.id, u.WinSession, err)
				if errors.Is(err, ErrHelperBlocked) {
					m.end(s, "helper_lost", true)
					return
				}
			}
		}
		if time.Now().After(deadline) {
			m.logf("session %s: follow: no place within %s (last error: %v)", s.id, m.t.followWait(), lastErr)
			if errors.Is(lastErr, errIndicatorNotShown) || errors.Is(lastErr, errLostBeforeActive) {
				m.end(s, "helper_lost", true)
				return
			}
			m.endNoted(s, "user_logoff", "")
			return
		}
		select {
		case <-s.ctx.Done():
			return
		case <-time.After(step):
		}
	}
}

// errLostBeforeActive is followLoop's last error after a helper that was lost before the session was active again.
var errLostBeforeActive = errors.New("helper lost before the session was active")

// bringUpFollow launches a helper in the pinned Windows session and confirms its indicator.
func (m *Manager) bringUpFollow(s *sess) (*helperConn, error) {
	ctx, cancel := context.WithTimeout(s.ctx, m.t.Respawn)
	defer cancel()
	hc, err := m.bringUp(ctx, s)
	if err == nil {
		err = m.confirmNew(s, hc, time.Until(deadlineOf(ctx)))
		if err != nil {
			hc.close()
		}
	}
	return hc, err
}

// followUp marks the relocated session active again, tells the relay and re-arms the stream, unless hc is lost or its
// indicator is not shown by now.
func (m *Manager) followUp(s *sess, hc *helperConn) upResult {
	m.mu.Lock()
	if s.state != stRespawning || s.hc != hc {
		m.mu.Unlock()
		return upStale
	}
	if !m.consentOKLocked(s) {
		m.mu.Unlock()
		m.endUnconsented(s)
		return upStale
	}
	if up := hc.upLocked(); up != upActive {
		m.mu.Unlock()
		return up
	}
	s.state = stActive
	s.indicatorOK = true
	s.moving = false
	m.accessLocked(s, Access{Kind: AccessNow}) // the place may have changed
	win := s.win
	stale := hc.listVer != s.opsVer
	m.mu.Unlock()
	s.actions.changed() // the new helper has no rows' text yet
	if stale {
		m.relabelBehind(s, hc)
	}
	m.logf("session %s: now in Windows session %d (%s)", s.id, win, m.screenOf(s))
	m.sendTarget(s, false)
	m.startActivated(s, hc, restartRespawn)
	return upActive
}

// followPlace decides where a follow session goes: the console session (its user, or nobody), or an end.
// onConsole says whether the place is the console. placed says an earlier try of this relocation found a place.
// waited is how long the relocation has been trying.
func (m *Manager) followPlace(cl ConsoleLauncher, s *sess, oldWin uint32, wasConsole, gone, placed bool, waited time.Duration) (u winusers.User, onConsole bool, v placeVerdict) {
	c, cok := cl.ConsoleSession()
	if !cok {
		return winusers.User{}, false, placeWait
	}
	users := cl.Users()
	if wasConsole {
		pick, r := winusers.ConsolePick(users, c)
		if r != nil {
			return winusers.User{}, false, placeWait
		}
		if gone && !placed && c == oldWin {
			// The console id still names the Windows session that left. ASSUMPTION, not yet seen live (scenario 3 of the
			// design: logoff during a session): Windows gives the logon screen after a logoff a NEW session id, so the
			// id staying put means the old session is still being torn down and we wait. It may also REUSE the id; then
			// "same id" is no sign of "not moved on", and these count as moved on:
			//  - another SID is on that id now (a different user signed in there);
			//  - nobody is on it and the id has not changed for a third of the wait (the teardown would have shown by
			//    then): the logon screen of the reused id.
			// A retry after a place was found (placed) does not wait again: the session that left was seen to be gone,
			// and the pin names who was found then, so neither sign would show.
			m.mu.Lock()
			before := s.targetSID
			m.mu.Unlock()
			switch {
			case pick.SID != "" && !strings.EqualFold(pick.SID, before):
			case pick.SID == "" && waited >= m.t.followWait()/3:
				m.logf("session %s: console id %d unchanged after the logoff and nobody on it: taken as the new logon screen", s.id, c)
			default:
				return winusers.User{}, false, placeWait
			}
		}
		return pick, true, placeGo
	}
	// Pinned to a Windows session that is not the console (an RDS user's own).
	m.mu.Lock()
	sid := s.targetSID
	m.mu.Unlock()
	if !gone {
		for _, e := range users {
			if e.WinSession == oldWin && e.State == winusers.StateActive && strings.EqualFold(e.SID, sid) {
				return e, false, placeGo // the helper died, the user is still there
			}
		}
	}
	// The user is gone: back to the console, but never into a bystander's session.
	for _, e := range users {
		if e.WinSession == c && e.State == winusers.StateActive {
			return winusers.User{}, false, placeEnd
		}
	}
	return winusers.User{WinSession: c, Console: true}, true, placeGo
}
