// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package session

import (
	"fmt"
	"reflect"
	"slices"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/abt-nz/it-support/daemon/core/link"
	"github.com/google/uuid"
)

// The service's part of entering a text by paste (feature "paste_text"; PROTOCOL.md "Entering text by paste"): the
// relay's `paste_text`, the helper's answer, the lock that keeps other clipboard requests out, and what is logged.

// pasteSecret is an invented text: it must reach the helper and nothing else.
const pasteSecret = "invented-Secret-text \u043f\u0430\u0440\u043e\u043b\u044c"

type pasteLog struct {
	mu    sync.Mutex
	lines []string
}

func (l *pasteLog) add(format string, args ...any) {
	l.mu.Lock()
	defer l.mu.Unlock()
	l.lines = append(l.lines, fmt.Sprintf(format, args...))
}

func (l *pasteLog) all() []string {
	l.mu.Lock()
	defer l.mu.Unlock()
	return append([]string(nil), l.lines...)
}

// pasteOnly are the lines the paste itself wrote.
func (l *pasteLog) pasteOnly() (out []string) {
	for _, line := range l.all() {
		if strings.Contains(line, "paste") {
			out = append(out, line)
		}
	}
	return out
}

// pasteTest is an active session s_1 whose helper answers a paste only when the test says so; wait is the Paste
// timeout (0: the default).
func pasteTest(t *testing.T, wait time.Duration) (*Manager, *fakeUp, *fakeHelper, *pasteLog) {
	t.Helper()
	up := newFakeUp()
	l := &fakeLauncher{scripts: []script{granted}}
	to := testTimeouts
	to.Paste = wait
	log := &pasteLog{}
	m := New(up, l, to, log.add)
	t.Cleanup(m.Close)
	activate(t, m, up, l, "s_1")
	return m, up, l.helper(0), log
}

// sendPaste sends the relay's request and returns its id; a nil text is left out.
func sendPaste(t *testing.T, m *Manager, sid string, text any, extra map[string]any) string {
	t.Helper()
	id := nextID()
	f := map[string]any{"t": "paste_text", "id": id, "session_id": sid}
	if text != nil {
		f["text"] = text
	}
	for k, v := range extra {
		f[k] = v
	}
	m.OnMessage(msg(t, f))
	return id
}

// waitPaste waits for the n-th (from 1) paste the helper got.
func waitPaste(t *testing.T, h *fakeHelper, n int) map[string]any {
	t.Helper()
	waitFor(t, 5*time.Second, "paste to the helper", func() bool { return len(h.sentOf("paste")) >= n })
	return h.sentOf("paste")[n-1]
}

func answerPaste(h *fakeHelper, ask map[string]any, fields map[string]any) {
	v := map[string]any{"t": "paste_result", "req": ask["req"]}
	for k, val := range fields {
		v[k] = val
	}
	h.push(v)
}

// doPaste is one request from end to end.
func doPaste(t *testing.T, m *Manager, up *fakeUp, h *fakeHelper, answer map[string]any) map[string]any {
	t.Helper()
	n := len(h.sentOf("paste")) + 1
	id := sendPaste(t, m, "s_1", pasteSecret, nil)
	answerPaste(h, waitPaste(t, h, n), answer)
	return up.waitRes(t, id)
}

func wantRes(t *testing.T, res map[string]any, want map[string]any) {
	t.Helper()
	want["t"], want["id"] = "res", res["id"]
	if !reflect.DeepEqual(res, want) {
		t.Errorf("res = %v, want %v", res, want)
	}
}

func TestPasteAsksTheHelperAndAnswersWithTheClipboardWord(t *testing.T) {
	m, up, l := newTest(t, granted)
	frozen(m)
	activate(t, m, up, l, "s_1")
	h := l.helper(0)
	for i, clip := range []string{"restored", "changed_by_other", "not_restored"} {
		id := sendPaste(t, m, "s_1", pasteSecret, nil)
		ask := waitPaste(t, h, i+1)
		req, _ := ask["req"].(string)
		if _, err := uuid.Parse(req); err != nil {
			t.Errorf("req = %q: %v", req, err)
		}
		// ctrl+v is not to be sent after 1.5 s of the PC's clock: the service gives up later
		want := map[string]any{"t": "paste", "req": req, "text": pasteSecret,
			"expires": float64(placeEpoch.Add(1500 * time.Millisecond).UnixMilli())}
		if !reflect.DeepEqual(ask, want) {
			t.Errorf("to the helper: %v, want %v", ask, want)
		}
		answerPaste(h, ask, map[string]any{"clipboard": clip})
		wantRes(t, up.waitRes(t, id), map[string]any{"ok": true, "clipboard": clip})
	}
	if h.hasSent("input") || h.hasSent("clip_set") {
		t.Errorf("a paste went out as something else too: %v", h.sentTypes())
	}
}

