// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package contracttest

import (
	"errors"
	"fmt"
	"syscall"
	"testing"
	"time"

	"github.com/abt-nz/it-support/daemon/core/ipc"
	"github.com/abt-nz/it-support/daemon/core/link"
	"github.com/abt-nz/it-support/daemon/core/session"
)

// The session state machine (§A session control + §E), black box. Every safeguard fails closed:
// consent (missing/unknown = denied) and the indicator gate (no session without a confirmed indicator).

var sectionAErrors = map[string]bool{"denied": true, "timeout": true, "no_user": true, "busy": true, "helper_failed": true, "helper_blocked": true}

func isOK(res jm) bool { ok, _ := res["ok"].(bool); return ok }

func mustRefuse(t *testing.T, res jm, what string) string {
	t.Helper()
	if isOK(res) {
		t.Fatalf("%s: the session was ACCEPTED (res=%v); it must be refused", what, res)
	}
	e, _ := res["error"].(string)
	if !sectionAErrors[e] {
		t.Fatalf("%s: error %q is not one of denied|timeout|no_user|busy|helper_failed|helper_blocked (res=%v)", what, e, res)
	}
	return e
}

func assertNothingStreams(t *testing.T, r *rig, h *fakeHelper) {
	t.Helper()
	for _, bad := range []string{"stream_start", "input", "clip_get", "clip_set", "screenshot"} {
		if n := len(h.got(bad)); n != 0 {
			t.Errorf("helper received %d %q although the session was refused", n, bad)
		}
	}
	if b := r.up.binaries(); len(b) != 0 {
		t.Errorf("%d binary frames reached the relay of a refused session", len(b))
	}
	if r.up.count("cursor") != 0 {
		t.Error("a cursor frame reached the relay of a refused session")
	}
	waitFor(t, 2*time.Second, "manager idle after a refusal", func() bool { return !r.m.Active() })
	waitFor(t, 2*time.Second, "helper closed after a refusal", h.closed)
}

func tileFrame(seq uint32, eof bool) ipc.Frame {
	fl := byte(link.TileFlagKeyframe)
	if eof {
		fl |= link.TileFlagEndOfFrame
	}
	return ipc.Frame{Kind: ipc.KindTile, Payload: link.EncodeTile(link.Tile{Flags: fl, Seq: seq, W: 64, H: 64, ScreenW: 1920, ScreenH: 1080,
		JPEG: []byte{0xff, 0xd8, 0xff, 0xd9}})}
}

// ---------- consent ----------

func TestAskGrantedFlow(t *testing.T) {
	r := newRig(t)
	r.start("r1", "s1", nil)
	res := r.waitRes("r1")
	if !isOK(res) || res["consent"] != "granted" {
		t.Fatalf("ask + granted + indicator shown must answer ok/granted, got %v", res)
	}
	h := r.l.helper(0)
	cr := h.got("consent_request")
	if len(cr) != 1 {
		t.Fatalf("ask mode shows exactly one consent prompt, got %d", len(cr))
	}
	if cr[0]["operator"] != "Ivan Operator" || cr[0]["mode"] != "ask" || cr[0]["kind"] != "manual" || cr[0]["purpose"] != "fix printer" {
		t.Errorf("consent_request fields: %v", cr[0])
	}
	if to, _ := cr[0]["timeout_s"].(float64); to <= 0 {
		t.Errorf("consent_request needs a positive timeout_s: %v", cr[0])
	}
	ind := h.got("indicator_show")
	if len(ind) != 1 || ind[0]["operator"] != "Ivan Operator" || ind[0]["kind"] != "manual" {
		t.Fatalf("indicator_show must name the operator: %v", ind)
	}
	if r.m.SessionID() != "s1" || !r.m.Active() {
		t.Fatalf("session must be active: id=%q", r.m.SessionID())
	}
}

