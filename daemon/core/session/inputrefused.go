// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package session

import (
	"encoding/json"

	"github.com/abt-nz/it-support/daemon/core/link"
)

// onInputRefused handles H→S input_refused: remote input that the helper dropped on the PC's own windows (PROTOCOL.md).
// It is dropped unless it comes from the live helper of an active session with a confirmed indicator and its values are
// in the limits of link.ValidInputRefused. The session id is the service's own; the helper limits the rate.
func (m *Manager) onInputRefused(s *sess, hc *helperConn, raw []byte) {
	var e struct {
		Window string `json:"window"`
		By     string `json:"by"`
		Count  int    `json:"count"` // anything but a whole number fails to decode
	}
	if json.Unmarshal(raw, &e) != nil || !link.ValidInputRefused(e.Window, e.By, e.Count) || !m.current(s, hc, true) {
		return
	}
	m.logf("session %s: remote input refused: window=%s by=%s count=%d", s.id, e.Window, e.By, e.Count)
	_ = m.up.Send(map[string]any{"t": "input_refused", "session_id": s.id, "window": e.Window, "by": e.By, "count": e.Count})
}
