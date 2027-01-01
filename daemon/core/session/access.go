// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package session

import "time"

// Facts about access to a pinned Windows session, for whoever announces it to the person there: who asks, who is
// connected, until when. Nothing can be answered through this.

// AccessKind says what an Access is about.
type AccessKind int

const (
	AccessRequest   AccessKind = iota // a consent prompt was sent to the helper
	AccessRefused                     // the user refused
	AccessTimeout                     // the time to answer ran out
	AccessAnswered                    // the user allowed: the prompt is gone, the indicator is not confirmed yet
	AccessClosed                      // the request is over (a no-op if it already was)
	AccessConnected                   // an operator is connected and named by the indicator
	AccessNow                         // who is connected, and where, after a leave or a move
	AccessEnded                       // the session ended
)

// AccessOperator is one operator as the indicator names them.
type AccessOperator struct{ Name, Kind string }

// Access is one fact.
type Access struct {
	Kind      AccessKind
	SessionID string
	Win       uint32 // the pinned Windows session
	Join      bool
	Operator  AccessOperator   // request, connected: the one it is about
	Purpose   string           // request
	Until     time.Time        // request: when its time runs out
	Operators []AccessOperator // connected, now: everybody connected (a copy)
}

// SetAccess installs f, which is told every Access of a pinned session. f is called with Manager.mu HELD: it must not
// block and must not call the Manager. Call before the link runs.
func (m *Manager) SetAccess(f func(Access)) {
	m.mu.Lock()
	defer m.mu.Unlock()
	m.access = f
}

// accessLocked tells a about s (caller holds m.mu). The lock keeps the order: AccessEnded is the last word.
func (m *Manager) accessLocked(s *sess, a Access) {
	if m.access == nil || !s.winSet {
		return
	}
	a.SessionID, a.Win = s.id, s.win
	if a.Kind == AccessConnected || a.Kind == AccessNow {
		a.Operators = make([]AccessOperator, 0, len(s.operators))
		for _, o := range s.operators {
			a.Operators = append(a.Operators, AccessOperator{o.name, o.kind})
		}
	}
	m.access(a)
}

// tellAccess is accessLocked for a caller without m.mu; an ended session has nothing more to tell.
func (m *Manager) tellAccess(s *sess, a Access) {
	m.mu.Lock()
	defer m.mu.Unlock()
	if s.state != stEnded {
		m.accessLocked(s, a)
	}
}

// tellNow tells who is connected, unless s is moving to another Windows session: its indicator is not up there yet,
// and followUp tells then.
func (m *Manager) tellNow(s *sess) {
	m.mu.Lock()
	defer m.mu.Unlock()
	if s.state != stEnded && !s.moving {
		m.accessLocked(s, Access{Kind: AccessNow})
	}
}