func TestAskConsentNotGrantedIsRefused(t *testing.T) {
	cases := map[string]struct {
		script helperScript
		want   string // "" = any §A error
	}{
		"denied":                  {helperScript{consent: "denied", indicator: "shown"}, "denied"},
		"helper timeout":          {helperScript{consent: "timeout", indicator: "shown"}, "timeout"},
		"no answer at all":        {helperScript{consent: "silent", indicator: "shown"}, "timeout"},
		"unknown result yes":      {helperScript{consent: "yes", indicator: "shown"}, ""},
		"unknown result GRANTED":  {helperScript{consent: "GRANTED", indicator: "shown"}, ""},
		"unknown result accepted": {helperScript{consent: "accepted", indicator: "shown"}, ""},
		"empty result":            {helperScript{consent: "", indicator: "shown"}, ""},
		"granted with whitespace": {helperScript{consent: " granted", indicator: "shown"}, ""},
		"granted twice-as-string": {helperScript{consent: "granted,denied", indicator: "shown"}, ""},
	}
	for name, c := range cases {
		t.Run(name, func(t *testing.T) {
			r := newRig(t, c.script)
			r.start("r1", "s1", nil)
			e := mustRefuse(t, r.waitRes("r1"), name)
			if c.want != "" && e != c.want {
				t.Errorf("error %q, want %q", e, c.want)
			}
			assertNothingStreams(t, r, r.l.helper(0))
		})
	}
}

func TestMissingOrUnknownModeAsksForConsent(t *testing.T) {
	for name, mode := range map[string]any{"missing": nil, "empty": "", "garbage": "bogus", "wrong case": "NO_PROMPT", "padded": "no_prompt "} {
		t.Run(name, func(t *testing.T) {
			// The user denies: a missing/unknown mode must reach the user, who refuses.
			r := newRig(t, helperScript{consent: "denied", indicator: "shown"})
			r.start("r1", "s1", jm{"mode": mode})
			mustRefuse(t, r.waitRes("r1"), "mode "+name)
			h := r.l.helper(0)
			if len(h.got("consent_request")) != 1 {
				t.Fatalf("a %s mode must still show the consent prompt", name)
			}
			if got := h.got("consent_request")[0]["mode"]; got != "ask" {
				t.Errorf("the prompt's mode must be normalised to ask, got %v", got)
			}
			assertNothingStreams(t, r, h)
		})
	}
}

func TestMissingModeGrantedIsGrantedNotNotRequired(t *testing.T) {
	r := newRig(t)
	r.start("r1", "s1", jm{"mode": nil})
	res := r.waitRes("r1")
	if !isOK(res) || res["consent"] != "granted" {
		t.Fatalf("a request without mode is an ask session: %v", res)
	}
}

func TestNoPromptSkipsConsentButNotTheIndicator(t *testing.T) {
	r := newRig(t)
	r.start("r1", "s1", jm{"mode": "no_prompt"})
	res := r.waitRes("r1")
	if !isOK(res) || res["consent"] != "not_required" {
		t.Fatalf("no_prompt answers ok/not_required: %v", res)
	}
	h := r.l.helper(0)
	if n := len(h.got("consent_request")); n != 0 {
		t.Errorf("no_prompt must not show a consent prompt, got %d", n)
	}
	if len(h.got("indicator_show")) != 1 {
		t.Fatal("the indicator is shown in EVERY mode, no_prompt included")
	}
}

func TestAISessionIndicatorKind(t *testing.T) {
	r := newRig(t)
	r.start("r1", "s1", jm{"mode": "no_prompt", "kind": "ai"})
	if res := r.waitRes("r1"); !isOK(res) {
		t.Fatal(res)
	}
	ind := r.l.helper(0).got("indicator_show")
	if len(ind) != 1 || ind[0]["kind"] != "ai" {
		t.Fatalf("an AI session must tell the indicator kind=ai: %v", ind)
	}
}

func TestAbortWhileConsentIsPendingRefuses(t *testing.T) {
	r := newRig(t, helperScript{consent: "silent", indicator: "shown"})
	r.start("r1", "s1", jm{"consent_timeout_s": 30})
	waitFor(t, 2*time.Second, "consent prompt", func() bool { return r.l.helper(0) != nil && len(r.l.helper(0).got("consent_request")) == 1 })
	r.l.helper(0).push(jm{"t": "abort"})
	mustRefuse(t, r.waitRes("r1"), "abort during consent")
	assertNothingStreams(t, r, r.l.helper(0))
}

