// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package session

import (
	"slices"
	"strings"
	"time"

	"github.com/abt-nz/it-support/daemon/core/ipc"
)

// Several operators on one session (feature "multi_operator"). The session, its helper, the stream and the recording
// are shared; only the list of who is connected grows. Every change of that list is shown on the PC (indicator_show
// with the full list) before the relay hears ok.

// drain empties a helper-conn channel of a stale answer (a join prompt must not read an old consent_result).
func drain[T any](ch chan T) {
	for {
		select {
		case <-ch:
		default:
			return
		}
	}
}

// operatorNames lists the connected operators' names (caller holds no lock).
func (m *Manager) operatorNames(s *sess) []string {
	m.mu.Lock()
	defer m.mu.Unlock()
	out := make([]string, 0, len(s.operators))
	for _, o := range s.operators {
		out = append(out, o.name)
	}
	return out
}

// join serves session_join: it answers the request exactly once and never ends the session on a refusal.
func (m *Manager) join(req joinReq) {
	if !ipc.ValidSessionID(req.SessionID) {
		m.replyErr(req.ID, "bad_request: invalid session_id")
		return
	}
	pid := cleanText(req.ParticipantID, 64)
	if pid == "" {
		m.replyErr(req.ID, "bad_request: participant_id required")
		return
	}
	kind := req.Kind
	switch kind {
	case "":
		kind = "manual"
	case "manual", "ai":
	default:
		m.replyErr(req.ID, "bad_request: unknown kind")
		return
	}
	name := cleanText(operatorName(req.Operator), 80)
	if name == "" {
		m.replyErr(req.ID, "bad_request: operator name required")
		return
	}
	timeoutS := req.ConsentTimeoutS
	if timeoutS <= 0 {
		timeoutS = DefaultConsentS
	}
	if timeoutS > MaxConsentS {
		timeoutS = MaxConsentS
	}
	mode := normalizeMode(req.Mode)
	m.CheckConsentPolicy() // may end this very session: the join is then busy, as for any ended one

	m.mu.Lock()
	s := m.lookupLocked(req.SessionID)
	if m.quick && !(mode == "no_prompt" && s != nil && s.openerSecondPlace(name, kind)) {
		// Launching the EXE consented only to its issuer, who is the session_start opener: every joiner is asked,
		// whatever mode the relay sent (defence in depth beside the relay's own rule). The one exception is the OPENER's
		// second place (the issuer's viewer of its AI place): the session was started no_prompt, the name is the opener's,
		// its first place is still connected and the join is of the OTHER kind.
		mode = "ask"
	}
	if m.consentOn && mode == "no_prompt" && (s == nil || !s.grantedSecondPlace(name, kind)) {
		mode = "ask"
	}
	if s == nil || !s.servingLocked() ||
		s.joining || len(s.operators) >= MaxOperators {
		m.mu.Unlock()
		m.replyErr(req.ID, "busy") // no such session, not active, a join prompt already up, or all places taken
		return
	}
	if t := req.Target; t != nil && s.winSet &&
		((t.WinSession != 0 && t.WinSession != s.win) ||
			(t.SID != "" && s.targetSID != "" && !strings.EqualFold(t.SID, s.targetSID))) {
		m.mu.Unlock()
		m.logf("session %s: join refused: it runs for another user", s.id)
		m.replyErr(req.ID, "busy_other_user") // before any prompt: nobody on the PC is asked about another user's session
		return
	}
	for _, o := range s.operators {
		if o.pid == pid {
			m.mu.Unlock()
			m.replyErr(req.ID, "busy")
			return
		}
	}
	if s.hasLeft(pid) {
		m.mu.Unlock()
		m.replyErr(req.ID, "busy")
		return
	}
	s.joining = true
	hc, win := s.hc, s.win
	m.mu.Unlock()
	defer func() {
		m.mu.Lock()
		s.joining = false
		if s.state != stEnded { // the join's request, if still open, is over
			m.accessLocked(s, Access{Kind: AccessClosed, Join: true})
		}
		m.mu.Unlock()
	}()
	m.logf("session %s: join requested mode=%s requested=%q kind=%s operator=%q", s.id, mode, cleanText(req.Mode, 20), kind, name)

	consent := "not_required"
	if mode == "ask" {
		if m.userLocked(win) {
			m.logf("session %s: join refused: Windows session %d is locked", s.id, win)
			m.replyErrDetail(req.ID, "no_user", m.lockedDetail())
			return
		}
		drain(hc.consent)
		if err := hc.send(map[string]any{"t": "consent_request", "operator": name, "mode": mode, "kind": kind,
			"purpose": cleanText(req.Purpose, 500), "timeout_s": timeoutS, "join": true, "connected": m.operatorNames(s)}); err != nil {
			m.replyErr(req.ID, "helper_failed")
			return
		}
		m.tellAccess(s, Access{Kind: AccessRequest, Join: true, Operator: AccessOperator{name, kind},
			Purpose: cleanText(req.Purpose, 500), Until: time.Now().Add(time.Duration(timeoutS) * time.Second)})
		timer := time.NewTimer(time.Duration(timeoutS)*time.Second + m.t.ConsentGrace)
		var code string
		select {
		case r := <-hc.consent:
			code = consentOutcome(r)
		case <-timer.C:
			code = "timeout"
		case <-hc.lost:
			code = "helper_failed"
		case <-s.ctx.Done():
			code = "helper_failed" // the session ended meanwhile (Abort on the PC ends it for everybody)
		}
		timer.Stop()
		if code != "" {
			m.logf("session %s: join refused: %s", s.id, code)
			switch code {
			case "denied":
				m.tellAccess(s, Access{Kind: AccessRefused, Join: true})
			case "timeout":
				m.tellAccess(s, Access{Kind: AccessTimeout, Join: true})
			}
			m.replyErr(req.ID, code)
			return
		}
		m.tellAccess(s, Access{Kind: AccessAnswered, Join: true})
		if m.userLocked(win) { // read again: the screen may have been locked while the prompt was up
			m.logf("session %s: join refused: allowed while Windows session %d is locked", s.id, win)
			m.replyErrDetail(req.ID, "no_user", m.lockedDetail())
			return
		}
		consent = "granted"
	}

	if consent != "granted" {
		m.CheckConsentPolicy() // it may have come on while the join was being served
	}
	m.mu.Lock()
	if s.hc != hc || !s.servingLocked() || len(s.operators) >= MaxOperators {
		m.mu.Unlock()
		m.replyErr(req.ID, "busy")
		return
	}
	if s.hasLeft(pid) { // the relay gave up on this join while the user was still deciding: nobody is there to be named
		m.mu.Unlock()
		m.logf("session %s: join dropped: the operator left before the answer", s.id)
		m.replyErr(req.ID, "busy")
		return
	}
	granted := consent == "granted"
	covered := granted || s.grantedSecondPlace(name, kind) // the other place may have left since the mode was decided
	if m.consentOn && !covered {
		m.mu.Unlock()
		m.logf("session %s: join refused: this PC requires consent and its user was not asked", s.id)
		m.replyErrDetail(req.ID, "denied", detailNotAsked)
		return
	}
	s.operators = append(s.operators, opRec{pid: pid, name: name, kind: kind, granted: granted, covered: covered})
	s.opsVer++
	m.mu.Unlock()

	// The indicator names the new operator BEFORE the relay hears ok; without that confirmation the join is undone.
	if err := m.confirmIndicator(s, hc, m.t.Indicator); err != nil {
		m.logf("session %s: join: indicator not confirmed: %v", s.id, err)
		m.removeOperator(s, pid)
		m.tellNow(s)                                            // a leave meanwhile may have named the joiner
		m.tellAccess(s, Access{Kind: AccessClosed, Join: true}) // before the relabel, which can take long
		m.mu.Lock()
		now := s.hc // the join's own helper may have been replaced, with the joiner's name on the new one's list
		m.mu.Unlock()
		m.relabel(s, now)
		s.actions.changed()
		m.replyErr(req.ID, "helper_failed")
		return
	}
	m.mu.Lock()
	if s.state == stActive && slices.ContainsFunc(s.operators, func(o opRec) bool { return o.pid == pid }) {
		m.accessLocked(s, Access{Kind: AccessConnected, Operator: AccessOperator{name, kind}})
	}
	m.mu.Unlock()
	s.actions.changed() // after the relabel: it reserved the rows, and names may be needed now
	m.logf("session %s: operator joined (%d connected, consent=%s)", s.id, len(m.operatorNames(s)), consent)
	res := map[string]any{"consent": consent}
	if m.logonOK() && s.winSet {
		res["screen"] = m.screenOf(s)
	}
	m.reply(req.ID, res)
}

