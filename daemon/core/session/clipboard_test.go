// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package session

import (
	"reflect"
	"strings"
	"testing"
	"time"

	"github.com/google/uuid"
)

// The service's part of clip_set and clip_get (PROTOCOL.md "Clipboard"): the answer waits for the helper's, which
// belongs to one request by its req.

// clipSecret is an invented text: it must reach the helper and nothing else.
const clipSecret = "invented-Clip-secret \u043f\u0430\u0440\u043e\u043b\u044c"

const (
	clipSetLost    = "helper_lost: the PC's program was lost; it is not known whether the text was replaced"
	clipSetSilent  = "timeout: the PC's program did not answer; it is not known whether the text was replaced"
	clipGetSilent  = "timeout: the clipboard did not answer"
	clipNothing    = "failed: the PC's program did not carry out the request; nothing was done"
	clipSetIsBusy  = "busy: another clipboard action is running on the PC; nothing was changed"
	clipGetIsBusy  = "busy: another clipboard action is running on the PC"
	clipGetTooLong = "too_large: clipboard text is over the 1 MiB limit"
)

// clipTest is an active session s_1 whose helper answers clip_get and clip_set only when the test says so; wait is
// the Clip timeout.
func clipTest(t *testing.T, wait time.Duration) (*Manager, *fakeUp, *fakeLauncher, *pasteLog) {
	t.Helper()
	sc := granted
	sc.noClip = true
	up := newFakeUp()
	l := &fakeLauncher{scripts: []script{sc}}
	to := testTimeouts
	to.Clip = wait
	log := &pasteLog{}
	m := New(up, l, to, log.add)
	t.Cleanup(m.Close)
	t.Cleanup(func() {
		if strings.Contains(strings.Join(log.all(), "\n"), "invented-Clip-secret") {
			t.Errorf("the clipboard text is in the log")
		}
	})
	activate(t, m, up, l, "s_1")
	return m, up, l, log
}

// sendClip sends the relay's clip_get or clip_set and returns its id.
func sendClip(t *testing.T, m *Manager, typ string) string {
	t.Helper()
	id := nextID()
	f := map[string]any{"t": typ, "id": id, "session_id": "s_1"}
	if typ == "clip_set" {
		f["text"] = clipSecret
	}
	m.OnMessage(msg(t, f))
	return id
}

// waitClip waits for the n-th (from 1) request of this type that the helper got.
func waitClip(t *testing.T, h *fakeHelper, typ string, n int) map[string]any {
	t.Helper()
	waitFor(t, 5*time.Second, typ+" to the helper", func() bool { return len(h.sentOf(typ)) >= n })
	return h.sentOf(typ)[n-1]
}

// answerClip answers a request of this type; a nil req is left out.
func answerClip(h *fakeHelper, typ string, req any, fields map[string]any) {
	v := map[string]any{"t": "clip"}
	if typ == "clip_set" {
		v["t"] = "clip_set_result"
	}
	if req != nil {
		v["req"] = req
	}
	for k, val := range fields {
		v[k] = val
	}
	h.push(v)
}

// clipServed is one request that the helper carries out: the session goes on as before.
func clipServed(t *testing.T, m *Manager, up *fakeUp, h *fakeHelper, typ string) {
	t.Helper()
	n := len(h.sentOf(typ)) + 1
	id := sendClip(t, m, typ)
	ask := waitClip(t, h, typ, n)
	if typ == "clip_set" {
		answerClip(h, typ, ask["req"], nil)
		wantRes(t, up.waitRes(t, id), map[string]any{"ok": true, "confirmed": true})
	} else {
		answerClip(h, typ, ask["req"], map[string]any{"text": "own"})
		wantRes(t, up.waitRes(t, id), map[string]any{"ok": true, "text": "own"})
	}
	m.mu.Lock()
	defer m.mu.Unlock()
	if !sessActive(m) {
		t.Errorf("the session is not active any more")
	}
}

func TestClipSetIsConfirmedByTheHelper(t *testing.T) {
	m, up, l, _ := clipTest(t, DefaultTimeouts.Clip)
	h := l.helper(0)
	id := sendClip(t, m, "clip_set")
	ask := waitClip(t, h, "clip_set", 1)
	req, _ := ask["req"].(string)
	if _, err := uuid.Parse(req); err != nil {
		t.Errorf("req = %q: %v", req, err)
	}
	if ask["text"] != clipSecret {
		t.Errorf("the helper got another text")
	}
	// nothing to wait for but that no answer comes
	time.Sleep(200 * time.Millisecond)
	noAnswer(t, up, id)
	answerClip(h, "clip_set", req, nil)
	wantRes(t, up.waitRes(t, id), map[string]any{"ok": true, "confirmed": true})
}