func TestConsentTimeoutIsHonouredAndBounded(t *testing.T) {
	// silent helper: the service's own timer (consent_timeout_s + grace) must refuse; it must not hang.
	r := newRig(t, helperScript{consent: "silent", indicator: "shown"})
	t0 := time.Now()
	r.start("r1", "s1", jm{"consent_timeout_s": 1})
	res := r.waitRes("r1")
	el := time.Since(t0)
	if e := mustRefuse(t, res, "silent helper"); e != "timeout" {
		t.Errorf("no answer = timeout, got %s", e)
	}
	if el < 900*time.Millisecond {
		t.Errorf("refused after %v, before the consent timeout (1 s) elapsed", el)
	}
	if el > 4*time.Second {
		t.Errorf("refused after %v: the service's own timer (timeout + grace) did not fire", el)
	}
}

// ---------- indicator gate ----------

func TestIndicatorMustBeConfirmed(t *testing.T) {
	for _, mode := range []string{"ask", "no_prompt"} {
		for name, sc := range map[string]helperScript{
			"helper reports shown:false": {consent: "granted", indicator: "hidden"},
			"helper never confirms":      {consent: "granted", indicator: "silent"},
		} {
			t.Run(mode+"/"+name, func(t *testing.T) {
				r := newRig(t, sc)
				t0 := time.Now()
				r.start("r1", "s1", jm{"mode": mode})
				e := mustRefuse(t, r.waitRes("r1"), name)
				if e != "helper_failed" {
					t.Logf("note: indicator failure answered %q (helper_failed is the expected code)", e)
				}
				if time.Since(t0) > 3*time.Second {
					t.Errorf("an unconfirmed indicator must refuse within the indicator timeout, took %v", time.Since(t0))
				}
				assertNothingStreams(t, r, r.l.helper(0))
			})
		}
	}
}

func TestNothingIsServedBeforeTheIndicatorIsUp(t *testing.T) {
	// The helper does not confirm the indicator; the relay (a hostile or racing one) keeps sending work.
	r := newRig(t, helperScript{consent: "granted", indicator: "silent"})
	r.start("r1", "s1", jm{"mode": "no_prompt"})
	h := func() *fakeHelper { return r.l.helper(0) }
	waitFor(t, 2*time.Second, "indicator_show", func() bool { return h() != nil && len(h().got("indicator_show")) == 1 })
	// the helper streams tiles/cursor anyway
	h().pushFrame(tileFrame(1, true))
	h().push(jm{"t": "cursor", "x": 1, "y": 2})
	// the relay already pushes requests for the not-yet-open session
	r.deliver(jm{"t": "screen_config", "session_id": "s1", "monitor": 0, "fps_max": 2, "quality": 60, "keyframe": true})
	r.deliver(jm{"t": "input", "session_id": "s1", "ev": []jm{{"k": "key", "code": "KeyA", "down": true}}})
	for i, req := range []jm{
		{"t": "exec", "id": "e1", "session_id": "s1", "shell": "cmd", "command": "echo hi", "run_as": "system", "timeout_s": 5, "max_output": 1048576},
		{"t": "file_list", "id": "e2", "session_id": "s1", "path": "/"},
		{"t": "clip_get", "id": "e3", "session_id": "s1"},
		{"t": "clip_set", "id": "e4", "session_id": "s1", "text": "x"},
		{"t": "screenshot", "id": "e5", "session_id": "s1", "monitor": 0, "transfer_id": "00112233-4455-6677-8899-aabbccddeeff"},
		{"t": "file_get", "id": "e6", "session_id": "s1", "transfer_id": "00112233-4455-6677-8899-aabbccddeeff", "path": "/etc/hostname", "max_bytes": 1000},
		{"t": "job_start", "id": "e7", "session_id": "s1", "job_id": "j_00000000000000a1", "participant_id": "p1", "shell": "cmd", "command": "echo hi", "run_as": "system", "timeout_s": 5, "max_output": 1024},
		{"t": "job_status", "id": "e8", "session_id": "s1", "job_id": "j_00000000000000a1"},
		{"t": "job_output", "id": "e9", "session_id": "s1", "job_id": "j_00000000000000a1", "stream": "stdout", "offset": 0, "max_bytes": 100},
	} {
		_ = i
		r.deliver(req)
	}
	res := r.waitRes("r1")
	mustRefuse(t, res, "indicator never confirmed")
	for _, id := range []string{"e1", "e2", "e3", "e4", "e5", "e6", "e7", "e8", "e9"} {
		if m := r.up.find("res", id); m != nil && isOK(m) {
			t.Errorf("request %s was served (ok) while no indicator was confirmed: %v", id, m)
		}
	}
	hp := h()
	for _, bad := range []string{"stream_start", "input", "clip_get", "clip_set", "screenshot"} {
		if n := len(hp.got(bad)); n != 0 {
			t.Errorf("helper was told %q %d times before/without a confirmed indicator", bad, n)
		}
	}
	if len(r.up.binaries()) != 0 || r.up.count("cursor") != 0 {
		t.Errorf("tiles/cursor from an indicator-less session leaked to the relay: bin=%d cursor=%d", len(r.up.binaries()), r.up.count("cursor"))
	}
}