// removeOperator drops pid from the connected list; reports whether it was there. With the last AI operator gone,
// the log of actions goes too.
func (m *Manager) removeOperator(s *sess, pid string) bool {
	m.mu.Lock()
	defer m.mu.Unlock()
	for i, o := range s.operators {
		if o.pid == pid {
			s.operators = append(s.operators[:i:i], s.operators[i+1:]...)
			s.opsVer++
			if !s.hasAILocked() {
				s.actions.clear()
			}
			return true
		}
	}
	return false
}

// relabel re-sends the indicator with the current list and waits for the helper's answer (best effort: the error is
// only logged). Waiting keeps the answer out of the next indicator change's wait.
func (m *Manager) relabel(s *sess, hc *helperConn) {
	if m.current(s, hc, true) {
		if err := m.confirmIndicator(s, hc, m.t.Indicator); err != nil {
			m.logf("session %s: relabel: indicator not confirmed: %v", s.id, err)
		}
	}
}

// relabelBehind relabels, without holding its caller up, a helper that was just activated with a list that has changed
// since it was shown one: an operator left, or a join was refused, during the replacement.
func (m *Manager) relabelBehind(s *sess, hc *helperConn) {
	go func() {
		m.relabel(s, hc)
		s.actions.changed()
	}()
}

