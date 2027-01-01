// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package session

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"strings"
	"time"

	"github.com/abt-nz/it-support/daemon/core/ipc"
	"github.com/abt-nz/it-support/daemon/core/winusers"
)

// startReq is the §A session_start body.
type startReq struct {
	ID              string          `json:"id"`
	SessionID       string          `json:"session_id"`
	Mode            string          `json:"mode"`
	Kind            string          `json:"kind"`
	Operator        json.RawMessage `json:"operator"`
	Purpose         string          `json:"purpose"`
	ConsentTimeoutS int             `json:"consent_timeout_s"`
	// ParticipantID names the opener among the session's operators (session_leave refers to it); optional.
	ParticipantID string `json:"participant_id"`
	// Target is the Windows user the session is for (feature "target_user"): the helper, the consent prompt and
	// exec as user run only in that user's Windows session. Nil = the default pick (console if active, else the
	// first active session).
	Target *winusers.Target `json:"target"`
	// Stream is the relay's number for this session on the tunnel (feature multi_session, 1..255): byte 3 of
	// every tile of the session. Absent or 0 = none (tiles carry 0). Out of range, or held by another live
	// session, is bad_request.
	Stream int `json:"stream"`
	// Logon (feature "logon_screen"): the relay allows the Windows logon or lock screen and following the console
	// (PROTOCOL.md "Logon screen"). The daemon treats the start as no_prompt, and refuses it while the PC requires
	// consent. Ignored by a launcher that is not a ConsoleLauncher (the start then stays as asked).
	Logon bool `json:"logon"`
}

// joinReq is the session_join body (feature multi_operator): the session_start fields of the joining operator.
type joinReq struct {
	ID              string          `json:"id"`
	SessionID       string          `json:"session_id"`
	ParticipantID   string          `json:"participant_id"`
	Mode            string          `json:"mode"`
	Kind            string          `json:"kind"`
	Operator        json.RawMessage `json:"operator"`
	Purpose         string          `json:"purpose"`
	ConsentTimeoutS int             `json:"consent_timeout_s"`
	// Target is the RUNNING session's target (defence in depth, not re-resolved): a mismatch with the pinned
	// Windows session is busy_other_user.
	Target *winusers.Target `json:"target"`
}

// leaveReq is the session_leave body: one operator is gone, the session goes on.
type leaveReq struct {
	ID            string `json:"id"`
	SessionID     string `json:"session_id"`
	ParticipantID string `json:"participant_id"`
	Reason        string `json:"reason"`
}

func operatorName(raw json.RawMessage) string {
	var o struct {
		Name string `json:"name"`
	}
	if json.Unmarshal(raw, &o) == nil && o.Name != "" {
		return o.Name
	}
	var s string
	if json.Unmarshal(raw, &s) == nil {
		return s
	}
	return ""
}

// normalizeMode: only an explicit "no_prompt" skips the prompt; missing or
// unknown asks (the consent prompt is the default, fail closed).
func normalizeMode(m string) string {
	if m == "no_prompt" {
		return "no_prompt"
	}
	return "ask"
}

// consentOutcome maps a helper consent_result to the session_start error, or
// "" for a grant. Only the exact value "granted" grants.
func consentOutcome(result string) string {
	switch result {
	case "granted":
		return ""
	case "timeout":
		return "timeout"
	default:
		return "denied"
	}
}

func (m *Manager) reply(id string, fields map[string]any) {
	if id == "" {
		return
	}
	out := map[string]any{}
	for k, v := range fields {
		out[k] = v
	}
	out["t"], out["id"], out["ok"] = "res", id, true
	if err := m.up.Send(out); err != nil {
		m.logf("session: reply %s: %v", id, err)
	}
}

func (m *Manager) replyErr(id, code string) { m.replyErrDetail(id, code, "") }

// replyErrDetail is replyErr plus an optional free-text "detail" (backward
// compatible: relays ignoring it are unaffected).
func (m *Manager) replyErrDetail(id, code, detail string) {
	if id == "" {
		return
	}
	res := map[string]any{"t": "res", "id": id, "ok": false, "error": code}
	if detail != "" {
		res["detail"] = detail
	}
	if err := m.up.Send(res); err != nil {
		m.logf("session: reply %s: %v", id, err)
	}
}

