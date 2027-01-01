// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package svchost

import (
	"sync"
	"time"

	"github.com/abt-nz/it-support/daemon/core/requests"
	"github.com/abt-nz/it-support/daemon/core/session"
)

// Between the session manager and the tray hosts: what to tell about access, when, and to which Windows session.
// The facts come in under Manager.mu, so nothing here blocks, logs or calls back.

const accessDelay = time.Second // the prompt has no acknowledgement: give its window time to be there

// accessHost takes a message for one tray host without waiting.
type accessHost interface{ offer(v any) }

type accessNotices struct {
	delay time.Duration

	mu    sync.Mutex
	hosts map[uint32]accessHost     // the connected tray host per Windows session
	live  map[string]*accessSession // by support session id
}

type accessSession struct {
	win uint32
	req *accessRequest // the request not over yet, if any
	ops []session.AccessOperator
}

type accessRequest struct {
	a        session.Access
	told     bool // it was due
	answered bool // allowed: kept only for a later end of it
	timer    *time.Timer
}

func newAccessNotices() *accessNotices {
	return &accessNotices{delay: accessDelay, hosts: map[uint32]accessHost{}, live: map[string]*accessSession{}}
}

// on takes one fact of the session manager.
func (n *accessNotices) on(a session.Access) {
	n.mu.Lock()
	defer n.mu.Unlock()
	s := n.live[a.SessionID]
	if s == nil {
		if a.Kind != session.AccessRequest && a.Kind != session.AccessConnected {
			return
		}
		s = &accessSession{win: a.Win}
		n.live[a.SessionID] = s
	}
	switch a.Kind {
	case session.AccessRequest:
		s.clear()
		r := &accessRequest{a: a}
		s.req = r
		r.timer = time.AfterFunc(n.delay, func() { n.due(s, r) })
	case session.AccessRefused, session.AccessTimeout:
		if s.req == nil {
			return
		}
		s.clear() // answered before it was due: only the outcome is said
		event := requests.AccessRefused
		if a.Kind == session.AccessTimeout {
			event = requests.AccessTimeout
		}
		n.offer(s.win, requests.AccessNotice{Event: event, Join: a.Join})
	case session.AccessAnswered:
		switch {
		case s.req == nil:
		case s.req.told:
			s.req.answered = true
		default:
			s.clear() // never told, and now there is nothing to answer
		}
	case session.AccessClosed:
		if r := s.clear(); r != nil && r.told {
			n.offer(s.win, requests.AccessNotice{Event: requests.AccessClosed})
		}
	case session.AccessConnected:
		s.clear()
		n.move(s, a.Win)
		s.ops = a.Operators
		n.offer(s.win, s.connected(a.Operator))
	case session.AccessNow:
		moved := n.move(s, a.Win)
		s.ops = a.Operators
		if moved && len(s.ops) > 0 {
			n.offer(s.win, s.connected(s.ops[0]))
		}
	case session.AccessEnded:
		r := s.clear()
		delete(n.live, a.SessionID)
		switch {
		case len(s.ops) > 0:
			n.offer(s.win, requests.AccessNotice{Event: requests.AccessEnded})
		case r != nil && r.told:
			n.offer(s.win, requests.AccessNotice{Event: requests.AccessClosed})
		}
	}
}

// due tells the request r once the delay is over, unless it is no longer the open one.
func (n *accessNotices) due(s *accessSession, r *accessRequest) {
	n.mu.Lock()
	defer n.mu.Unlock()
	if s.req != r {
		return
	}
	r.told = true
	n.offer(s.win, r.notice())
}

// attach makes h the tray host of win and tells it what is going on there. Storing and replaying are one critical
// section, so an event is neither lost nor sent twice.
func (n *accessNotices) attach(win uint32, h accessHost) {
	n.mu.Lock()
	defer n.mu.Unlock()
	n.hosts[win] = h
	for _, s := range n.live {
		if s.win != win {
			continue
		}
		if len(s.ops) > 0 {
			n.offer(win, s.connected(s.ops[0]))
		}
		if s.open() && s.req.told { // one not yet due is left to its timer
			n.offer(win, s.req.notice())
		}
	}
}

// detach forgets h, unless another host has taken its place.
func (n *accessNotices) detach(win uint32, h accessHost) {
	n.mu.Lock()
	defer n.mu.Unlock()
	if n.hosts[win] == h {
		delete(n.hosts, win)
	}
}

// offer sends m to the tray host of win, if there is one (caller holds n.mu).
func (n *accessNotices) offer(win uint32, m requests.AccessNotice) {
	if h := n.hosts[win]; h != nil {
		m.T = "access_notice"
		h.offer(m)
	}
}

// move takes s to another Windows session; for the one it leaves, it has ended (caller holds n.mu).
func (n *accessNotices) move(s *accessSession, win uint32) bool {
	if s.win == win {
		return false
	}
	if len(s.ops) > 0 {
		n.offer(s.win, requests.AccessNotice{Event: requests.AccessEnded})
	}
	s.win = win
	return true
}

// open reports whether a prompt is still waiting for its answer.
func (s *accessSession) open() bool { return s.req != nil && !s.req.answered }

// clear drops the request and returns it.
func (s *accessSession) clear() *accessRequest {
	r := s.req
	if r != nil {
		r.timer.Stop()
		s.req = nil
	}
	return r
}

// connected says that o is connected, and how many others are.
func (s *accessSession) connected(o session.AccessOperator) requests.AccessNotice {
	return requests.AccessNotice{Event: requests.AccessConnected, Operator: o.Name, Kind: o.Kind,
		More: max(len(s.ops)-1, 0), RequestOpen: s.open()}
}

// notice is the request with the time left now.
func (r *accessRequest) notice() requests.AccessNotice {
	return requests.AccessNotice{Event: requests.AccessRequest, Join: r.a.Join, Operator: r.a.Operator.Name,
		Kind: r.a.Operator.Kind, Purpose: r.a.Purpose, LeftS: max(int(time.Until(r.a.Until)/time.Second), 0)}
}