func TestIndicatorShowPrecedesStreamStart(t *testing.T) {
	r := newRig(t)
	r.start("r1", "s1", nil)
	if res := r.waitRes("r1"); !isOK(res) {
		t.Fatal(res)
	}
	r.deliver(jm{"t": "screen_config", "session_id": "s1", "monitor": 0, "fps_max": 2, "quality": 60, "keyframe": true})
	h := r.l.helper(0)
	waitFor(t, 2*time.Second, "stream_start", func() bool { return len(h.got("stream_start")) >= 1 })
	if i, s := h.index("indicator_show"), h.index("stream_start"); i < 0 || i > s {
		t.Fatalf("indicator_show (#%d) must come before stream_start (#%d)", i, s)
	}
	if ci := h.index("consent_request"); ci > h.index("stream_start") {
		t.Fatal("consent_request must come before stream_start")
	}
	ss := h.got("stream_start")[0]
	if ss["fps_max"] != float64(2) || ss["quality"] != float64(60) || ss["monitor"] != float64(0) {
		t.Errorf("stream_start must carry screen_config's values: %v", ss)
	}
}

func TestIndicatorLossMidSessionEndsIt(t *testing.T) {
	r := newRig(t)
	r.start("r1", "s1", nil)
	if res := r.waitRes("r1"); !isOK(res) {
		t.Fatal(res)
	}
	h := r.l.helper(0)
	h.push(jm{"t": "indicator_state", "shown": false, "error": "window lost"})
	waitFor(t, 3*time.Second, "session_ended", func() bool { return r.up.count("session_ended") >= 1 })
	if end := r.up.find("session_ended", ""); end["session_id"] != "s1" || end["by"] == "" {
		t.Fatalf("session_ended: %v", end)
	}
	waitFor(t, 2*time.Second, "idle", func() bool { return !r.m.Active() })
}

// ---------- user / launch failures ----------

func TestNoUserInAskModeNeverLaunchesAHelper(t *testing.T) {
	r := newRig(t)
	r.l.user = false
	r.start("r1", "s1", nil)
	if e := mustRefuse(t, r.waitRes("r1"), "no user"); e != "no_user" {
		t.Errorf("error %q, want no_user", e)
	}
	if r.l.launches() != 0 {
		t.Error("ask mode with nobody logged on has nobody to ask: no helper may be launched")
	}
	if r.m.Active() {
		t.Error("manager must be idle")
	}
}