// replyErrFields is replyErr plus extra keys (user_not_active carries "reason").
func (m *Manager) replyErrFields(id, code string, extra map[string]any) {
	if id == "" {
		return
	}
	res := map[string]any{}
	for k, v := range extra {
		res[k] = v
	}
	res["t"], res["id"], res["ok"], res["error"] = "res", id, false, code
	if err := m.up.Send(res); err != nil {
		m.logf("session: reply %s: %v", id, err)
	}
}

// start runs the whole session_start sequence. It answers the request exactly once.
func (m *Manager) start(req startReq) {
	if !ipc.ValidSessionID(req.SessionID) {
		m.replyErr(req.ID, "bad_request: invalid session_id")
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
	if req.Stream < 0 || req.Stream > 255 {
		m.replyErr(req.ID, "bad_request: invalid stream")
		return
	}
	op := cleanText(operatorName(req.Operator), 80)
	if op == "" {
		// The indicator must name the operator; no name, no session.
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

	ban := m.CheckConsentPolicy() // the PC admits nobody without its user's Allow
	ctx, cancel := context.WithCancel(context.Background())
	cl, logonOK := m.launcher.(ConsoleLauncher)
	logon := req.Logon && logonOK
	s := &sess{
		id: req.SessionID, stream: byte(req.Stream), mode: normalizeMode(req.Mode), kind: kind, operator: op,
		purpose: cleanText(req.Purpose, 500), ctx: ctx, cancel: cancel, state: stStarting,
		shots: map[[16]byte]*shot{},
	}
	if logon {
		s.mode = "no_prompt" // nobody could answer a prompt: the relay opened this start as a no_prompt one
		s.follow = true
	}
	if ban {
		s.mode = "ask" // a logon start stays `logon` and is refused below: nobody could answer
	}
	_, canTarget := m.launcher.(TargetLauncher)
	s.awaitPin = canTarget // until start() pins, SessionEvent ignores OS events: they are other users' as far as we know
	s.operators = []opRec{{pid: cleanText(req.ParticipantID, 64), name: op, kind: kind}}
	s.gate.m, s.gate.s, s.gate.kick = m, s, make(chan struct{}, 1)
	s.actions.kick = make(chan struct{}, 1)

	m.mu.Lock()
	// busy: an update swap holds new sessions off, the quick EXE already had its one session, this id is live,
	// a plain launcher (no TargetLauncher) runs one session, or the PC is at MaxSessions.
	if m.held || m.down || (m.quick && m.quickUsed) || m.sessions[s.id] != nil ||
		(!canTarget && len(m.sessions) > 0) || len(m.sessions) >= MaxSessions {
		m.mu.Unlock()
		cancel()
		m.replyErr(req.ID, "busy")
		return
	}
	if s.stream != 0 {
		for _, o := range m.sessions {
			if o.stream == s.stream {
				m.mu.Unlock()
				cancel()
				m.replyErr(req.ID, "bad_request: stream in use")
				return
			}
		}
	}
	m.sessions[s.id] = s
	m.quickUsed = true
	m.mu.Unlock()
	m.logf("session %s: start mode=%s requested=%q kind=%s operator=%q", s.id, s.mode, cleanText(req.Mode, 20), s.kind, s.operator)

	failDetail := func(code, detail string) {
		m.logf("session %s: refused: %s", s.id, code)
		m.end(s, EndStartRefused, false) // not sent to the relay (it got the error reply); the quick run tells it from a tunnel loss
		m.replyErrDetail(req.ID, code, detail)
	}
	fail := func(code string) { failDetail(code, "") }

	target := req.Target
	if target != nil && target.Empty() {
		target = nil // both keys unknown: the relay named nobody
	}
	tl, _ := m.launcher.(TargetLauncher)
	var onConsole bool
	if target != nil && !canTarget {
		fail("bad_request: target unsupported")
		return
	}
	if canTarget {
		// Pin the Windows session once: the helper, every respawn, the consent prompt and exec as user stay
		// there. The list is read now, so a stale relay list is corrected here.
		var u winusers.User
		// consolePick is the logon-screen pick: the console session (the user's when it is locked, else nobody); an unlocked
		// user there refuses (someone_present).
		consolePick := func() (winusers.User, bool) {
			c, ok := cl.ConsoleSession()
			if !ok {
				fail("no_user") // no console session at this moment (a logoff / switch-user transition)
				return winusers.User{}, false
			}
			pick, r := winusers.StartConsolePick(cl.Users(), c)
			if r != nil {
				m.logf("session %s: refused: %s %s", s.id, r.Code, r.Reason)
				m.end(s, EndStartRefused, false)
				m.replyErrFields(req.ID, r.Code, map[string]any{"reason": r.Reason})
				return winusers.User{}, false
			}
			return pick, true
		}
		switch {
		case target != nil:
			pick, r := winusers.Pick(tl.Users(), *target, s.mode)
			if r.IsDisconnected() && logon {
				// A disconnected session has no display; the logon screen of the console is what can be shown.
				m.logf("session %s: target is disconnected: logon screen of the console instead", s.id)
				p, ok := consolePick()
				if !ok {
					return
				}
				u = p
				break
			}
			if r != nil {
				m.logf("session %s: refused: %s %s", s.id, r.Code, r.Reason)
				m.end(s, EndStartRefused, false)
				extra := map[string]any{}
				if r.Reason != "" {
					extra["reason"] = r.Reason
				}
				m.replyErrFields(req.ID, r.Code, extra)
				return
			}
			u = pick
		case logon:
			p, ok := consolePick()
			if !ok {
				return
			}
			u = p
		default:
			// No target: the relay decides target_required from a list that may be stale, and an old relay never
			// sends one, so the live list decides here. Several active users: nobody is picked for them.
			users := tl.Users()
			win, has := tl.DefaultSession()
			pick, found, r := winusers.PickDefault(users, win, has)
			if r != nil {
				m.logf("session %s: refused: %s", s.id, r.Code)
				m.end(s, EndStartRefused, false)
				m.replyErrFields(req.ID, r.Code, nil)
				return
			}
			if found {
				u = pick
			} else {
				if !has {
					fail("no_user")
					return
				}
				u.WinSession = win
				for _, e := range users {
					if e.WinSession == win {
						u = e
						break
					}
				}
			}
		}
		// Under the PC's policy only a signed-in, connected user can be asked: never the logon screen, a disconnected
		// session or a logon start.
		if ban && (logon || u.SID == "" || u.State != winusers.StateActive) {
			failDetail("no_user", detailNobodyToAsk)
			return
		}
		// A prompt goes only to an unlocked user. (A logon start is never `ask` here: under the policy it was refused above.)
		if s.mode == "ask" && u.Locked {
			m.logf("session %s: Windows session %d is locked: its user is not asked", s.id, u.WinSession)
			failDetail("no_user", m.lockedDetail())
			return
		}
		if logon {
			if c, ok := cl.ConsoleSession(); ok {
				onConsole = c == u.WinSession
			}
		}
		// One support session per Windows session: checked here, atomically with setting the pin, so two
		// concurrent starts that pick the same Windows session cannot both go on (the relay joins instead).
		m.mu.Lock()
		clash := false
		for _, o := range m.sessions {
			if o != s && o.winSet && o.win == u.WinSession {
				clash = true
				break
			}
		}
		if !clash {
			s.win, s.winSet, s.targetSID, s.targetLogin = u.WinSession, true, u.SID, u.Login
			s.onConsole = onConsole
			s.actions.target(u.SID)
		}
		m.mu.Unlock()
		if clash {
			m.logf("session %s: refused: Windows session %d already has a support session", s.id, u.WinSession)
			m.end(s, EndStartRefused, false)
			m.replyErrDetail(req.ID, "busy", fmt.Sprintf("windows session %d already has a support session", u.WinSession))
			return
		}
		m.logf("session %s: pinned to Windows session %d", s.id, u.WinSession)
	}
	// A pinned target is active (or reached with no_prompt) by the pick; otherwise somebody must be there to
	// answer the consent prompt.
	if s.mode == "ask" && target == nil && !m.launcher.UserPresent() {
		if ban {
			failDetail("no_user", detailNobodyToAsk)
		} else {
			fail("no_user")
		}
		return
	}
	hctx, hcancel := context.WithTimeout(s.ctx, m.t.Hello)
	hc, err := m.bringUp(hctx, s)
	hcancel()
	if err != nil {
		if errors.Is(err, ErrNoUser) {
			fail("no_user")
		} else {
			m.logf("session %s: helper bring-up failed: %v", s.id, err)
			failDetail(ClassifyLaunchError(err), err.Error())
		}
		return
	}

	consent := "not_required"
	if s.mode == "ask" {
		if m.userLocked(s.win) { // read again: bringing the helper up takes time
			m.logf("session %s: Windows session %d is locked: its user is not asked", s.id, s.win)
			failDetail("no_user", m.lockedDetail())
			return
		}
		if err := hc.send(map[string]any{"t": "consent_request", "operator": s.operator, "mode": s.mode,
			"kind": s.kind, "purpose": s.purpose, "timeout_s": timeoutS}); err != nil {
			fail("helper_failed")
			return
		}
		m.tellAccess(s, Access{Kind: AccessRequest, Operator: AccessOperator{s.operator, s.kind}, Purpose: s.purpose,
			Until: time.Now().Add(time.Duration(timeoutS) * time.Second)})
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
			code = "timeout"
		}
		timer.Stop()
		if code != "" {
			// A session that ended meanwhile reads as timeout here; tellAccess then says nothing.
			switch code {
			case "denied":
				m.tellAccess(s, Access{Kind: AccessRefused})
			case "timeout":
				m.tellAccess(s, Access{Kind: AccessTimeout})
			}
			fail(code)
			return
		}
		// told at once: the indicator may take a while, and the prompt is gone
		m.tellAccess(s, Access{Kind: AccessAnswered})
		if m.userLocked(s.win) { // read again: the screen may have been locked while the prompt was up
			m.logf("session %s: allowed while Windows session %d is locked: refused", s.id, s.win)
			failDetail("no_user", m.lockedDetail())
			return
		}
		consent = "granted"
	}

	if err := m.confirmIndicator(s, hc, m.t.Indicator); err != nil {
		m.logf("session %s: indicator not confirmed: %v", s.id, err)
		fail("helper_failed")
		return
	}

	if consent != "granted" {
		m.CheckConsentPolicy() // it may have come on while the start was being opened
	}
	m.mu.Lock()
	if s.state != stStarting || s.hc != hc {
		m.mu.Unlock()
		fail("timeout")
		return
	}
	if s.abortReq {
		m.mu.Unlock()
		m.logf("session %s: aborted on the PC before it became active", s.id)
		m.end(s, "client_abort", true)
		m.replyErr(req.ID, "client_abort")
		return
	}
	if hc.upLocked() != upActive {
		m.mu.Unlock()
		m.logf("session %s: the helper or its indicator was lost before it became active", s.id)
		fail("helper_failed")
		return
	}
	if m.consentOn && consent != "granted" {
		m.mu.Unlock()
		failDetail("denied", detailNotAsked)
		return
	}
	s.openGranted = consent == "granted"
	for i := range s.operators { // only the opener can be there: a join needs an active session
		s.operators[i].granted, s.operators[i].covered = s.openGranted, s.openGranted
	}
	s.state = stActive
	s.indicatorOK = true
	if len(s.operators) > 0 { // the opener may have been told to leave during the start
		m.accessLocked(s, Access{Kind: AccessConnected, Operator: AccessOperator{s.operators[0].name, s.operators[0].kind}})
	} else {
		m.accessLocked(s, Access{Kind: AccessClosed}) // nobody to name: the answered request is over
	}
	aiActions := m.aiActions
	m.mu.Unlock()
	if aiActions {
		s.actions.changed() // the first state of the rows
		go m.actionPump(s)
	}
	m.resetScreen(s)
	s.meter.activate(m.readScreenStats(s))
	m.takeAckPeak(s) // the acks of a session that had the stream before are not this one's
	go m.picturePump(s)
	go m.watchPictures(s)
	m.logf("session %s: active (consent=%s)", s.id, consent)
	res := map[string]any{"consent": consent}
	if s.winSet {
		var sid, login any // null: nobody is there (the login screen in no_prompt)
		if s.targetSID != "" {
			sid = s.targetSID
		}
		if s.targetLogin != "" {
			login = s.targetLogin
		}
		res["target"] = map[string]any{"win_session": s.win, "sid": sid, "login": login}
	}
	if logonOK {
		res["screen"] = m.screenOf(s)
	}
	m.reply(req.ID, res)
	if logonOK && s.winSet {
		m.sendTarget(s, true) // after the answer; a helper `desktop` that came in between is in it
	}
	if s.follow {
		go m.followPoll(s)
	}
	m.startActivated(s, hc, restartFirst)
}

// bringUp launches a helper generation for s and waits for its hello. A helper that does not get that far is closed.
func (m *Manager) bringUp(ctx context.Context, s *sess) (*helperConn, error) {
	var h Helper
	var err error
	m.mu.Lock()
	win, pinned, sid := s.win, s.winSet, s.targetSID
	m.mu.Unlock()
	if tl, ok := m.launcher.(TargetLauncher); ok && pinned {
		// never a re-pick: a respawn stays in the target's session, and only while it still holds the target
		h, err = tl.LaunchIn(WithPin(ctx, sid), s.id, win)
	} else {
		h, err = m.launcher.Launch(ctx, s.id)
	}
	if err != nil {
		return nil, err
	}
	m.mu.Lock()
	if s.state == stEnded {
		m.mu.Unlock()
		_ = h.Close()
		return nil, errors.New("session ended")
	}
	s.gen++
	hc := newHelperConn(h, s.gen)
	s.hc = hc
	m.mu.Unlock()
	go m.readHelper(s, hc)
	fail := func(err error) (*helperConn, error) {
		hc.close()
		return nil, err
	}

	select {
	case hello := <-hc.hello:
		if hello.SessionID != s.id {
			return fail(fmt.Errorf("helper hello for session %q", hello.SessionID))
		}
		if hello.PID != 0 && hello.PID != h.PID() {
			return fail(fmt.Errorf("helper hello pid %d, launched %d", hello.PID, h.PID()))
		}
		if len(hello.Monitors) > 0 && string(hello.Monitors) != "null" {
			_ = m.up.Send(map[string]any{"t": "monitors", "session_id": s.id, "list": hello.Monitors})
		}
		return hc, nil
	case <-hc.lost:
		return fail(errors.New("helper exited before hello (exit code is in the daemon log)"))
	case <-ctx.Done():
		return fail(fmt.Errorf("helper hello: %w", ctx.Err()))
	}
}

// indicatorShow is the indicator_show message to hc for the operators connected NOW: `operator`/`kind` keep the old
// single-name shape (the first operator), `operators` lists everyone. hc notes which version of the list it is.
func (m *Manager) indicatorShow(s *sess, hc *helperConn) map[string]any {
	m.mu.Lock()
	defer m.mu.Unlock()
	hc.listVer = s.opsVer
	list := make([]map[string]any, 0, len(s.operators))
	for _, o := range s.operators {
		list = append(list, map[string]any{"name": o.name, "kind": o.kind})
	}
	msg := map[string]any{"t": "indicator_show", "operator": s.operator, "kind": s.kind, "operators": list}
	if len(s.operators) > 0 {
		msg["operator"], msg["kind"] = s.operators[0].name, s.operators[0].kind
	}
	if m.aiActions && s.hasAILocked() {
		msg["ai_actions"] = true // the window reserves the action rows in this same relabel
	}
	return msg
}

// errIndicatorNotShown is confirmIndicator's error when the helper says it could not show the indicator.
var errIndicatorNotShown = errors.New("helper reported the indicator is not shown")

// errConfirmedThenLost is confirmIndicator's error when the helper confirmed and was lost, and the wait took the loss
// first.
var errConfirmedThenLost = errors.New("helper lost")

// confirmNew is confirmIndicator for the new helper of a respawn or a move. Its confirmation counts also when the
// loss is right behind it: the activation step sees the loss, whichever of the two the wait took first.
func (m *Manager) confirmNew(s *sess, hc *helperConn, timeout time.Duration) error {
	err := m.confirmIndicator(s, hc, timeout)
	if errors.Is(err, errConfirmedThenLost) {
		return nil
	}
	return err
}

// confirmIndicator shows the indicator and waits for the helper's positive
// confirmation. Anything else (shown:false, abort, lost helper, timeout,
// session ended) is an error.
func (m *Manager) confirmIndicator(s *sess, hc *helperConn, timeout time.Duration) error {
	// One indicator change at a time, list built inside the lock so what the helper receives last is the newest list, and a
	// stale answer to an earlier show cannot satisfy this wait.
	s.indMu.Lock()
	defer s.indMu.Unlock()
	// The session may have ended while this waited for its turn: its helper is not shown another list.
	if s.ctx.Err() != nil {
		return errors.New("session ended")
	}
	drain(hc.indicator)
	if err := hc.send(m.indicatorShow(s, hc)); err != nil {
		return err
	}
	t := time.NewTimer(timeout)
	defer t.Stop()
	select {
	case ok := <-hc.indicator:
		if !ok {
			return errIndicatorNotShown
		}
		return nil
	case <-hc.lost:
		// A helper ends its run right after it reported that: the report, read before the loss, still counts.
		select {
		case ok := <-hc.indicator:
			if !ok {
				return errIndicatorNotShown
			}
			return errConfirmedThenLost
		default:
		}
		return errors.New("helper lost")
	case <-t.C:
		return errors.New("no indicator confirmation")
	case <-s.ctx.Done():
		return errors.New("session ended")
	}
}

// end tears s down. by != "" with notify sends session_ended to the relay.
// Order: stream_stop, then indicator_hide, then the helper is closed, so the
// indicator never disappears while frames can still be captured. That helper
// teardown runs on its own goroutine (Shutdown waits for it); only s is touched,
// never another session's helper.
func (m *Manager) end(s *sess, by string, notify bool) {
	m.mu.Lock()
	if s.state == stEnded {
		m.mu.Unlock()
		return
	}
	s.state = stEnded
	m.accessLocked(s, Access{Kind: AccessEnded}) // under this lock: nothing is told after it
	s.indicatorOK = false
	hc := s.hc
	shots := s.shots
	s.shots = nil
	if m.sessions[s.id] == s {
		delete(m.sessions, s.id)
	}
	quick := m.quick
	onEnded := m.quickEnded
	note := s.endNote
	async := hc != nil && !quick
	if async {
		m.teardown.Add(1) // counted before the lock is dropped: a Shutdown that sees this session gone also sees its teardown
	}
	m.mu.Unlock()

	s.cancel()
	s.gate.stop()
	m.logf("session %s: pictures: %s; %s", s.id, &s.pics, m.pictureTotals(s))
	// The helper teardown (stream_stop, indicator_hide, close: up to seconds when the helper is stuck) must not
	// hold up the caller: stop() runs on the link read goroutine, and another session's input is behind it. It
	// keeps its order. The quick EXE has one session and its callback may end the process: there it is synchronous.
	if hc != nil {
		teardown := func() {
			_ = hc.send(map[string]any{"t": "stream_stop"})
			_ = hc.send(map[string]any{"t": "indicator_hide"})
			hc.close()
		}
		if quick {
			teardown()
		} else {
			go func() {
				defer m.teardown.Done()
				teardown()
			}()
		}
	}
	for _, sh := range shots {
		sh.finish(errors.New("session_ended"))
	}
	m.uploads.CancelOwner(s.id)
	m.resetScreen(s)
	if notify && by != "" {
		msg := map[string]any{"t": "session_ended", "session_id": s.id, "by": by, "at": m.now().Unix()}
		if note != "" {
			msg["detail"] = note
		}
		if err := m.up.Send(msg); err != nil {
			m.logf("session %s: session_ended: %v", s.id, err)
		}
	}
	m.logf("session %s: ended (%s)", s.id, by)
	if onEnded != nil {
		onEnded(by)
	}
}

// helperGone runs when a helper generation's pipe closes.
func (m *Manager) helperGone(s *sess, hc *helperConn) {
	m.mu.Lock()
	if s.hc != hc || s.state != stActive {
		// stale generation, ended, or start/respawn/follow looks at hc.lost itself
		m.mu.Unlock()
		return
	}
	follow := s.follow
	m.mu.Unlock()
	if follow {
		// A logoff often kills the helper before its event arrives: the session may be on its way to another
		// Windows session, so the same routine as a console move decides where the next helper goes.
		m.relocate(s, "helper lost", false, true)
		return
	}
	m.respawn(s, "helper lost", true)
}

// respawn replaces the helper of an active session. The new helper must
// confirm the indicator within Timeouts.Respawn, else the session ends
// (helper_lost). A helper lost between that and the activation is replaced in turn, counted toward MaxRespawns.
// No stream, input or op is served in between.
func (m *Manager) respawn(s *sess, why string, counted bool) {
	m.mu.Lock()
	if s.state != stActive {
		m.mu.Unlock()
		return
	}
	s.state = stRespawning
	s.indicatorOK = false
	old := s.hc
	if counted {
		s.respawns++
	}
	n := s.respawns
	m.mu.Unlock()
	s.gate.reset()
	if old != nil {
		old.close()
	}
	m.resetScreen(s)
	m.logf("session %s: respawning helper (%s, #%d)", s.id, why, n)
	if n > MaxRespawns {
		m.end(s, "helper_lost", true)
		return
	}
	go func() {
		for s.ctx.Err() == nil {
			ctx, cancel := context.WithTimeout(s.ctx, m.t.Respawn)
			hc, err := m.bringUp(ctx, s)
			if err == nil {
				left := time.Until(deadlineOf(ctx))
				err = m.confirmNew(s, hc, left)
			}
			cancel()
			if err != nil {
				m.logf("session %s: respawn failed: %v", s.id, err)
				m.end(s, "helper_lost", true)
				return
			}
			switch m.respawnUp(s, hc) {
			case upLost:
				if !m.lostBeforeActive(s, hc) {
					return
				}
			case upHidden:
				m.hiddenBeforeActive(s)
				return
			default:
				return
			}
		}
	}()
}

// lostBeforeActive counts a helper lost before its session was marked active again. It reports whether another one may
// be brought up; over MaxRespawns the session ends (helper_lost).
func (m *Manager) lostBeforeActive(s *sess, hc *helperConn) bool {
	m.mu.Lock()
	s.respawns++
	n := s.respawns
	m.mu.Unlock()
	m.logf("session %s: helper lost before it became active (#%d)", s.id, n)
	if n > MaxRespawns {
		m.end(s, "helper_lost", true)
		return false
	}
	hc.close()
	return true
}

// hiddenBeforeActive ends a session whose new helper reported its indicator as not shown before the activation.
func (m *Manager) hiddenBeforeActive(s *sess) {
	m.logf("session %s: indicator lost before it became active", s.id)
	m.end(s, "helper_lost", true)
}

// upResult is the outcome of an activation step.
type upResult int

const (
	upActive upResult = iota // marked active
	upStale                  // superseded, ended, or ended here (consent); the caller stops
	upLost                   // the helper is lost; the session is still stRespawning
	upHidden                 // the helper said its indicator is not shown; the session is still stRespawning
)

// respawnUp marks the respawned session active again and re-arms the stream, unless hc is lost or its indicator is
// not shown by now.
func (m *Manager) respawnUp(s *sess, hc *helperConn) upResult {
	m.mu.Lock()
	if s.state != stRespawning || s.hc != hc {
		m.mu.Unlock()
		return upStale
	}
	if !m.consentOKLocked(s) {
		m.mu.Unlock()
		m.endUnconsented(s)
		return upStale
	}
	if up := hc.upLocked(); up != upActive {
		m.mu.Unlock()
		return up
	}
	s.state = stActive
	s.indicatorOK = true
	stale := hc.listVer != s.opsVer
	m.mu.Unlock()
	s.actions.changed() // the new helper has no rows' text yet
	if stale {
		m.relabelBehind(s, hc)
	}
	m.startActivated(s, hc, restartRespawn)
	return upActive
}

func deadlineOf(ctx context.Context) time.Time {
	if d, ok := ctx.Deadline(); ok {
		return d
	}
	return time.Now().Add(DefaultTimeouts.Respawn)
}

// readHelper pumps one helper generation's frames. It never blocks on the
// relay: tiles go to the session's queue, so an `abort` behind a burst of tiles
// is seen at once.
func (m *Manager) readHelper(s *sess, hc *helperConn) {
	defer func() {
		m.restoreCut(s, hc) // every end of a helper generation passes here
		close(hc.lost)
		m.helperGone(s, hc)
	}()
	for {
		f, err := hc.h.Recv()
		if err != nil {
			return
		}
		switch f.Kind {
		case ipc.KindTile:
			m.onTile(s, hc, f.Payload)
		case ipc.KindChunk:
			m.onShotChunk(s, hc, f.Payload)
		case ipc.KindJSON:
			m.onHelperJSON(s, hc, f.Payload)
		}
	}
}

func (m *Manager) onHelperJSON(s *sess, hc *helperConn, raw []byte) {
	var env struct {
		T      string          `json:"t"`
		Result string          `json:"result"`
		Shown  *bool           `json:"shown"`
		Text   string          `json:"text"`
		X      int             `json:"x"`
		Y      int             `json:"y"`
		List   json.RawMessage `json:"list"`
		Error  string          `json:"error"`
		Req    string          `json:"req"`
		// Desktop: H→S `desktop {desktop}`, the input desktop the helper now follows.
		Desktop string `json:"desktop"`
	}
	if json.Unmarshal(raw, &env) != nil {
		return
	}
	switch env.T {
	case "hello":
		var h helloMsg
		if json.Unmarshal(raw, &h) == nil {
			// The desktop is taken HERE, in the helper's reader (messages of one helper arrive in order), not in
			// bringUp when it later takes the hello off the channel: a `desktop` message that follows the hello at
			// once would otherwise be overwritten by the older hello value.
			m.mu.Lock()
			if s.hc == hc && h.SessionID == s.id {
				s.desktop = h.Desktop
				s.monitors = h.Monitors
			}
			m.mu.Unlock()
			offer(hc.hello, h)
		}
	case "consent_result":
		offer(hc.consent, env.Result)
	case "indicator_state":
		shown := env.Shown != nil && *env.Shown
		// A lost indicator is handled before the waiter is answered: a waiter woken first would still find the
		// session active and could show the indicator again.
		if !shown {
			m.indicatorLost(s, hc, env.Error)
		}
		offer(hc.indicator, shown)
	case "desktop":
		m.onDesktop(s, hc, env.Desktop)
	case "abort":
		m.onAbort(s, hc)
	case "clip", "clip_set_result":
		m.onClipAnswer(hc, env.Req, clipAnswer{text: env.Text, err: env.Error})
	case "probe_windows_result":
		m.onProbeResult(hc, raw)
	case "indicator_place_result":
		m.onPlaceResult(s, hc, raw)
	case "paste_result":
		m.onPasteResult(hc, raw)
	case "paste_restore":
		m.onPasteRestore(s, hc, raw)
	case "cursor":
		m.onCursor(s, hc, env.X, env.Y)
	case "screen_error":
		m.onScreenError(s, hc, raw)
	case "input_refused":
		m.onInputRefused(s, hc, raw)
	case "input_failed":
		m.onInputFailed(s, hc, raw)
	case "monitors":
		if len(env.List) > 0 {
			m.mu.Lock()
			if s.hc == hc {
				s.monitors = env.List
			}
			m.mu.Unlock()
		}
		if m.current(s, hc, true) && len(env.List) > 0 {
			_ = m.up.Send(map[string]any{"t": "monitors", "session_id": s.id, "list": env.List})
		}
	}
}

// current reports whether hc is s's live helper (and, with needActive, the
// indicator is confirmed).
func (m *Manager) current(s *sess, hc *helperConn, needActive bool) bool {
	m.mu.Lock()
	defer m.mu.Unlock()
	if s.hc != hc || s.state == stEnded {
		return false
	}
	return !needActive || s.servingLocked()
}

// onAbort: the PC user pressed Abort (or declined while the dialog was up).
func (m *Manager) onAbort(s *sess, hc *helperConn) {
	m.mu.Lock()
	st := s.state
	live := s.hc == hc
	if live && st == stStarting {
		// An abort in the gap after confirmIndicator (the window already shows "Прервать") finds both waits
		// consumed: start() checks this flag before it marks the session active.
		s.abortReq = true
	}
	m.mu.Unlock()
	if !live || st == stEnded {
		return
	}
	if st == stStarting {
		// start() is waiting: make both of its waits refuse.
		offer(hc.consent, "denied")
		offer(hc.indicator, false)
		return
	}
	m.logf("session %s: aborted on the PC", s.id)
	m.end(s, "client_abort", true)
}

// indicatorLost: the helper says the indicator is not (or no longer) shown.
// Mid-session that ends the session; it never continues without it. Before the activation it is noted on hc.
func (m *Manager) indicatorLost(s *sess, hc *helperConn, why string) {
	m.mu.Lock()
	active := s.hc == hc && s.state == stActive
	if !active {
		hc.notShown = true // the activation step looks at it
	}
	m.mu.Unlock()
	if active {
		m.logf("session %s: indicator lost (%s)", s.id, strings.TrimSpace(why))
		m.end(s, "helper_lost", true)
	}
}

func (m *Manager) onCursor(s *sess, hc *helperConn, x, y int) {
	m.mu.Lock()
	ok := s.hc == hc && s.servingLocked()
	if ok && s.hasCursor && s.lastCursor == [2]int{x, y} {
		ok = false
	}
	if ok {
		s.lastCursor, s.hasCursor = [2]int{x, y}, true
	}
	m.mu.Unlock()
	if ok {
		// session_id is set here from the daemon's own state (relay keys on it).
		_ = m.up.Send(map[string]any{"t": "cursor", "session_id": s.id, "x": x, "y": y})
	}
}
