// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package session

import "github.com/abt-nz/it-support/daemon/core/winusers"

// OSEvent is a Windows session change the service host forwards
// (SERVICE_CONTROL_SESSIONCHANGE).
type OSEvent int

const (
	EvLogoff     OSEvent = iota // WTS_SESSION_LOGOFF
	EvDisconnect                // WTS_CONSOLE_DISCONNECT / WTS_REMOTE_DISCONNECT
	EvLock                      // WTS_SESSION_LOCK
	EvUnlock                    // WTS_SESSION_UNLOCK
	EvLogon                     // WTS_SESSION_LOGON
	EvConnect                   // WTS_CONSOLE_CONNECT / WTS_REMOTE_CONNECT
)

// SessionEvent applies an OS session change to the running support sessions (each one by its own rules below).
//
// A session pinned to a Windows session (a TargetLauncher, PROTOCOL.md "Target user"):
//   - logoff / disconnect of THAT session ends the support session (user_logoff): the user who consented is
//     gone, and nobody else is asked silently;
//   - logon / connect of another session is ignored (on a multi-user PC others come and go); a connect of the
//     pinned session itself re-attaches the helper (respawn, the indicator is confirmed again);
//   - a logon in the pinned session ends it (user_logoff) when nobody was pinned there (the login screen) or the
//     user logging on is not the target (or cannot be told): that user never consented;
//   - while start() has not pinned yet, every event is ignored (it cannot be told whose it is, and another user's
//     logoff must not abort a start that is not theirs);
//   - lock / unlock of the pinned session respawns the helper onto the new input desktop, unless the helper
//     follows the input desktop itself (DesktopReporter): it reports `desktop` and the screen goes out as
//     session_target;
//   - a session started with logon:true FOLLOWS the console instead (follow.go): logoff / disconnect of its Windows
//     session moves it to the console (the logon screen when nobody is on it), a logon at the logon screen takes
//     that user, another session becoming the console is moved to; only a wait of FollowWait without a console
//     ends it (user_logoff; helper_lost when the last helper could not show the indicator, or confirmed it and was lost).
//
// A session that is not pinned (the quick EXE, plain launchers):
//   - logoff / disconnect of the helper's session ends the support session;
//   - lock / unlock respawns the helper so it attaches to the new input desktop; the indicator must be
//     confirmed again (else helper_lost);
//   - logon / connect while a session runs in another OS session ends it as well (the console now belongs to
//     someone else).
func (m *Manager) SessionEvent(ev OSEvent, osSession uint32) {
	// Every live session applies the rules to its own Windows session: only the one(s) pinned to osSession react
	// (another user's logon, logoff or connect is ignored by a pinned session).
	for _, s := range m.liveSnapshot() {
		m.sessionEvent(s, ev, osSession)
	}
}

// sessionEvent is SessionEvent for one session.
func (m *Manager) sessionEvent(s *sess, ev OSEvent, osSession uint32) {
	m.mu.Lock()
	var hs uint32
	var has bool
	var pinned, awaitPin bool
	if s.hc != nil {
		hs, has = s.hc.h.OSSession(), true
	}
	if s.winSet {
		hs, has, pinned = s.win, true, true
	}
	st, targetSID := s.state, s.targetSID
	follow := s.follow
	awaitPin = s.awaitPin && !s.winSet
	m.mu.Unlock()
	if st == stEnded || awaitPin {
		return
	}
	if pinned && follow {
		m.followEvent(s, ev, osSession, hs, st)
		return
	}
	if pinned {
		if hs != osSession {
			return
		}
		switch ev {
		case EvLogoff, EvDisconnect:
			m.logf("session %s: OS session %d logged off/disconnected", s.id, osSession)
			m.end(s, "user_logoff", true)
		case EvLogon:
			if !m.logonIsTarget(targetSID, osSession) {
				m.logf("session %s: another user logged on to the pinned OS session %d", s.id, osSession)
				m.end(s, "user_logoff", true)
			} else if st == stActive {
				m.respawn(s, "session reconnected", false)
			}
		case EvConnect:
			if st == stActive {
				m.respawn(s, "session reconnected", false)
			}
		case EvLock, EvUnlock:
			if st == stActive && !m.helperFollowsDesktop(s) {
				m.respawn(s, "desktop lock change", false)
			}
		}
		return
	}
	switch ev {
	case EvLogoff, EvDisconnect:
		if !has || hs == osSession {
			m.logf("session %s: OS session %d logged off/disconnected", s.id, osSession)
			m.end(s, "user_logoff", true)
		}
	case EvLogon, EvConnect:
		if has && hs != osSession {
			m.logf("session %s: OS session %d took the console", s.id, osSession)
			m.end(s, "user_logoff", true)
		}
	case EvLock, EvUnlock:
		if has && hs == osSession && st == stActive {
			m.respawn(s, "desktop lock change", false)
		}
	}
}

// logonIsTarget reports whether the user who logged on to the pinned Windows session win is the session's target.
// A session pinned where nobody was (targetSID "") never accepts a logon, and one the launcher cannot name a user
// for (not a TargetLauncher, or the session is not in its list) is not accepted either: fail closed.
func (m *Manager) logonIsTarget(targetSID string, win uint32) bool {
	if targetSID == "" {
		return false
	}
	tl, ok := m.launcher.(TargetLauncher)
	if !ok {
		return false
	}
	for _, u := range tl.Users() {
		if u.WinSession == win {
			return winusers.CheckPin(targetSID, u.SID) == nil
		}
	}
	return false
}

// followEvent is sessionEvent for a session that follows the console (logon:true).
func (m *Manager) followEvent(s *sess, ev OSEvent, osSession, pinnedWin uint32, st state) {
	own := pinnedWin == osSession
	switch ev {
	case EvLogoff, EvDisconnect:
		if !own {
			return // another Windows session: the console has not moved because of it
		}
		m.logf("session %s: Windows session %d logged off/disconnected: following the console", s.id, osSession)
		if st == stStarting {
			m.end(s, "user_logoff", true) // start() has not answered: nothing to move yet
			return
		}
		m.relocate(s, "the pinned Windows session left", true, false)
	case EvLogon, EvConnect:
		if st != stActive {
			return
		}
		if own && ev == EvConnect {
			m.relocate(s, "session reconnected", false, false) // the helper's desktop is stale after a reconnect
			return
		}
		go m.followReconcile(s) // a sign-in at the logon screen, or another session at the console
	case EvLock, EvUnlock:
		if own && st == stActive && !m.helperFollowsDesktop(s) {
			m.respawn(s, "desktop lock change", false)
		}
	}
}
