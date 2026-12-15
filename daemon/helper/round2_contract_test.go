// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package helper

// Round-2 contract tests of the tray host's chat model and window geometry, written from PROTOCOL.md "The
// tray host window (chat only)" and §E "Helper window placement". Own helpers, prefix r2h.

import (
	"encoding/json"
	"strings"
	"testing"
)

func r2hStr(s string) *string { return &s }

func r2hJSON(v any) json.RawMessage { b, _ := json.Marshal(v); return b }

func r2hConfig(chat string, name string) TrayConfigMsg {
	return TrayConfigMsg{T: "tray_config", Chat: chat, Login: `PC\u`, PCName: "PC", FullName: r2hStr(name), Company: r2hStr("ACME")}
}

func r2hThread(reqID, state string, msgs ...map[string]any) ChatThreadMsg {
	l := make([]any, len(msgs))
	for i, m := range msgs {
		l[i] = m
	}
	last := 0
	for _, m := range msgs {
		if id, ok := m["id"].(int); ok && id > last {
			last = id
		}
	}
	return ChatThreadMsg{RequestID: r2hStr(reqID), State: r2hStr(state), Messages: r2hJSON(l), LastID: last}
}

func r2hSupport(id int, shown bool) map[string]any {
	return map[string]any{"id": id, "from": "support", "text": "reply " + string(rune('a'+id)), "operator": "Bob", "kind": "manual", "shown": shown}
}

// ---- unread / signal ----

func TestRound2FreshProcessSignalsUnshownSupportMessagesOnce(t *testing.T) {
	m := newChatModel()
	m.SetConfig(r2hConfig("available", "Ann"))
	th := r2hThread("rq_1", "open",
		map[string]any{"id": 1, "from": "user", "text": "help", "cmid": "c1", "status": "stored"},
		r2hSupport(2, false),
		r2hSupport(3, false))
	if v := m.View(Current()); v.Unread {
		t.Fatal("unread before any thread")
	}
	n := m.Thread(th)
	if n <= 0 {
		t.Fatalf("a thread holding never-shown support messages gave no signal (n=%d)", n)
	}
	// one chat_thread = ONE signal for the caller, however many messages it holds
	signals := 0
	if n > 0 {
		signals++
	}
	if signals != 1 {
		t.Fatalf("%d signals", signals)
	}
	v := m.View(Current())
	if !v.Unread || !strings.HasSuffix(v.Header, Current().Chat.UnreadMark) {
		t.Fatalf("not marked unread: %+v", v)
	}
	// the same thread again: nothing new
	if again := m.Thread(th); again != 0 {
		t.Fatalf("the same thread signalled again: %d", again)
	}
	if !m.View(Current()).Unread {
		t.Fatal("a repeated thread cleared the unread mark")
	}
	// opening the window clears the mark, and the same thread does not bring it back
	m.ClearUnread()
	if m.View(Current()).Unread {
		t.Fatal("ClearUnread")
	}
	if again := m.Thread(th); again != 0 || m.View(Current()).Unread {
		t.Fatalf("a thread signalled after the user opened the window: %d", again)
	}
	// a respawned tray host is a fresh process: it signals the same unshown messages once more
	fresh := newChatModel()
	fresh.SetConfig(r2hConfig("available", "Ann"))
	if got := fresh.Thread(th); got <= 0 || !fresh.View(Current()).Unread {
		t.Fatalf("fresh process: %d", got)
	}
}

func TestRound2ShownOrUserMessagesNeverSignal(t *testing.T) {
	m := newChatModel()
	m.SetConfig(r2hConfig("available", "Ann"))
	n := m.Thread(r2hThread("rq_1", "open",
		map[string]any{"id": 1, "from": "user", "text": "q", "cmid": "c1", "status": "stored", "shown": false},
		r2hSupport(2, true),
		r2hSupport(3, true)))
	if n != 0 || m.View(Current()).Unread {
		t.Fatalf("shown messages signalled: n=%d", n)
	}
	// a thread with no request at all
	if n := m.Thread(ChatThreadMsg{Messages: r2hJSON([]any{})}); n != 0 || m.View(Current()).Unread {
		t.Fatalf("empty thread: %d", n)
	}
}

