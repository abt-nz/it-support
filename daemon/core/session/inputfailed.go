// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package session

import "github.com/abt-nz/it-support/daemon/core/link"

// onInputFailed handles H→S input_failed: remote input that Windows did not take (PROTOCOL.md). It is dropped unless
// it comes from the live helper of an active session with a confirmed indicator and link.ParseInputFailed takes it.
// The session id is the service's own; the helper limits the rate.
func (m *Manager) onInputFailed(s *sess, hc *helperConn, raw []byte) {
	e, ok := link.ParseInputFailed(raw)
	if !ok || !m.current(s, hc, true) {
		return
	}
	m.logf("session %s: remote input not entered: kind=%s by=%s count=%d errno=%d", s.id, e.Kind, e.By, e.Count, e.Errno)
	_ = m.up.Send(map[string]any{"t": "input_failed", "session_id": s.id, "kind": e.Kind, "by": e.By, "count": e.Count, "errno": e.Errno})
}