func TestLaunchFailures(t *testing.T) {
	for name, c := range map[string]struct {
		err  error
		want string
	}{
		"no session":    {session.ErrNoUser, "no_user"},
		"launch error":  {errors.New("boom"), "helper_failed"},
		"bare errno":    {syscall.Errno(5), "helper_failed"}, // pipe/token step: not a block
		"blocked spawn": {fmt.Errorf("svchost: start helper: %w: %w", session.ErrHelperBlocked, syscall.Errno(225)), "helper_blocked"},
	} {
		t.Run(name, func(t *testing.T) {
			r := newRig(t)
			r.l.failWith = c.err
			r.start("r1", "s1", jm{"mode": "no_prompt"})
			res := r.waitRes("r1")
			if e := mustRefuse(t, res, name); e != c.want {
				t.Errorf("error %q, want %q", e, c.want)
			}
			if c.want == "helper_blocked" {
				if d, _ := res["detail"].(string); d == "" {
					t.Errorf("helper_blocked refusal carries no detail: %v", res)
				}
			}
			waitFor(t, 2*time.Second, "idle", func() bool { return !r.m.Active() })
		})
	}
}

func TestHelperThatNeverSaysHelloIsHelperFailed(t *testing.T) {
	r := newRig(t, helperScript{consent: "granted", indicator: "shown", noHello: true})
	r.start("r1", "s1", jm{"mode": "no_prompt"})
	mustRefuse(t, r.waitRes("r1"), "no hello")
	waitFor(t, 2*time.Second, "idle", func() bool { return !r.m.Active() })
}

// ---------- one session at a time ----------

func TestSecondSessionIsBusy(t *testing.T) {
	r := newRig(t)
	r.start("r1", "s1", nil)
	if !isOK(r.waitRes("r1")) {
		t.Fatal("first session must open")
	}
	r.start("r2", "s2", nil)
	if e := mustRefuse(t, r.waitRes("r2"), "second session"); e != "busy" {
		t.Errorf("error %q, want busy", e)
	}
	if r.m.SessionID() != "s1" || !r.m.Active() {
		t.Fatalf("the first session must be untouched, current=%q", r.m.SessionID())
	}
	if r.l.launches() != 1 {
		t.Errorf("a busy refusal must not launch another helper (%d launches)", r.l.launches())
	}
}

func TestHoldIdleGate(t *testing.T) {
	r := newRig(t)
	rel, ok := r.m.HoldIdle()
	if !ok || rel == nil {
		t.Fatal("idle manager must grant the hold")
	}
	r.start("r1", "s1", nil)
	if e := mustRefuse(t, r.waitRes("r1"), "session while an update swap holds the gate"); e != "busy" {
		t.Errorf("error %q, want busy", e)
	}
	rel()
	r.start("r2", "s2", nil)
	if res := r.waitRes("r2"); !isOK(res) {
		t.Fatalf("after release a session must open: %v", res)
	}
	if _, ok := r.m.HoldIdle(); ok {
		t.Fatal("HoldIdle must report ok=false while a session is active (update deferred)")
	}
}

// ---------- ending ----------

func TestAbortOnThePCEndsTheSessionAtOnce(t *testing.T) {
	r := newRig(t)
	r.start("r1", "s1", nil)
	if !isOK(r.waitRes("r1")) {
		t.Fatal("open")
	}
	r.deliver(jm{"t": "screen_config", "session_id": "s1", "monitor": 0, "fps_max": 5, "quality": 60, "keyframe": true})
	h := r.l.helper(0)
	h.pushFrame(tileFrame(1, true))
	waitFor(t, 2*time.Second, "tile forwarded while active", func() bool { return len(r.up.binaries()) == 1 })
	h.push(jm{"t": "abort"})
	waitFor(t, 2*time.Second, "session_ended", func() bool { return r.up.count("session_ended") == 1 })
	end := r.up.find("session_ended", "")
	if end["by"] != "client_abort" || end["session_id"] != "s1" || end["at"] == nil {
		t.Fatalf("Abort => session_ended{by:client_abort, session_id, at}: %v", end)
	}
	waitFor(t, 2*time.Second, "idle", func() bool { return !r.m.Active() })
	waitFor(t, 2*time.Second, "helper terminated", h.closed)
	// nothing leaves the PC after that
	n := len(r.up.binaries())
	h.pushFrame(tileFrame(2, true))
	r.deliver(jm{"t": "input", "session_id": "s1", "ev": []jm{{"k": "move", "x": 1, "y": 1}}})
	r.deliver(jm{"t": "clip_get", "id": "c1", "session_id": "s1"})
	time.Sleep(150 * time.Millisecond)
	if len(r.up.binaries()) != n {
		t.Error("a tile reached the relay after Abort")
	}
	if m := r.up.find("res", "c1"); m != nil && isOK(m) {
		t.Error("a clipboard request was served after Abort")
	}
	if r.up.count("session_ended") != 1 {
		t.Errorf("session_ended must be sent once, got %d", r.up.count("session_ended"))
	}
}