func TestRound2OnlyTheNewUnshownMessageSignalsInALaterThread(t *testing.T) {
	m := newChatModel()
	m.SetConfig(r2hConfig("available", "Ann"))
	if m.Thread(r2hThread("rq_1", "open", r2hSupport(2, false))) <= 0 {
		t.Fatal("first")
	}
	m.ClearUnread()
	n := m.Thread(r2hThread("rq_1", "open", r2hSupport(2, false), r2hSupport(3, false)))
	if n != 1 {
		t.Fatalf("only message 3 is new, got %d", n)
	}
	// a reply that arrived live (chat_msg) is not signalled again by a thread that still says shown:false
	m2 := newChatModel()
	m2.SetConfig(r2hConfig("available", "Ann"))
	if !m2.Msg(ChatMsgMsg{RequestID: "rq_9", Msg: r2hJSON(r2hSupport(4, true))}) {
		t.Fatal("chat_msg is a new reply")
	}
	m2.ClearUnread()
	if n := m2.Thread(r2hThread("rq_9", "open", r2hSupport(4, false))); n != 0 || m2.View(Current()).Unread {
		t.Fatalf("a message already signalled by chat_msg was signalled again: %d", n)
	}
	// the same id in ANOTHER request is a different message
	if n := m2.Thread(r2hThread("rq_10", "open", r2hSupport(4, false))); n != 1 {
		t.Fatalf("a new request's message 4: %d", n)
	}
}

// ---- merge of pending and stored ----

func TestRound2PendingLineAndStoredMessageWithTheSameCMIDAreOneLine(t *testing.T) {
	c := Current().Chat
	m := newChatModel()
	m.SetConfig(r2hConfig("available", "Ann"))
	if !m.Sent("11111111-1111-4111-8111-111111111111", "hello") {
		t.Fatal("refused")
	}
	m.Ack(ChatAckMsg{CMID: "11111111-1111-4111-8111-111111111111", OK: true, Pending: true})
	if l := m.View(Current()).Lines; len(l) != 1 || l[0].Status != c.StatusSending {
		t.Fatalf("%+v", l)
	}
	m.Thread(r2hThread("rq_1", "open",
		map[string]any{"id": 1, "from": "user", "text": "hello", "cmid": "11111111-1111-4111-8111-111111111111", "status": "stored"}))
	v := m.View(Current())
	if len(v.Lines) != 1 {
		t.Fatalf("shown twice: %+v", v.Lines)
	}
	if v.Lines[0].Status != c.StatusDelivered || v.Lines[0].Failed {
		t.Fatalf("%+v", v.Lines[0])
	}
	// a seen message
	m.Thread(r2hThread("rq_1", "open",
		map[string]any{"id": 1, "from": "user", "text": "hello", "cmid": "11111111-1111-4111-8111-111111111111", "status": "seen"}))
	if l := m.View(Current()).Lines; len(l) != 1 || l[0].Status != c.StatusRead {
		t.Fatalf("%+v", l)
	}
}

func TestRound2FailedLineAlsoMergesAndOtherPendingLinesStay(t *testing.T) {
	m := newChatModel()
	m.SetConfig(r2hConfig("available", "Ann"))
	m.Sent("a", "stored one")
	m.Sent("b", "still pending")
	m.Sent("c", "failed one")
	m.Ack(ChatAckMsg{CMID: "c", OK: false, Error: "store_failed"})
	m.Thread(r2hThread("rq_1", "open",
		map[string]any{"id": 1, "from": "user", "text": "stored one", "cmid": "a", "status": "stored"},
		map[string]any{"id": 2, "from": "user", "text": "failed one", "cmid": "c", "status": "stored"}))
	v := m.View(Current())
	if len(v.Lines) != 3 {
		t.Fatalf("%+v", v.Lines)
	}
	texts := map[string]int{}
	for _, l := range v.Lines {
		texts[l.Text]++
		if l.Failed {
			t.Fatalf("a stored message is still shown as failed: %+v", l)
		}
	}
	for _, s := range []string{"stored one", "still pending", "failed one"} {
		if texts[s] != 1 {
			t.Fatalf("%q shown %d times: %+v", s, texts[s], v.Lines)
		}
	}
	if v.CanResend {
		t.Fatal("nothing failed any more")
	}
}

// ---- statuses ----

