// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package requests

import "time"

// pending is one user message waiting for the relay's ack. cmid is the uuid the tray host gave it and stays
// the same across every resend, so the relay's 24 h dedupe makes a retry after a lost ack safe.
type pending struct {
	cmid     string
	text     string
	fullName string      // the name at the moment the user sent it
	company  string      // the company at the moment the user sent it
	at       string      // PC clock, informational
	sent     bool        // request_msg is on the wire (the one in flight)
	stalled  bool        // no ack within the timeout: resent on the same tunnel after a backoff, or at once after the next welcome
	attempts int         // ack timeouts so far (picks ResendFirst / ResendEvery)
	dead     bool        // removed from the outbox: no timer may act on it any more
	timer    *time.Timer // the ack wait
	resend   *time.Timer // the backoff before a stalled head is resent
}

func (p *pending) stopTimer() {
	if p.timer != nil {
		p.timer.Stop()
		p.timer = nil
	}
	if p.resend != nil {
		p.resend.Stop()
		p.resend = nil
	}
}

// outbox is the in-memory FIFO of one SID: at most MaxOutbox unsent messages, ONE request_msg in flight (the
// head), the next one only after its ack, so the order is kept per user. A service restart loses it.
type outbox struct{ q []*pending }

func (o *outbox) full() bool { return len(o.q) >= MaxOutbox }

func (o *outbox) add(p *pending) { o.q = append(o.q, p) }

func (o *outbox) head() *pending {
	if len(o.q) == 0 {
		return nil
	}
	return o.q[0]
}

func (o *outbox) has(cmid string) bool {
	for _, p := range o.q {
		if p.cmid == cmid {
			return true
		}
	}
	return false
}

// remove drops the message with cmid and returns it (nil when unknown).
func (o *outbox) remove(cmid string) *pending {
	for i, p := range o.q {
		if p.cmid == cmid {
			o.q = append(o.q[:i], o.q[i+1:]...)
			p.dead = true
			p.stopTimer()
			return p
		}
	}
	return nil
}

// drain empties the outbox and returns what was in it.
func (o *outbox) drain() []*pending {
	q := o.q
	o.q = nil
	for _, p := range q {
		p.dead = true
		p.stopTimer()
	}
	return q
}