func clipRefusals(t *testing.T, typ string, cases [][2]string) {
	t.Helper()
	m, up, l, _ := clipTest(t, DefaultTimeouts.Clip)
	h := l.helper(0)
	for _, c := range cases {
		word, want := c[0], c[1]
		n := len(h.sentOf(typ)) + 1
		id := sendClip(t, m, typ)
		ask := waitClip(t, h, typ, n)
		fields := map[string]any{"error": word}
		if typ == "clip_get" {
			fields["text"] = "left over" // a text beside an error is not passed on
		}
		answerClip(h, typ, ask["req"], fields)
		wantRes(t, up.waitRes(t, id), map[string]any{"ok": false, "error": want})
		clipServed(t, m, up, h, typ)
	}
}

func TestClipSetPassesTheRefusalsOn(t *testing.T) {
	clipRefusals(t, "clip_set", [][2]string{
		{"clipboard_busy", "clipboard_busy"},
		{"clipboard_failed", "clipboard_failed"},
		{"not_done", clipNothing},
		{"invented_word", "failed: invented_word"},
	})
}

func TestClipGetPassesTheRefusalsOn(t *testing.T) {
	clipRefusals(t, "clip_get", [][2]string{
		{"clipboard_busy", "clipboard_busy"},
		{"clipboard_failed", "clipboard_failed"},
		{"not_done", clipNothing},
		{"invented_word", "failed: invented_word"},
		{"busy", "failed: busy"},
		{"too_large", clipGetTooLong},
	})
}

func TestClipWithoutAnAnswerIsATimeout(t *testing.T) {
	const wait = 300 * time.Millisecond
	m, up, l, _ := clipTest(t, wait)
	h := l.helper(0)
	for _, c := range [][2]string{{"clip_set", clipSetSilent}, {"clip_get", clipGetSilent}} {
		began := time.Now()
		id := sendClip(t, m, c[0])
		wantRes(t, up.waitRes(t, id), map[string]any{"ok": false, "error": c[1]})
		if d := time.Since(began); d < wait {
			t.Errorf("%s: timeout after %v, want %v", c[0], d, wait)
		}
		if n := len(h.sentOf(c[0])); n != 1 {
			t.Errorf("the helper got %d %s, want one: nothing is repeated", n, c[0])
		}
	}
}

func TestClipLateAnswerIsNotTheNextOne(t *testing.T) {
	// an answer that would show in the res of either kind, were it taken
	late := map[string]any{"text": "old", "error": "clipboard_failed"}
	other := map[string]any{"text": "old", "error": "clipboard_busy"}
	for _, c := range [][2]string{{"clip_set", "clip_set"}, {"clip_set", "clip_get"}, {"clip_get", "clip_get"},
		{"clip_get", "clip_set"}} {
		first, next := c[0], c[1]
		t.Run(first+" then "+next, func(t *testing.T) {
			m, up, l, _ := clipTest(t, time.Second)
			h := l.helper(0)
			id := sendClip(t, m, first)
			old := waitClip(t, h, first, 1)["req"]
			if res := up.waitRes(t, id); res["ok"] != false {
				t.Fatalf("res = %v, want a timeout", res)
			}
			n := len(h.sentOf(next)) + 1
			id = sendClip(t, m, next)
			req := waitClip(t, h, next, n)["req"]
			if req == old {
				t.Errorf("two requests with req %v", req)
			}
			answerClip(h, first, old, late)
			answerClip(h, next, nil, other)
			if next == "clip_set" {
				answerClip(h, next, req, nil)
			} else {
				answerClip(h, next, req, map[string]any{"text": "own"})
			}
			answerClip(h, first, old, late)
			want := map[string]any{"ok": true, "confirmed": true}
			if next == "clip_get" {
				want = map[string]any{"ok": true, "text": "own"}
			}
			wantRes(t, up.waitRes(t, id), want)
			// what came after its own is not kept for the one after it
			clipServed(t, m, up, h, next)
		})
	}
}

func TestClipHelperGoneOrSessionStopped(t *testing.T) {
	stop := func(t *testing.T, m *Manager, _ *fakeHelper) {
		m.OnMessage(msg(t, map[string]any{"t": "session_stop", "session_id": "s_1", "reason": "close"}))
	}
	lost := func(_ *testing.T, _ *Manager, h *fakeHelper) { h.Close() }
	// a stopped session also closes its helper: either may be seen first
	for _, c := range []struct {
		name, typ string
		gone      func(*testing.T, *Manager, *fakeHelper)
		wants     []string
	}{
		{"set, helper lost", "clip_set", lost, []string{clipSetLost}},
		{"get, helper lost", "clip_get", lost, []string{"helper_lost"}},
		{"set, session stopped", "clip_set", stop, []string{"session_ended", clipSetLost}},
		{"get, session stopped", "clip_get", stop, []string{"session_ended", "helper_lost"}},
	} {
		t.Run(c.name, func(t *testing.T) {
			m, up, l, _ := clipTest(t, time.Minute) // waitRes gives up long before the timeout
			h := l.helper(0)
			id := sendClip(t, m, c.typ)
			waitClip(t, h, c.typ, 1)
			c.gone(t, m, h)
			res := up.waitRes(t, id)
			got, _ := res["error"].(string)
			found := false
			for _, want := range c.wants {
				found = found || reflect.DeepEqual(res, map[string]any{"t": "res", "id": id, "ok": false, "error": want})
			}
			if !found {
				t.Errorf("error = %q (%v), want one of %q", got, res, c.wants)
			}
		})
	}
}