func TestRound2PendingLineShowsWaitingOfflineAndSendingOnline(t *testing.T) {
	for _, loc := range []Locale{LocaleEN, LocaleRU} {
		tx := TextsFor(loc)
		c := tx.Chat
		if c.StatusWaiting == "" || c.StatusSending == "" || c.StatusWaiting == c.StatusSending {
			t.Fatalf("%s: the two statuses must be distinct non-empty texts", loc)
		}
		for _, pendingAck := range []bool{false, true} {
			m := newChatModel()
			m.SetConfig(r2hConfig("available", "Ann"))
			m.Sent("m1", "hi")
			if pendingAck {
				m.Ack(ChatAckMsg{CMID: "m1", OK: true, Pending: true})
			}
			if st := m.View(tx).Lines[0].Status; st != c.StatusSending {
				t.Fatalf("%s available pending=%v: %q", loc, pendingAck, st)
			}
			m.SetConfig(r2hConfig("offline", "Ann"))
			if st := m.View(tx).Lines[0].Status; st != c.StatusWaiting {
				t.Fatalf("%s offline pending=%v: %q", loc, pendingAck, st)
			}
			if v := m.View(tx); v.Notice != c.Offline || !v.Available {
				t.Fatalf("%s offline notice: %+v", loc, v)
			}
			m.SetConfig(r2hConfig("available", "Ann"))
			if st := m.View(tx).Lines[0].Status; st != c.StatusSending {
				t.Fatalf("%s back online: %q", loc, st)
			}
			// the final ack ends both
			m.Ack(ChatAckMsg{CMID: "m1", OK: true, RequestID: "rq_1", MsgID: 1})
			if st := m.View(tx).Lines[0].Status; st != c.StatusDelivered {
				t.Fatalf("%s delivered: %q", loc, st)
			}
			m.SetConfig(r2hConfig("offline", "Ann"))
			if st := m.View(tx).Lines[0].Status; st != c.StatusDelivered {
				t.Fatalf("%s: a delivered message said %q once offline", loc, st)
			}
		}
	}
	en := TextsFor(LocaleEN).Chat
	if !strings.Contains(en.StatusSending, "Sending") || !strings.Contains(en.StatusWaiting, "Waiting for connection") {
		t.Fatalf("%q %q", en.StatusSending, en.StatusWaiting)
	}
}

func TestRound2ErrorAckIsNotDeliveredAndResendNeedsANewCMID(t *testing.T) {
	m := newChatModel()
	m.SetConfig(r2hConfig("available", "Ann"))
	m.Sent("e1", "text")
	m.Ack(ChatAckMsg{CMID: "e1", OK: false, Error: "rate_limited"})
	v := m.View(TextsFor(LocaleEN))
	if len(v.Lines) != 1 || !v.Lines[0].Failed || !strings.HasPrefix(v.Lines[0].Status, "Not delivered: ") || !v.CanResend {
		t.Fatalf("%+v", v)
	}
	if strings.Contains(v.Lines[0].Status, "rate_limited") {
		t.Fatalf("a raw error code is shown to the user: %q", v.Lines[0].Status)
	}
	m.Ack(ChatAckMsg{CMID: "e1", OK: false, Error: "outbox_full"})
	if l := m.View(TextsFor(LocaleEN)).Lines[0]; !l.Failed || strings.Contains(l.Status, "outbox_full") {
		t.Fatalf("%+v", l)
	}
	text, ok := m.Resend("e1", "e2")
	if !ok || text != "text" {
		t.Fatalf("%q %v", text, ok)
	}
	if l := m.View(Current()).Lines[0]; l.CMID != "e2" || l.Failed {
		t.Fatalf("%+v", l)
	}
	if _, ok := m.Resend("e1", "e3"); ok {
		t.Fatal("the old cmid can be resent twice")
	}
}

func TestRound2UnsupportedDisablesTheInputAndRefusesMessages(t *testing.T) {
	m := newChatModel()
	m.SetConfig(r2hConfig("unsupported", "Ann"))
	v := m.View(TextsFor(LocaleEN))
	if v.Available || v.Notice != "Chat with support is not available" {
		t.Fatalf("%+v", v)
	}
	if m.Sent("u1", "x") {
		t.Fatal("a message was accepted")
	}
	// no name: the name form, no message
	m.SetConfig(TrayConfigMsg{Chat: "available"})
	if v := m.View(Current()); !v.NeedName || v.FullName != "" {
		t.Fatalf("%+v", v)
	}
	if m.Sent("u2", "x") {
		t.Fatal("a message was accepted with no name")
	}
}

// ---- closed requests ----