// leftCap bounds sess.leftPids.
const leftCap = 16

// openerSecondPlace reports whether a join by name with this kind is the second place (of the other kind) of the session
// opener, who was started no_prompt and is still connected (caller holds m.mu). Any other joiner is asked on a quick PC.
func (s *sess) openerSecondPlace(name, kind string) bool {
	if s.mode != "no_prompt" || name != s.operator || kind == s.kind {
		return false
	}
	opener := false
	for _, o := range s.operators {
		if o.name == name && o.kind == kind {
			return false // that place of the opener already exists
		}
		if o.name == s.operator && o.kind == s.kind {
			opener = true
		}
	}
	return opener
}

// hasLeft reports whether pid was told to leave before it was ever connected (caller holds m.mu).
func (s *sess) hasLeft(pid string) bool {
	for _, p := range s.leftPids {
		if p == pid {
			return true
		}
	}
	return false
}

// noteLeft remembers an unknown pid's leave (caller holds m.mu).
func (s *sess) noteLeft(pid string) {
	if s.hasLeft(pid) {
		return
	}
	if len(s.leftPids) >= leftCap {
		s.leftPids = s.leftPids[1:]
	}
	s.leftPids = append(s.leftPids, pid)
}

// leave serves session_leave: one operator is gone, the indicator is relabelled, the session goes on. Idempotent
// (an unknown session or participant is answered ok); the last operator leaving is the relay's session_stop.
func (m *Manager) leave(req leaveReq) {
	m.mu.Lock()
	s := m.lookupLocked(req.SessionID)
	if s == nil {
		m.mu.Unlock()
		m.reply(req.ID, nil)
		return
	}
	m.mu.Unlock()
	pid := cleanText(req.ParticipantID, 64)
	if pid != "" {
		// defence in depth: the relay kills the leaving operator's jobs first, but a job must never outlive
		// the AI place the indicator names (also when the indicator cannot be re-confirmed below)
		m.killJobsOf(s, pid, "owner_left")
	}
	removed := pid != "" && m.removeOperator(s, pid)
	if pid != "" {
		m.killJobsOf(s, pid, "owner_left") // again: a job_start that raced the first kill
	}
	if pid != "" && !removed {
		m.mu.Lock()
		s.noteLeft(pid) // a join of this pid may still be in its prompt: it must not append the operator later
		m.mu.Unlock()
	}
	if removed {
		m.logf("session %s: operator left (%s)", s.id, cleanText(req.Reason, 40))
		m.mu.Lock()
		hc := s.hc
		ok := s.servingLocked()
		m.mu.Unlock()
		if ok {
			if err := m.confirmIndicator(s, hc, m.t.Indicator); err != nil {
				m.logf("session %s: leave: indicator not confirmed: %v", s.id, err)
			}
		}
		s.actions.changed()
		m.tellNow(s)
	}
	m.reply(req.ID, nil)
}