// The relay's time limit (15 s) holds only if the service gives up first.
func TestPasteTimeoutDefault(t *testing.T) {
	if DefaultTimeouts.Paste != 12*time.Second {
		t.Errorf("DefaultTimeouts.Paste = %v, want 12s", DefaultTimeouts.Paste)
	}
	if worst := pasteLockWait + DefaultTimeouts.Paste; worst >= 15*time.Second {
		t.Errorf("the wait for the clipboard and for the helper add up to %v, the relay gives up at 15s", worst)
	}
	if got := (Timeouts{}).pasteWait(); got != DefaultTimeouts.Paste {
		t.Errorf("0 means %v, want the default", got)
	}
}

func TestPastePassesTheErrorWordsOn(t *testing.T) {
	m, up, h, _ := pasteTest(t, 0)
	for _, code := range link.PasteErrors {
		// without a clipboard word the clipboard was not changed, and the relay is told nothing about it
		wantRes(t, doPaste(t, m, up, h, map[string]any{"error": code}), map[string]any{"ok": false, "error": code})
		for _, clip := range link.PasteClipboard {
			wantRes(t, doPaste(t, m, up, h, map[string]any{"error": code, "clipboard": clip}),
				map[string]any{"ok": false, "error": code, "clipboard": clip})
		}
	}
}

// Nothing the helper words itself goes on: an unknown word, an unknown clipboard word and a success that does not
// say what became of the clipboard are "failed".
func TestPasteTakesNoWordsItDoesNotKnow(t *testing.T) {
	m, up, h, log := pasteTest(t, 0)
	failed := func(res map[string]any) {
		t.Helper()
		e, _ := res["error"].(string)
		if res["ok"] != false || !strings.HasPrefix(e, "failed: ") || strings.Contains(e, "Invented Window") {
			t.Errorf("res = %v, want a fixed failed: text", res)
		}
	}
	failed(doPaste(t, m, up, h, map[string]any{"error": "Invented Window Title"}))
	res := doPaste(t, m, up, h, map[string]any{})
	failed(res)
	if _, ok := res["clipboard"]; ok {
		t.Errorf("res = %v: a clipboard word out of nowhere", res)
	}
	res = doPaste(t, m, up, h, map[string]any{"clipboard": "Invented Window Title"})
	failed(res)
	if _, ok := res["clipboard"]; ok {
		t.Errorf("res = %v: an unlisted clipboard word went on", res)
	}
	wantRes(t, doPaste(t, m, up, h, map[string]any{"error": "not_read", "clipboard": "Invented Window Title"}),
		map[string]any{"ok": false, "error": "not_read"})
	wantRes(t, doPaste(t, m, up, h, map[string]any{"error": "unsupported"}),
		map[string]any{"ok": false, "error": "unsupported: paste_text"})
	wantRes(t, doPaste(t, m, up, h, map[string]any{"error": "not_read", "clipboard": "restored", "asked": "Invented Window Title"}),
		map[string]any{"ok": false, "error": "not_read", "clipboard": "restored"})
	for _, line := range log.all() {
		if strings.Contains(line, "Invented Window") {
			t.Errorf("the log repeats the helper's words: %q", line)
		}
	}
}

func TestPasteRefusesABadRequestWithoutAskingTheHelper(t *testing.T) {
	m, up, h, _ := pasteTest(t, 0)
	bad := []any{nil, "", "a\x00b", "a\nb", "a\rb", "a\vb", "a\fb", "a\u0085b", "a\u2028b", "a\u2029b", "a\tb", "a\x1bb", "a\x7fb", "a\u009bb"}
	for _, text := range bad {
		res := up.waitRes(t, sendPaste(t, m, "s_1", text, nil))
		if e, _ := res["error"].(string); res["ok"] != false || !strings.HasPrefix(e, "bad_request: ") {
			t.Errorf("%+q: res = %v, want bad_request", text, res)
		}
	}
	res := up.waitRes(t, sendPaste(t, m, "s_1", strings.Repeat("\U0001D11E", 4097), nil))
	if e, _ := res["error"].(string); res["ok"] != false || !strings.HasPrefix(e, "too_large: ") {
		t.Errorf("4097 characters: res = %v, want too_large", res)
	}
	res = up.waitRes(t, sendPaste(t, m, "s_other", "a", nil))
	if e, _ := res["error"].(string); res["ok"] != false || !strings.HasPrefix(e, "no_session") {
		t.Errorf("another session: res = %v, want no_session", res)
	}
	if h.hasSent("paste") {
		t.Fatalf("the helper was asked: %d times", len(h.sentOf("paste")))
	}
	// 4096 characters, not bytes or UTF-16 units, are taken
	id := sendPaste(t, m, "s_1", strings.Repeat("\U0001D11E", 4096), nil)
	answerPaste(h, waitPaste(t, h, 1), map[string]any{"clipboard": "restored"})
	wantRes(t, up.waitRes(t, id), map[string]any{"ok": true, "clipboard": "restored"})
}

