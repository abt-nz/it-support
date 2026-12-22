// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package session

import (
	"context"
	"time"
)

// The PC's own consent requirement (PROTOCOL.md "Consent required by the PC"). While it is on, nobody is in a session
// without the PC user's Allow, whatever mode the relay sends:
//
//   - start and join: a `no_prompt` request is asked like an `ask` one; the one exception is the second place (of the
//     other kind) of a connected operator the user allowed in this session. A start nobody can answer is refused.
//   - activation and admission: checked again, under Manager.mu, in the critical section that makes a session active or
//     adds a participant.
//   - running sessions: one that was opened without consent, or has a participant admitted without it, is ended. It ends
//     as a whole: screen, input and commands are shared, so one participant cannot be shut out.
//
// The state is a latch (Manager.consentOn): it comes on with the first read that says so and only a new process clears
// it. It is set in the same critical section that collects the sessions to end, so a session is either already active
// (collected) or sees the latch at its activation check.

// DefaultConsentPoll is how often the running service re-reads the PC's consent policy.
const DefaultConsentPoll = 15 * time.Second

// DetailConsentRequired is the session_ended detail of a session ended because the PC requires consent and somebody in
// it was never allowed.
const DetailConsentRequired = "consent_required"

// The `detail` texts of refusals; each starts with DetailConsentRequired.
const (
	detailNobodyToAsk = "consent_required: this PC admits nobody without its user's Allow, and this start has nobody to ask"
	detailNotAsked    = "consent_required: this PC began to require consent while the request was being opened, and its user was not asked"
)

// ConsentPolicy is the PC's own ban on access without its user's Allow.
type ConsentPolicy struct {
	// Source says where the value lives (full path), for the log.
	Source string
	// Read is one fresh read; note says what was found, for the log. It is called with no lock held, from any goroutine.
	Read func() (required bool, note string)
}

// SetConsentPolicy installs the PC's policy and reads it once. Call it before the link runs.
func (m *Manager) SetConsentPolicy(p ConsentPolicy) {
	m.mu.Lock()
	m.consentPolicy = p
	m.mu.Unlock()
	m.CheckConsentPolicy()
}

// CheckConsentPolicy reads the policy now, latches it, ends the running sessions that lack consent and reports whether
// consent is required (false without a policy). The caller holds none of the manager's or a session's locks.
func (m *Manager) CheckConsentPolicy() bool {
	m.mu.Lock()
	p := m.consentPolicy
	m.mu.Unlock()
	if p.Read == nil {
		return false
	}
	required, note := p.Read()
	var lacking []*sess
	m.mu.Lock()
	changed := !m.consentSeen || required != m.consentRead || note != m.consentNote
	m.consentSeen, m.consentRead, m.consentNote = true, required, note
	m.consentOn = m.consentOn || required
	on := m.consentOn
	if on {
		for _, s := range m.sessions {
			// stStarting is left to its activation check.
			if (s.state == stActive || s.state == stRespawning) && s.lacksConsent() {
				lacking = append(lacking, s)
			}
		}
	}
	m.mu.Unlock()
	if changed {
		switch {
		case required:
			m.logf("consent policy: %s: on (%s): every session needs the PC user's Allow", p.Source, note)
		case on:
			m.logf("consent policy: %s: now reads off (%s), but stays on until the service restarts", p.Source, note)
		default:
			m.logf("consent policy: %s: off (%s)", p.Source, note)
		}
	}
	for _, s := range lacking {
		m.endUnconsented(s)
	}
	return on
}

// WatchConsentPolicy re-reads the policy every `every` (<= 0: DefaultConsentPoll) until ctx ends or the manager is
// closed. Without a policy it returns at once.
func (m *Manager) WatchConsentPolicy(ctx context.Context, every time.Duration) {
	m.mu.Lock()
	set := m.consentPolicy.Read != nil
	m.mu.Unlock()
	if !set {
		return
	}
	if every <= 0 {
		every = DefaultConsentPoll
	}
	t := time.NewTicker(every)
	defer t.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case <-m.closed:
			return
		case <-t.C:
			m.CheckConsentPolicy()
		}
	}
}

// endUnconsented ends a session that may not go on under the PC's policy.
func (m *Manager) endUnconsented(s *sess) {
	m.logf("session %s: this PC requires consent and not everybody in the session was allowed", s.id)
	m.endNoted(s, "client_abort", DetailConsentRequired)
}

// consentOKLocked reports whether s may be (or go back to being) active. Caller holds m.mu.
func (m *Manager) consentOKLocked(s *sess) bool {
	return !m.consentOn || !s.lacksConsent()
}

// lacksConsent reports that s was opened without the PC user's Allow, or that a connected operator was admitted without
// it. Caller holds Manager.mu.
func (s *sess) lacksConsent() bool {
	if !s.openGranted {
		return true
	}
	for _, o := range s.operators {
		if !o.covered {
			return true
		}
	}
	return false
}

// grantedSecondPlace reports whether a join by name with this kind is the second place (of the other kind) of a still
// connected operator whom the PC user allowed in this session. A session opened without consent gives no such right,
// and neither does a place that was itself admitted without a prompt. Caller holds Manager.mu.
func (s *sess) grantedSecondPlace(name, kind string) bool {
	if !s.openGranted {
		return false
	}
	granted := false
	for _, o := range s.operators {
		if o.name != name {
			continue
		}
		if o.kind == kind {
			return false // that place already exists
		}
		granted = granted || o.granted
	}
	return granted
}