func TestRound2ClosedBySupportAndClosedForOtherReasonsShowDifferentTexts(t *testing.T) {
	for _, loc := range []Locale{LocaleEN, LocaleRU} {
		tx := TextsFor(loc)
		notice := func(reason string) string {
			m := newChatModel()
			m.SetConfig(r2hConfig("available", "Ann"))
			th := r2hThread("rq_1", "closed", map[string]any{"id": 1, "from": "user", "text": "q", "cmid": "c", "status": "seen"})
			th.CloseReason = reason
			m.Thread(th)
			return m.View(tx).Notice
		}
		sup, idle, removed := notice("support"), notice("idle"), notice("pc_removed")
		if sup == "" || idle == "" || removed == "" {
			t.Fatalf("%s: a closed request has no notice: %q %q %q", loc, sup, idle, removed)
		}
		if sup == idle {
			t.Fatalf("%s: support and idle close show the same text %q", loc, sup)
		}
		if idle != removed {
			t.Fatalf("%s: idle %q and pc_removed %q must read the same", loc, idle, removed)
		}
		// the same through chat_state of an open thread
		m := newChatModel()
		m.SetConfig(r2hConfig("available", "Ann"))
		m.Thread(r2hThread("rq_1", "open", map[string]any{"id": 1, "from": "user", "text": "q", "cmid": "c"}))
		if n := m.View(tx).Notice; n != "" {
			t.Fatalf("%s: an open request shows %q", loc, n)
		}
		m.State(ChatStateMsg{RequestID: "rq_1", State: "closed", Reason: "support", SeenUpto: 1})
		if n := m.View(tx).Notice; n != sup {
			t.Fatalf("%s: chat_state support close: %q want %q", loc, n, sup)
		}
		m.State(ChatStateMsg{RequestID: "rq_1", State: "closed", Reason: "idle"})
		if n := m.View(tx).Notice; n != idle {
			t.Fatalf("%s: chat_state idle close: %q want %q", loc, n, idle)
		}
	}
	en := TextsFor(LocaleEN).Chat
	if en.Closed != "Closed by support" || en.ClosedOther != "Closed" {
		t.Fatalf("%q / %q", en.Closed, en.ClosedOther)
	}
}

func TestRound2OfflineNoticeBeatsClosedAndNextMessageOpensANewRequest(t *testing.T) {
	m := newChatModel()
	m.SetConfig(r2hConfig("available", "Ann"))
	th := r2hThread("rq_1", "closed", map[string]any{"id": 1, "from": "user", "text": "q", "cmid": "c"})
	th.CloseReason = "support"
	m.Thread(th)
	if m.View(Current()).Notice == "" {
		t.Fatal("no closed notice")
	}
	m.Sent("n1", "new problem")
	m.Ack(ChatAckMsg{CMID: "n1", OK: true, RequestID: "rq_2", MsgID: 1})
	v := m.View(Current())
	if v.Notice != "" {
		t.Fatalf("a new request still shows the closed notice: %q", v.Notice)
	}
	if len(v.Lines) != 1 || v.Lines[0].Text != "new problem" {
		t.Fatalf("the closed request's history stayed: %+v", v.Lines)
	}
}

func TestRound2MessagesArePlainTextWithSenderLabels(t *testing.T) {
	m := newChatModel()
	m.SetConfig(r2hConfig("available", "Ann"))
	m.Thread(r2hThread("rq_1", "open",
		map[string]any{"id": 1, "from": "user", "text": "<b>x</b> https://example.test", "cmid": "c"},
		map[string]any{"id": 2, "from": "support", "text": "<i>y</i> [link](http://z)", "operator": "Eve", "kind": "ai", "shown": true},
		map[string]any{"id": 3, "from": "support", "text": "z", "operator": "Eve", "kind": "manual", "shown": true}))
	v := m.View(TextsFor(LocaleEN))
	if len(v.Lines) != 3 {
		t.Fatalf("%+v", v.Lines)
	}
	if v.Lines[0].Label != "You" || v.Lines[0].Text != "<b>x</b> https://example.test" {
		t.Fatalf("%+v", v.Lines[0])
	}
	if v.Lines[1].Label != "AI on behalf of Eve" || v.Lines[1].Text != "<i>y</i> [link](http://z)" {
		t.Fatalf("%+v", v.Lines[1])
	}
	if v.Lines[2].Label != "Eve" {
		t.Fatalf("%+v", v.Lines[2])
	}
}

// ---- window geometry ----

type r2hScreen struct {
	name     string
	mon, wa  pxRect
	cornerOK func(wa pxRect, r pxRect, gap int) bool
}