func TestClipIsBusyWhileAPasteHoldsTheLock(t *testing.T) {
	m, up, l, _ := clipTest(t, DefaultTimeouts.Clip)
	h := l.helper(0)
	paste := sendPaste(t, m, "s_1", "a", nil)
	ask := waitPaste(t, h, 1)
	began := time.Now()
	set, get := sendClip(t, m, "clip_set"), sendClip(t, m, "clip_get")
	wantRes(t, up.waitRes(t, set), map[string]any{"ok": false, "error": clipSetIsBusy})
	wantRes(t, up.waitRes(t, get), map[string]any{"ok": false, "error": clipGetIsBusy})
	if d := time.Since(began); d < 1900*time.Millisecond {
		t.Errorf("busy after %v, want about 2 s", d)
	}
	if h.hasSent("clip_set") || h.hasSent("clip_get") {
		t.Errorf("the helper got %v", h.sentTypes())
	}
	answerPaste(h, ask, map[string]any{"clipboard": "restored"})
	wantRes(t, up.waitRes(t, paste), map[string]any{"ok": true, "clipboard": "restored"})
	clipServed(t, m, up, h, "clip_set")
}

func TestClipSessionStoppedWhileWaitingForTheLock(t *testing.T) {
	m, up, l, _ := clipTest(t, DefaultTimeouts.Clip)
	h := l.helper(0)
	m.mu.Lock()
	s := m.sessions["s_1"]
	m.mu.Unlock()
	s.clipMu.Lock() // as a paste that has not ended
	defer s.clipMu.Unlock()
	set, get := sendClip(t, m, "clip_set"), sendClip(t, m, "clip_get")
	// no sign shows that they wait for the lock
	time.Sleep(300 * time.Millisecond)
	noAnswer(t, up, set)
	noAnswer(t, up, get)
	m.OnMessage(msg(t, map[string]any{"t": "session_stop", "session_id": "s_1", "reason": "close"}))
	wantRes(t, up.waitRes(t, set), map[string]any{"ok": false, "error": "session_ended"})
	wantRes(t, up.waitRes(t, get), map[string]any{"ok": false, "error": "session_ended"})
	if h.hasSent("clip_set") || h.hasSent("clip_get") {
		t.Errorf("the helper got %v", h.sentTypes())
	}
}

// A request that waited for the lock asks the helper that is there then, or is refused as any request would be.
func TestClipAsksTheNewHelperAfterTheWait(t *testing.T) {
	m, up, l, _ := clipTest(t, DefaultTimeouts.Clip)
	h := l.helper(0)
	sendPaste(t, m, "s_1", "a", nil)
	waitPaste(t, h, 1)
	id := sendClip(t, m, "clip_set")
	// no sign shows that it waits for the lock
	time.Sleep(300 * time.Millisecond)
	noAnswer(t, up, id)
	h.Close() // the paste ends and lets the lock go
	var res map[string]any
	waitFor(t, 5*time.Second, "a res or a request to the next helper", func() bool {
		res = up.find(func(f map[string]any) bool { return f["t"] == "res" && f["id"] == id })
		next := l.helper(1)
		return res != nil || next != nil && next.hasSent("clip_set")
	})
	if h.hasSent("clip_set") {
		t.Fatalf("the lost helper got the request")
	}
	if res == nil {
		next := l.helper(1)
		answerClip(next, "clip_set", next.sentOf("clip_set")[0]["req"], nil)
		wantRes(t, up.waitRes(t, id), map[string]any{"ok": true, "confirmed": true})
		return
	}
	// clipSetLost: the lock was free before the service had seen that the helper is gone, and the send failed
	if e, _ := res["error"].(string); res["ok"] != false || !strings.HasPrefix(e, "not_active: ") && e != clipSetLost {
		t.Errorf("res = %v, want the refusal of a session that is not active, or a lost helper", res)
	}
}

func TestClipRestoreBeforeTheSetResult(t *testing.T) {
	m, up, l, log := clipTest(t, DefaultTimeouts.Clip)
	h := l.helper(0)
	req := pendingPaste(t, m, up, h, true)
	id := sendClip(t, m, "clip_set")
	ask := waitClip(t, h, "clip_set", 1)
	pushRestore(h, req, "replaced", false)
	answerClip(h, "clip_set", ask["req"], nil)
	wantRes(t, up.waitRes(t, id), map[string]any{"ok": true, "confirmed": true})
	if got := log.restores(); len(got) != 1 || !strings.Contains(got[0], "restore replaced") {
		t.Errorf("lines about the restore: %q, want one that says replaced", got)
	}
}