func TestRelaySessionStopEndsAndHidesTheIndicator(t *testing.T) {
	r := newRig(t)
	r.start("r1", "s1", nil)
	if !isOK(r.waitRes("r1")) {
		t.Fatal("open")
	}
	h := r.l.helper(0)
	r.deliver(jm{"t": "session_stop", "session_id": "OTHER", "reason": "operator_close"})
	time.Sleep(100 * time.Millisecond)
	if !r.m.Active() {
		t.Fatal("a session_stop for another session id must not end the running one")
	}
	r.deliver(jm{"t": "session_stop", "session_id": "s1", "reason": "operator_close"})
	waitFor(t, 2*time.Second, "idle", func() bool { return !r.m.Active() })
	waitFor(t, 2*time.Second, "helper terminated", h.closed)
	if len(h.got("indicator_hide")) == 0 && !h.closed() {
		t.Error("the indicator must go away when the session ends")
	}
}

func TestTunnelDropEndsTheSession(t *testing.T) {
	r := newRig(t)
	r.start("r1", "s1", nil)
	if !isOK(r.waitRes("r1")) {
		t.Fatal("open")
	}
	h := r.l.helper(0)
	r.m.OnDisconnected(errors.New("tunnel gone"))
	waitFor(t, 2*time.Second, "idle", func() bool { return !r.m.Active() })
	waitFor(t, 2*time.Second, "helper terminated", h.closed)
}

func TestShutdownAndCloseTellTheRelayWhy(t *testing.T) {
	r := newRig(t)
	r.start("r1", "s1", nil)
	if !isOK(r.waitRes("r1")) {
		t.Fatal("open")
	}
	r.m.Shutdown("service_stop")
	waitFor(t, 2*time.Second, "session_ended", func() bool { return r.up.count("session_ended") >= 1 })
	if end := r.up.find("session_ended", ""); end["by"] != "service_stop" {
		t.Fatalf("by=%v", end["by"])
	}
	waitFor(t, 2*time.Second, "idle", func() bool { return !r.m.Active() })
}

func TestLogoffOfTheConsentingUserEndsTheSession(t *testing.T) {
	r := newRig(t)
	r.start("r1", "s1", nil)
	if !isOK(r.waitRes("r1")) {
		t.Fatal("open")
	}
	h := r.l.helper(0)
	r.m.SessionEvent(session.EvLogoff, h.OSSession())
	waitFor(t, 2*time.Second, "session_ended", func() bool { return r.up.count("session_ended") == 1 })
	if end := r.up.find("session_ended", ""); end["by"] != "user_logoff" {
		t.Fatalf("logoff => by=user_logoff, got %v", end["by"])
	}
	waitFor(t, 2*time.Second, "idle", func() bool { return !r.m.Active() })
}

// ---------- helper death and respawn ----------

func TestHelperCrashIsRespawnedAndIndicatorReconfirmed(t *testing.T) {
	r := newRig(t, happy, happy)
	r.start("r1", "s1", nil)
	if !isOK(r.waitRes("r1")) {
		t.Fatal("open")
	}
	r.l.helper(0).die()
	waitFor(t, 3*time.Second, "respawn", func() bool { return r.l.launches() == 2 })
	h2 := r.l.helper(1)
	waitFor(t, 2*time.Second, "indicator_show on the respawned helper", func() bool { return len(h2.got("indicator_show")) == 1 })
	time.Sleep(200 * time.Millisecond)
	if !r.m.Active() || r.up.count("session_ended") != 0 {
		t.Fatalf("a respawned helper that confirms the indicator keeps the session alive (ended=%d)", r.up.count("session_ended"))
	}
}