// A click of an earlier step has to reach the helper before the paste.
func TestPasteStaysBehindTheInputBeforeIt(t *testing.T) {
	m, _, h, _ := pasteTest(t, 0)
	click(t, m, "s_1", nil)
	sendPaste(t, m, "s_1", "a", nil)
	waitPaste(t, h, 1)
	types := h.sentTypes()
	in, paste := -1, -1
	for i, x := range types {
		switch x {
		case "input":
			in = i
		case "paste":
			paste = i
		}
	}
	if in < 0 || in > paste {
		t.Errorf("to the helper: %v, want the input before the paste", types)
	}
}

// ---- the clipboard lock ----

// noAnswer looks once for a message that must not be there: the caller gives it the time to come.
func noAnswer(t *testing.T, up *fakeUp, id string) {
	t.Helper()
	if res := up.find(func(m map[string]any) bool { return m["t"] == "res" && m["id"] == id }); res != nil {
		t.Errorf("answered already: %v", res)
	}
}

func TestPasteKeepsOtherClipboardRequestsOut(t *testing.T) {
	m, up, h, _ := pasteTest(t, 0)
	first := sendPaste(t, m, "s_1", "a", nil)
	ask := waitPaste(t, h, 1)
	get, set := nextID(), nextID()
	m.OnMessage(msg(t, map[string]any{"t": "clip_get", "id": get, "session_id": "s_1"}))
	m.OnMessage(msg(t, map[string]any{"t": "clip_set", "id": set, "session_id": "s_1", "text": "b", "viewer": true}))
	time.Sleep(300 * time.Millisecond)
	if h.hasSent("clip_get") || h.hasSent("clip_set") {
		t.Fatalf("a clipboard request landed inside the paste: %v", h.sentTypes())
	}
	noAnswer(t, up, get)
	noAnswer(t, up, set)
	answerPaste(h, ask, map[string]any{"clipboard": "restored"})
	wantRes(t, up.waitRes(t, first), map[string]any{"ok": true, "clipboard": "restored"})
	if res := up.waitRes(t, get); res["ok"] != true || res["text"] != "from-pc" {
		t.Errorf("clip_get after the paste: %v", res)
	}
	if res := up.waitRes(t, set); res["ok"] != true {
		t.Errorf("clip_set after the paste: %v", res)
	}
}

func TestPasteSecondWaitsForTheFirst(t *testing.T) {
	m, up, h, _ := pasteTest(t, 0)
	first := sendPaste(t, m, "s_1", "a", nil)
	ask := waitPaste(t, h, 1)
	second := sendPaste(t, m, "s_1", "b", nil)
	time.Sleep(300 * time.Millisecond)
	if n := len(h.sentOf("paste")); n != 1 {
		t.Fatalf("two pastes at once: the helper got %d", n)
	}
	noAnswer(t, up, second)
	answerPaste(h, ask, map[string]any{"clipboard": "restored"})
	wantRes(t, up.waitRes(t, first), map[string]any{"ok": true, "clipboard": "restored"})
	next := waitPaste(t, h, 2)
	if next["text"] != "b" || next["req"] == ask["req"] {
		t.Errorf("the second paste: %v", next)
	}
	answerPaste(h, next, map[string]any{"clipboard": "changed_by_other"})
	wantRes(t, up.waitRes(t, second), map[string]any{"ok": true, "clipboard": "changed_by_other"})
}