func TestRound2AnchorPointKeepsTheWindowInsideTheWorkAreaAtTheCorner(t *testing.T) {
	const base = 40 // taskbar thickness at 100%
	screens := []r2hScreen{
		{"taskbar bottom", pxRect{0, 0, 1920, 1080}, pxRect{0, 0, 1920, 1080 - base},
			func(wa, r pxRect, g int) bool { return wa.R-r.R <= 2*g && wa.B-r.B <= 2*g }},
		{"taskbar right", pxRect{0, 0, 1920, 1080}, pxRect{0, 0, 1920 - 64, 1080},
			func(wa, r pxRect, g int) bool { return wa.R-r.R <= 2*g && wa.B-r.B <= 2*g }},
		{"taskbar top", pxRect{0, 0, 1920, 1080}, pxRect{0, base, 1920, 1080}, nil},
		{"taskbar left", pxRect{0, 0, 1920, 1080}, pxRect{64, 0, 1920, 1080}, nil},
		{"auto-hide taskbar", pxRect{0, 0, 1366, 768}, pxRect{0, 0, 1366, 768},
			func(wa, r pxRect, g int) bool { return wa.R-r.R <= 2*g && wa.B-r.B <= 2*g }},
		{"second monitor to the right", pxRect{1920, 0, 3840, 1080}, pxRect{1920, 0, 3840, 1040},
			func(wa, r pxRect, g int) bool { return wa.R-r.R <= 2*g && wa.B-r.B <= 2*g }},
		{"monitor left of the primary (negative origin)", pxRect{-2560, -200, 0, 1240}, pxRect{-2560, -200, 0, 1190},
			func(wa, r pxRect, g int) bool { return wa.R-r.R <= 2*g && wa.B-r.B <= 2*g }},
		{"small screen", pxRect{0, 0, 1024, 600}, pxRect{0, 0, 1024, 560},
			func(wa, r pxRect, g int) bool { return wa.R-r.R <= 2*g && wa.B-r.B <= 2*g }},
	}
	for _, s := range screens {
		for _, dpi := range []int{96, 120, 144, 168, 192} {
			// compact chat window: about 360 x 480 logical px
			w, h := 360*dpi/96, 480*dpi/96
			wa := s.wa
			if w > wa.R-wa.L || h > wa.B-wa.T {
				continue
			}
			x, y := anchorPoint(wa, s.mon, w, h, dpi)
			r := pxRect{x, y, x + w, y + h}
			if !r.within(wa) {
				t.Fatalf("%s @%d dpi: %+v is not inside the work area %+v", s.name, dpi, r, wa)
			}
			gap := 8 * dpi / 96
			if s.cornerOK != nil && !s.cornerOK(wa, r, gap) {
				t.Fatalf("%s @%d dpi: %+v is not at the bottom-right corner of %+v", s.name, dpi, r, wa)
			}
		}
	}
}

func TestRound2AnchorPointCorrectsAnOutOfRangeOrOversizedRequest(t *testing.T) {
	wa := pxRect{0, 0, 800, 560}
	mon := pxRect{0, 0, 800, 600}
	// a window as big as the work area still lands on it
	x, y := anchorPoint(wa, mon, 800, 560, 96)
	if r := (pxRect{x, y, x + 800, y + 560}); !r.within(wa) {
		t.Fatalf("%+v", r)
	}
	// a window taller than the work area: its top-left stays reachable (never above/left of the work area)
	x, y = anchorPoint(wa, mon, 360, 900, 96)
	if x < wa.L || y < wa.T {
		t.Fatalf("(%d,%d) is off the top-left of %+v", x, y, wa)
	}
	// dpi 0 means "no information": the same as 96
	x0, y0 := anchorPoint(wa, mon, 360, 400, 0)
	x1, y1 := anchorPoint(wa, mon, 360, 400, 96)
	if x0 != x1 || y0 != y1 {
		t.Fatalf("dpi 0: (%d,%d) vs (%d,%d)", x0, y0, x1, y1)
	}
	// a higher DPI never pushes the window out of the work area
	for _, dpi := range []int{96, 144, 240} {
		w, h := 360*dpi/96, 300*dpi/96
		x, y := anchorPoint(pxRect{0, 0, 3840, 2100}, pxRect{0, 0, 3840, 2160}, w, h, dpi)
		if r := (pxRect{x, y, x + w, y + h}); !r.within(pxRect{0, 0, 3840, 2100}) {
			t.Fatalf("%d dpi: %+v", dpi, r)
		}
	}
}

func TestRound2AnchorPointIsDeterministicAndPure(t *testing.T) {
	wa, mon := pxRect{0, 0, 1920, 1040}, pxRect{0, 0, 1920, 1080}
	x1, y1 := anchorPoint(wa, mon, 360, 480, 96)
	for i := 0; i < 5; i++ {
		if x, y := anchorPoint(wa, mon, 360, 480, 96); x != x1 || y != y1 {
			t.Fatal("anchorPoint is not a pure function of its arguments")
		}
	}
	// a window anchored for the chat is above the taskbar, not under it
	if y1+480 > wa.B {
		t.Fatalf("the window overlaps the taskbar: bottom %d, work area bottom %d", y1+480, wa.B)
	}
}