func TestHelperCrashWithoutIndicatorEndsTheSession(t *testing.T) {
	for name, scripts := range map[string][]helperScript{
		"respawned helper never confirms": {happy, {consent: "granted", indicator: "silent"}},
		"respawned helper cannot show it": {happy, {consent: "granted", indicator: "hidden"}},
	} {
		t.Run(name, func(t *testing.T) {
			r := newRig(t, scripts...)
			r.start("r1", "s1", nil)
			if !isOK(r.waitRes("r1")) {
				t.Fatal("open")
			}
			r.l.helper(0).die()
			waitFor(t, 4*time.Second, "session_ended", func() bool { return r.up.count("session_ended") >= 1 })
			if end := r.up.find("session_ended", ""); end["by"] != "helper_lost" || end["session_id"] != "s1" {
				t.Fatalf("session_ended %v, want by=helper_lost", end)
			}
			waitFor(t, 2*time.Second, "idle", func() bool { return !r.m.Active() })
		})
	}
}

func TestHelperCrashAndRelaunchFailureEndsTheSession(t *testing.T) {
	r := newRig(t)
	r.start("r1", "s1", nil)
	if !isOK(r.waitRes("r1")) {
		t.Fatal("open")
	}
	r.l.mu.Lock()
	r.l.failWith, r.l.failFrom = errors.New("no console session"), 2
	r.l.mu.Unlock()
	r.l.helper(0).die()
	waitFor(t, 4*time.Second, "session_ended", func() bool { return r.up.count("session_ended") >= 1 })
	if end := r.up.find("session_ended", ""); end["by"] != "helper_lost" {
		t.Fatalf("by=%v", end["by"])
	}
}

func TestLockRespawnsHelperAndNeedsTheIndicatorAgain(t *testing.T) {
	r := newRig(t, happy, happy)
	r.start("r1", "s1", nil)
	if !isOK(r.waitRes("r1")) {
		t.Fatal("open")
	}
	r.m.SessionEvent(session.EvLock, r.l.helper(0).OSSession())
	waitFor(t, 3*time.Second, "respawn on lock", func() bool { return r.l.launches() == 2 })
	h2 := r.l.helper(1)
	waitFor(t, 2*time.Second, "indicator re-confirmed", func() bool { return len(h2.got("indicator_show")) == 1 })
	time.Sleep(150 * time.Millisecond)
	if !r.m.Active() {
		t.Fatal("session must survive a lock when the new helper shows the indicator")
	}
}

// ---------- input and tiles after a good open ----------

func TestActiveSessionForwardsTilesInputAndKeepsSessionBinding(t *testing.T) {
	r := newRig(t)
	r.start("r1", "s1", nil)
	if !isOK(r.waitRes("r1")) {
		t.Fatal("open")
	}
	h := r.l.helper(0)
	r.deliver(jm{"t": "screen_config", "session_id": "s1", "monitor": 0, "fps_max": 5, "quality": 60, "keyframe": true})
	waitFor(t, 2*time.Second, "stream_start", func() bool { return len(h.got("stream_start")) >= 1 })
	// a frame of two tiles: only the last carries end-of-frame
	h.pushFrame(tileFrame(1, false))
	h.pushFrame(tileFrame(1, true))
	waitFor(t, 2*time.Second, "tiles at the relay", func() bool { return len(r.up.binaries()) >= 2 })
	for i, b := range r.up.binaries() {
		tl, err := link.DecodeTile(b)
		if err != nil {
			t.Fatalf("relay frame %d is not a §B tile: %v", i, err)
		}
		if tl.W != 64 || tl.H != 64 || tl.ScreenW != 1920 || tl.ScreenH != 1080 || len(tl.JPEG) != 4 {
			t.Errorf("tile %d altered in transit: %+v", i, tl)
		}
	}
	// input for this session is delivered, for another one dropped
	r.deliver(jm{"t": "input", "session_id": "s1", "ev": []jm{{"k": "move", "x": 5, "y": 6}, {"k": "down", "b": "left"}}})
	waitFor(t, 2*time.Second, "input at the helper", func() bool { return len(h.got("input")) >= 1 })
	before := len(h.got("input"))
	r.deliver(jm{"t": "input", "session_id": "OTHER", "ev": []jm{{"k": "move", "x": 1, "y": 1}}})
	time.Sleep(150 * time.Millisecond)
	if len(h.got("input")) != before {
		t.Error("input addressed to another session id must be dropped")
	}
	// cursor from the helper is relayed with the session id
	h.push(jm{"t": "cursor", "x": 10, "y": 20})
	waitFor(t, 2*time.Second, "cursor at the relay", func() bool { return r.up.count("cursor") >= 1 })
	if c := r.up.find("cursor", ""); c["session_id"] != "s1" || c["x"] != float64(10) || c["y"] != float64(20) {
		t.Errorf("cursor: %v", c)
	}
}

