// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package session

import (
	"encoding/json"
	"slices"
	"strings"
	"time"

	"github.com/google/uuid"
)

// The place of the session indicator (feature "indicator_place", PROTOCOL.md "Place of the session indicator"): an AI
// operator asks for another corner. Only the helper knows where the window stands and why, so it gives the verdict;
// the session adds the lock state and the clock of the limit, which must outlive a helper.

// placeEvery is the limit: the agent moves the window once in this time, over all places of the session.
const placeEvery = 30 * time.Second

// The words of the wire, as in server/tests/vectors/indicator_place_v1.json.
var (
	placeCorners = []string{"top_left", "top_right", "bottom_left", "bottom_right"}
	placeResults = []string{"moved", "unchanged", "refused", "busy"}
	placeReasons = []string{"screen_locked", "being_dragged", "person_placed", "prompt_open", "pointer_near", "too_soon"}
)

// placeAnswer is H->S indicator_place_result. Reason comes only with "refused".
type placeAnswer struct {
	Req    string `json:"req"`
	Result string `json:"result"`
	Reason string `json:"reason"`
}

// indicatorPlace serves R->D indicator_place. It answers the request exactly once.
func (m *Manager) indicatorPlace(req request) {
	m.mu.Lock()
	quick := m.quick
	m.mu.Unlock()
	if quick {
		m.replyErr(req.ID, "unsupported: indicator_place")
		return
	}
	if !slices.Contains(placeCorners, req.Corner) {
		m.replyErr(req.ID, "bad_request: unknown corner")
		return
	}
	s, hc, code := m.gate(req.SessionID)
	if strings.HasPrefix(code, "not_active") { // a helper is being brought up: the call can be repeated
		m.reply(req.ID, map[string]any{"result": "busy"})
		return
	}
	if code != "" {
		m.replyErr(req.ID, code)
		return
	}
	// The desktop and the pin, not screenOf: a headless build has no pin and would read as the logon screen.
	m.mu.Lock()
	win := s.win
	locked := s.desktop == "winlogon" || (s.winSet && s.targetSID == "")
	m.mu.Unlock()
	if locked || m.userLocked(win) {
		m.reply(req.ID, map[string]any{"result": "refused", "reason": "screen_locked"})
		return
	}
	ans, waitS := m.askPlace(s, hc, req.Corner)
	out := map[string]any{"result": ans.Result}
	switch ans.Result {
	case "moved":
		m.noteAction(s, req.AIAction) // only now: a request that moved nothing shows nothing
		m.logf("session %s: indicator moved to %s", s.id, req.Corner)
	case "refused":
		out["reason"] = ans.Reason
		if ans.Reason == "too_soon" {
			out["wait_s"] = waitS
		}
	}
	m.reply(req.ID, out)
}

// askPlace hands the request to the helper and waits for its verdict; "busy" is every way of getting none that can
// be used. waitS are the seconds of the limit that are left, as they were sent. One request at a time: another one
// is busy at once.
func (m *Manager) askPlace(s *sess, hc *helperConn, corner string) (ans placeAnswer, waitS int) {
	busy := placeAnswer{Result: "busy"}
	if !s.placeMu.TryLock() {
		return busy, 0
	}
	defer s.placeMu.Unlock()
	id := uuid.NewString()
	m.mu.Lock()
	now := m.now()
	if !s.movedAt.IsZero() {
		if left := min(placeEvery-now.Sub(s.movedAt), placeEvery); left > 0 {
			waitS = int((left + time.Second - 1) / time.Second)
		}
	}
	hc.placeReq = id
	select { // drop the answer of an earlier request that nobody took
	case <-hc.place:
	default:
	}
	m.mu.Unlock()

	wait := m.t.placeWait()
	// The helper's deadline ends before this wait does, so it does not move the window after "busy" went out.
	msg := map[string]any{"t": "indicator_place", "req": id, "corner": corner, "expires": now.Add(wait * 5 / 6).UnixMilli()}
	if waitS > 0 {
		msg["wait_s"] = waitS
	}
	t := time.NewTimer(wait)
	defer t.Stop()
	if hc.send(msg) != nil {
		return busy, waitS
	}
	select {
	case ans = <-hc.place:
	case <-t.C:
		return busy, waitS
	case <-hc.lost:
		return busy, waitS
	case <-s.ctx.Done():
		return busy, waitS
	}
	if !slices.Contains(placeResults, ans.Result) ||
		ans.Result == "refused" && (!slices.Contains(placeReasons, ans.Reason) || ans.Reason == "too_soon" && waitS == 0) {
		return busy, waitS
	}
	return ans, waitS
}

// onPlaceResult starts the limit's clock on "moved", also when nobody waits for the answer any more, and offers the
// answer to the request it belongs to.
func (m *Manager) onPlaceResult(s *sess, hc *helperConn, raw []byte) {
	var a placeAnswer
	if json.Unmarshal(raw, &a) != nil {
		return
	}
	m.mu.Lock()
	defer m.mu.Unlock()
	if a.Result == "moved" && s.hc == hc {
		s.movedAt = m.now() // before the answer is offered: the next request must see it
	}
	if a.Req != "" && a.Req == hc.placeReq {
		offer(hc.place, a)
	}
}