func TestPasteIsBusyAfterTwoSeconds(t *testing.T) {
	m, up, h, _ := pasteTest(t, 0)
	first := sendPaste(t, m, "s_1", "a", nil)
	ask := waitPaste(t, h, 1)
	began := time.Now()
	wantRes(t, up.waitRes(t, sendPaste(t, m, "s_1", "b", nil)), map[string]any{"ok": false, "error": "busy"})
	if d := time.Since(began); d < 1900*time.Millisecond || d > 4*time.Second {
		t.Errorf("busy after %v, want about 2 s", d)
	}
	if n := len(h.sentOf("paste")); n != 1 {
		t.Errorf("the helper got %d pastes", n)
	}
	answerPaste(h, ask, map[string]any{"clipboard": "restored"})
	wantRes(t, up.waitRes(t, first), map[string]any{"ok": true, "clipboard": "restored"})
}

// ---- answers that do not come ----

func TestPasteSilentHelperIsATimeoutAndALateAnswerIsDropped(t *testing.T) {
	const wait = 500 * time.Millisecond
	m, up, h, log := pasteTest(t, wait)
	began := time.Now()
	id := sendPaste(t, m, "s_1", "a", nil)
	old := waitPaste(t, h, 1)
	res := up.waitRes(t, id)
	if e, _ := res["error"].(string); res["ok"] != false || !strings.HasPrefix(e, "timeout: ") {
		t.Errorf("res = %v, want timeout", res)
	}
	if d := time.Since(began); d < wait || d > 4*time.Second {
		t.Errorf("timeout after %v, want %v", d, wait)
	}
	if len(log.pasteOnly()) == 0 {
		t.Error("nothing in the log about a paste without an answer")
	}
	// the late answer is not the answer to the next request
	answerPaste(h, old, map[string]any{"clipboard": "restored"})
	id = sendPaste(t, m, "s_1", "b", nil)
	waitPaste(t, h, 2)
	answerPaste(h, old, map[string]any{"clipboard": "restored"})
	if res := up.waitRes(t, id); res["ok"] != false {
		t.Errorf("an answer with another req was taken: %v", res)
	}
	// and the lock was let go
	get := nextID()
	m.OnMessage(msg(t, map[string]any{"t": "clip_get", "id": get, "session_id": "s_1"}))
	if res := up.waitRes(t, get); res["ok"] != true {
		t.Errorf("clip_get after the timeout: %v", res)
	}
}

func TestPasteHelperGoneOrSessionStopped(t *testing.T) {
	for name, c := range map[string]struct {
		gone  func(*testing.T, *Manager, *fakeHelper)
		wants []string
	}{
		"helper lost": {func(_ *testing.T, _ *Manager, h *fakeHelper) { h.Close() }, []string{"helper_lost"}},
		"session stopped": {func(t *testing.T, m *Manager, _ *fakeHelper) {
			m.OnMessage(msg(t, map[string]any{"t": "session_stop", "session_id": "s_1", "reason": "close"}))
		}, []string{"session_ended", "helper_lost"}},
	} {
		t.Run(name, func(t *testing.T) {
			m, up, h, _ := pasteTest(t, time.Minute) // waitRes gives up long before the timeout
			id := sendPaste(t, m, "s_1", "a", nil)
			waitPaste(t, h, 1)
			c.gone(t, m, h)
			res := up.waitRes(t, id)
			e, _ := res["error"].(string)
			if res["ok"] != false || !slices.Contains(c.wants, e) {
				t.Errorf("res = %v, want one of %v", res, c.wants)
			}
		})
	}
}

// ---- the quick EXE, the indicator's row and the log ----

func TestPasteIsServedOnAQuickPC(t *testing.T) {
	m, up, l, _ := newQuick(t, grantedNoPrompt)
	if res := startQuick(t, m, up, "r1", "s_1"); res["ok"] != true {
		t.Fatalf("start: %v", res)
	}
	wantRes(t, doPaste(t, m, up, l.helper(0), map[string]any{"clipboard": "restored"}),
		map[string]any{"ok": true, "clipboard": "restored"})
}

func TestPasteShowsTheRowOfTyping(t *testing.T) {
	m, up, _, h := aiAlone(t)
	id := sendPaste(t, m, "s_1", "a", map[string]any{"ai_action": aiAct("type_text", "p_ai")})
	answerPaste(h, waitPaste(t, h, 1), map[string]any{"clipboard": "restored"})
	up.waitRes(t, id)
	waitCodes(t, h, "type_text")
}