func TestClipboardRoundTripAfterOpenAndSessionBinding(t *testing.T) {
	r := newRig(t)
	r.start("r1", "s1", nil)
	if !isOK(r.waitRes("r1")) {
		t.Fatal("open")
	}
	h := r.l.helper(0)
	r.deliver(jm{"t": "clip_get", "id": "c1", "session_id": "s1"})
	waitFor(t, 2*time.Second, "clip_get at helper", func() bool { return len(h.got("clip_get")) == 1 })
	h.push(jm{"t": "clip", "req": h.got("clip_get")[0]["req"], "text": "from the PC"})
	res := r.waitRes("c1")
	if !isOK(res) || res["text"] != "from the PC" {
		t.Fatalf("clip_get res: %v", res)
	}
	r.deliver(jm{"t": "clip_get", "id": "c2", "session_id": "OTHER"})
	if m := r.waitRes("c2"); isOK(m) {
		t.Fatalf("a request for another session id must be refused: %v", m)
	}
	r.deliver(jm{"t": "clip_set", "id": "c3", "session_id": "s1", "text": "to the PC"})
	waitFor(t, 2*time.Second, "clip_set at helper", func() bool { return len(h.got("clip_set")) == 1 })
	if h.got("clip_set")[0]["text"] != "to the PC" {
		t.Errorf("clip_set: %v", h.got("clip_set")[0])
	}
	h.push(jm{"t": "clip_set_result", "req": h.got("clip_set")[0]["req"]})
	if m := r.waitRes("c3"); !isOK(m) || m["confirmed"] != true {
		t.Errorf("clip_set res: %v", m)
	}
}

func TestEveryRequestForAnUnknownSessionIsRefused(t *testing.T) {
	r := newRig(t)
	for i, req := range []jm{
		{"t": "exec", "id": "x1", "session_id": "nope", "shell": "cmd", "command": "echo hi", "run_as": "system", "timeout_s": 5, "max_output": 1024},
		{"t": "file_list", "id": "x2", "session_id": "nope", "path": "/"},
		{"t": "clip_get", "id": "x3", "session_id": "nope"},
		{"t": "screenshot", "id": "x4", "session_id": "nope", "monitor": 0, "transfer_id": "00112233-4455-6677-8899-aabbccddeeff"},
		{"t": "file_get", "id": "x5", "session_id": "nope", "transfer_id": "00112233-4455-6677-8899-aabbccddeeff", "path": "/etc/hostname", "max_bytes": 1000},
		{"t": "file_put", "id": "x6", "session_id": "nope", "transfer_id": "00112233-4455-6677-8899-aabbccddeeff", "path": "/tmp/x", "size": 1, "sha256": "00", "overwrite": false},
		{"t": "job_start", "id": "x7", "session_id": "nope", "job_id": "j_00000000000000a1", "participant_id": "p1", "command": "echo hi", "run_as": "system", "timeout_s": 5},
		{"t": "job_status", "id": "x8", "session_id": "nope", "job_id": "j_00000000000000a1"},
		{"t": "job_output", "id": "x9", "session_id": "nope", "job_id": "j_00000000000000a1", "stream": "stdout"},
	} {
		r.deliver(req)
		id := fmt.Sprintf("x%d", i+1)
		if res := r.waitRes(id); isOK(res) {
			t.Errorf("%s with no session was served: %v", req["t"], res)
		}
	}
	if r.l.launches() != 0 {
		t.Error("no helper may be launched by a stray request")
	}
}
