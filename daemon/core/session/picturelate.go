// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package session

import "time"

// The notice that a session's picture is late (PROTOCOL.md "picture_late"). The age of the picture is the time since
// the oldest of: the arrival of the oldest frame that has not left the PC, or of the oldest dropped one until the full
// picture that replaces it has left; and the sending of the oldest unacked frame. watchPictures looks once a second,
// also while nothing is sent, and late is above lateAfter. A picture that was that old when it left since the look
// before counts too, and so does an ack that took that long and came since then.

const (
	lateEvery = 2 * time.Second // the report is repeated this often
	// lateClear: late is over after this long without one late look. Above the longest time the relay holds an ack
	// back (5 s): what is late then, a frame that leaves or an ack that comes, counts at the next look. The notice stands
	// while the picture changes continuously and every frame is late; sparse changes while the relay holds acks, or
	// frame times around 5 s, give separate periods. A real held ack takes slightly above 5 s and does count.
	lateClear = 6 * time.Second
)

// lateState is the reporting of one session.
type lateState struct {
	since, lastLate, lastSent time.Time // since is zero while not late
	maxAge                    time.Duration
}

// step takes the age of the picture at now; it returns the report to send, if any: its age_ms, 0 = not late any more.
// The looks are not exactly watchEvery apart, so lateClear and lateEvery are met half a look early.
func (l *lateState) step(now time.Time, age time.Duration) (ageMS int64, send bool) {
	if age <= lateAfter {
		if l.since.IsZero() || now.Sub(l.lastLate) < lateClear-watchEvery/2 {
			return 0, false
		}
		*l = lateState{}
		return 0, true
	}
	if l.since.IsZero() {
		l.since = now
	}
	l.lastLate, l.maxAge = now, max(l.maxAge, age)
	if !l.lastSent.IsZero() && now.Sub(l.lastSent) < lateEvery-watchEvery/2 {
		return 0, false
	}
	l.lastSent = now
	return lateMS(age), true
}

// lateMS is age_ms of a late picture: above lateAfter also for an age that rounds down to it.
func lateMS(age time.Duration) int64 { return max(age.Milliseconds(), lateAfter.Milliseconds()+1) }

// lateNotice is lateState with the sending: a report that found the one before still on its way is owed.
type lateNotice struct {
	state lateState
	owed  bool
}

// noticeLate tells the relay what is due for s at now. It never waits on the relay: a report goes on a goroutine of
// its own, at most one at a time, so that a stuck connection does not stop the tick or queue reports up.
func (m *Manager) noticeLate(s *sess, n *lateNotice, now time.Time, age time.Duration) {
	ageMS, send := n.state.step(now, age)
	if !send && n.owed { // skipped before: the value of now
		switch {
		case n.state.since.IsZero():
			ageMS, send = 0, true
		case age > lateAfter:
			ageMS, send = lateMS(age), true
		}
	}
	if !send {
		return
	}
	n.owed = !s.lateSending.CompareAndSwap(false, true)
	if n.owed {
		return
	}
	msg := map[string]any{"t": "picture_late", "session_id": s.id, "age_ms": ageMS, "dropped": s.gate.droppedFrames()}
	go func() {
		defer s.lateSending.Store(false)
		_ = m.up.Send(msg) // the next one comes in lateEvery; a lost tunnel ends the session
	}()
}