// daemon.log gets fixed words when something went wrong, and never the text.
func TestPasteLogHoldsNoText(t *testing.T) {
	m, up, h, log := pasteTest(t, 0)
	doPaste(t, m, up, h, map[string]any{"clipboard": "restored"})
	if got := log.pasteOnly(); len(got) != 0 {
		t.Errorf("a paste that went well is logged: %q", got)
	}
	for _, c := range []struct {
		answer map[string]any
		words  []string
	}{
		{map[string]any{"clipboard": "not_restored"}, []string{"not_restored"}},
		{map[string]any{"clipboard": "changed_by_other"}, []string{"changed_by_other"}},
		{map[string]any{"error": "not_read", "clipboard": "restored", "asked": "other"}, []string{"not_read", "restored", "other"}},
		{map[string]any{"error": "not_read", "clipboard": "restored", "asked": "unknown"}, []string{"not_read", "unknown"}},
		{map[string]any{"error": "clipboard_not_text"}, []string{"clipboard_not_text"}},
	} {
		before := len(log.pasteOnly())
		doPaste(t, m, up, h, c.answer)
		got := log.pasteOnly()[before:]
		if len(got) != 1 {
			t.Errorf("%v: log lines %q, want one", c.answer, got)
			continue
		}
		for _, w := range c.words {
			if !strings.Contains(got[0], w) {
				t.Errorf("%v: %q lacks %q", c.answer, got[0], w)
			}
		}
	}
	for _, line := range log.all() {
		if strings.Contains(line, "invented-Secret") || strings.Contains(line, "\u043f\u0430\u0440\u043e\u043b\u044c") {
			t.Errorf("the log holds the text: %q", line)
		}
	}
}

// ---- a reader that could not be told ----

// The helper's word goes on to the relay, and the PC's log says so, whatever became of the clipboard.
func TestPastePassesTheUnverifiedReaderOn(t *testing.T) {
	m, up, h, log := pasteTest(t, 0)
	for _, clip := range []string{"restored", "changed_by_other", "not_restored"} {
		before := len(log.pasteOnly())
		wantRes(t, doPaste(t, m, up, h, map[string]any{"clipboard": clip, "reader": "unverified"}),
			map[string]any{"ok": true, "clipboard": clip, "reader": "unverified"})
		want := []string{"session s_1: paste: ok clipboard=" + clip + " asked=- reader=unverified"}
		if got := log.pasteOnly()[before:]; !slices.Equal(got, want) {
			t.Errorf("log lines %q, want %q", got, want)
		}
	}
	// and the next one, with a known reader, has neither
	before := len(log.pasteOnly())
	wantRes(t, doPaste(t, m, up, h, map[string]any{"clipboard": "restored"}),
		map[string]any{"ok": true, "clipboard": "restored"})
	if got := log.pasteOnly()[before:]; len(got) != 0 {
		t.Errorf("a plain success is logged: %q", got)
	}
}

func TestPasteDropsAReaderWordItDoesNotKnow(t *testing.T) {
	m, up, h, log := pasteTest(t, 0)
	for _, word := range []string{"Invented Window Title", "Unverified", "unverified ", "verified", "unknown", ""} {
		// the paste stays a success
		wantRes(t, doPaste(t, m, up, h, map[string]any{"clipboard": "restored", "reader": word}),
			map[string]any{"ok": true, "clipboard": "restored"})
		if got := log.pasteOnly(); len(got) != 0 {
			t.Errorf("reader %q: logged %q, want nothing", word, got)
		}
	}
	// beside a line that is written anyway
	doPaste(t, m, up, h, map[string]any{"clipboard": "not_restored", "reader": "Invented Window Title"})
	want := []string{"session s_1: paste: ok clipboard=not_restored asked=-"}
	if got := log.pasteOnly(); !slices.Equal(got, want) {
		t.Errorf("log lines %q, want %q", got, want)
	}
}

// A reader goes with a success only: not with an error, nor with an answer that is taken as failed.
func TestPasteDropsTheReaderWithAnError(t *testing.T) {
	m, up, h, log := pasteTest(t, 0)
	for _, code := range link.PasteErrors {
		wantRes(t, doPaste(t, m, up, h, map[string]any{"error": code, "clipboard": "restored", "reader": "unverified"}),
			map[string]any{"ok": false, "error": code, "clipboard": "restored"})
	}
	for _, answer := range []map[string]any{
		{"reader": "unverified"}, // no clipboard word
		{"error": "Invented Window Title", "clipboard": "restored", "reader": "unverified"},
	} {
		res := doPaste(t, m, up, h, answer)
		if _, ok := res["reader"]; ok || res["ok"] != false {
			t.Errorf("%v: res = %v, want a failure without a reader", answer, res)
		}
	}
	for _, line := range log.all() {
		if strings.Contains(line, "reader") || strings.Contains(line, "unverified") {
			t.Errorf("a paste that failed is logged with a reader: %q", line)
		}
	}
}
