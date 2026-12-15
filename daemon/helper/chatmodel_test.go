// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package helper

import (
	"encoding/json"
	"strings"
	"testing"

	"github.com/abt-nz/it-support/daemon/brand"
)

func sp(s string) *string { return &s }

func cfg(chat string, name *string) TrayConfigMsg {
	var company *string
	if name != nil {
		company = sp("ACME") // a stored name comes with a stored company
	}
	return TrayConfigMsg{T: "tray_config", Chat: chat, Login: `PC\u`, PCName: "PC", FullName: name, Company: company}
}

func raw(v any) json.RawMessage { b, _ := json.Marshal(v); return b }

func TestModelNameRuleAndUnsupported(t *testing.T) {
	m := newChatModel()
	m.SetConfig(cfg("available", nil))
	if v := m.View(Current()); !v.NeedName || !v.Available {
		t.Fatalf("%+v", v)
	}
	if m.Sent("c1", "hi") {
		t.Fatal("a message was accepted with no name")
	}
	m.SetConfig(cfg("unsupported", sp("Ann")))
	v := m.View(Current())
	if v.Available || v.Notice != Current().Chat.Unsupported || v.FullName != "Ann" || v.NeedName {
		t.Fatalf("%+v", v)
	}
	if m.Sent("c1", "hi") {
		t.Fatal("a message was accepted although the chat is unsupported")
	}
}

func TestModelStatuses(t *testing.T) {
	c := Current().Chat
	m := newChatModel()
	m.SetConfig(cfg("available", sp("Ann")))
	if !m.Sent("c1", "hello") {
		t.Fatal("refused")
	}
	st := func() ChatLine { return m.View(Current()).Lines[0] }
	if st().Status != c.StatusSending || st().Label != c.You {
		t.Fatalf("%+v", st())
	}
	m.Ack(ChatAckMsg{CMID: "c1", OK: true, Pending: true})
	if st().Status != c.StatusSending { // pending:true while online (behind another message, or a stalled head) is still "Sending…"
		t.Fatalf("pending while online: %+v", st())
	}
	m.Ack(ChatAckMsg{CMID: "c1", OK: true, RequestID: "rq_1", MsgID: 1})
	if st().Status != c.StatusDelivered {
		t.Fatalf("ack: %+v", st())
	}
	m.State(ChatStateMsg{RequestID: "rq_1", State: "open", SeenUpto: 1})
	if st().Status != c.StatusRead {
		t.Fatalf("seen: %+v", st())
	}
	m.Sent("c2", "again")
	m.Ack(ChatAckMsg{CMID: "c2", OK: false, Error: "rate_limited"})
	l := m.View(Current()).Lines[1]
	if !l.Failed || !strings.HasPrefix(l.Status, "Not delivered: ") || strings.Contains(l.Status, "rate_limited") {
		t.Fatalf("%+v", l)
	}
	text, ok := m.Resend("c2", "c3")
	if !ok || text != "again" {
		t.Fatal("resend")
	}
	if l := m.View(Current()).Lines[1]; l.Failed || l.Status != c.StatusSending || l.CMID != "c3" {
		t.Fatalf("%+v", l)
	}
	// offline: a message that waits says so
	m.SetConfig(cfg("offline", sp("Ann")))
	if l := m.View(Current()).Lines[1]; l.Status != c.StatusWaiting {
		t.Fatalf("offline: %+v", l)
	}
	if m.View(Current()).Notice != c.Offline {
		t.Fatal("offline notice")
	}
}

func TestModelReplyUnreadLabelsAndDedupe(t *testing.T) {
	c := Current().Chat
	m := newChatModel()
	m.SetConfig(cfg("available", sp("Ann")))
	msg := ChatMsgMsg{RequestID: "rq_1", Msg: raw(map[string]any{"id": 2, "from": "support", "text": "<b>hi</b> http://x", "operator": "Bob", "kind": "ai"})}
	if !m.Msg(msg) {
		t.Fatal("a new reply must be signalled")
	}
	if m.Msg(msg) {
		t.Fatal("the same reply twice")
	}
	v := m.View(Current())
	if !v.Unread || !strings.HasSuffix(v.Header, c.UnreadMark) || v.Lines[0].Label != "AI on behalf of Bob" || v.Lines[0].Text != "<b>hi</b> http://x" {
		t.Fatalf("%+v", v)
	}
	m.ClearUnread()
	if m.View(Current()).Unread {
		t.Fatal("unread not cleared")
	}
	m.Msg(ChatMsgMsg{RequestID: "rq_1", Msg: raw(map[string]any{"id": 3, "from": "support", "text": "x", "operator": "Eve", "kind": "manual"})})
	if got := m.View(Current()).Lines[1].Label; got != "Eve" {
		t.Fatalf("label %q", got)
	}
}

func TestModelThreadReplacesHistoryKeepsOutboxAndSignalsUnshownReplies(t *testing.T) {
	m := newChatModel()
	m.SetConfig(cfg("available", sp("Ann")))
	if n := m.Thread(ChatThreadMsg{RequestID: sp("rq_1"), State: sp("open"), Messages: raw([]any{
		map[string]any{"id": 1, "from": "user", "text": "q", "status": "stored", "cmid": "c1"},
		map[string]any{"id": 2, "from": "support", "text": "a", "operator": "Bob", "kind": "manual", "shown": true},
	}), LastID: 2}); n != 0 || m.View(Current()).Unread {
		t.Fatalf("a shown reply is not new (n=%d)", n)
	}
	m.Sent("c9", "queued")
	// a fresh thread: the queued message stays; two replies that were never shown are signalled, as ONE count
	th := ChatThreadMsg{RequestID: sp("rq_1"), State: sp("open"), Messages: raw([]any{
		map[string]any{"id": 1, "from": "user", "text": "q", "status": "seen", "cmid": "c1"},
		map[string]any{"id": 2, "from": "support", "text": "a", "operator": "Bob", "shown": true},
		map[string]any{"id": 3, "from": "support", "text": "b", "operator": "Bob", "shown": false},
		map[string]any{"id": 4, "from": "support", "text": "c", "operator": "Bob", "shown": false},
	}), LastID: 4, SeenUpto: 1}
	if n := m.Thread(th); n != 2 {
		t.Fatalf("signalled %d, want 2", n)
	}
	v := m.View(Current())
	if len(v.Lines) != 5 || v.Lines[4].CMID != "c9" || !v.Unread || v.Lines[0].Status != Current().Chat.StatusRead {
		t.Fatalf("%+v", v)
	}
	// the same thread again: this tray host already signalled them
	if n := m.Thread(th); n != 0 {
		t.Fatalf("signalled again: %d", n)
	}
	// a reply seen through chat_msg is never signalled a second time by a later thread
	m2 := newChatModel()
	m2.SetConfig(cfg("available", sp("Ann")))
	m2.Msg(ChatMsgMsg{RequestID: "rq_1", Msg: raw(map[string]any{"id": 7, "from": "support", "text": "x", "operator": "Bob"})})
	if n := m2.Thread(ChatThreadMsg{RequestID: sp("rq_1"), State: sp("open"), Messages: raw([]any{
		map[string]any{"id": 7, "from": "support", "text": "x", "operator": "Bob", "shown": false}})}); n != 0 {
		t.Fatalf("a message that came by chat_msg was signalled again: %d", n)
	}
}

func TestModelThreadMergesAPendingMessageByCMID(t *testing.T) {
	m := newChatModel()
	m.SetConfig(cfg("available", sp("Ann")))
	m.Sent("c1", "hello")
	m.Sent("c2", "failed one")
	m.Ack(ChatAckMsg{CMID: "c2", Error: "store_failed"})
	m.Thread(ChatThreadMsg{RequestID: sp("rq_1"), State: sp("open"), Messages: raw([]any{
		map[string]any{"id": 1, "from": "user", "text": "hello", "status": "stored", "cmid": "c1"},
		map[string]any{"id": 2, "from": "user", "text": "failed one", "status": "stored", "cmid": "c2"},
	})})
	v := m.View(Current())
	if len(v.Lines) != 2 || v.Lines[0].Status != Current().Chat.StatusDelivered || v.Lines[1].Failed {
		t.Fatalf("a stored message must replace the local line, not repeat it: %+v", v.Lines)
	}
	// a late ack of the merged message changes nothing
	m.Ack(ChatAckMsg{CMID: "c1", OK: true, Pending: true})
	if v := m.View(Current()); len(v.Lines) != 2 || v.Lines[0].Status != Current().Chat.StatusDelivered {
		t.Fatalf("%+v", v.Lines)
	}
}

func TestModelWaitingOnlyWhenOfflineAndRerendersOnConfig(t *testing.T) {
	c := Current().Chat
	m := newChatModel()
	m.SetConfig(cfg("available", sp("Ann")))
	m.Sent("c1", "hi")
	m.Ack(ChatAckMsg{CMID: "c1", OK: true, Pending: true})
	if st := m.View(Current()).Lines[0].Status; st != c.StatusSending {
		t.Fatalf("online + pending = %q", st)
	}
	m.SetConfig(cfg("offline", sp("Ann")))
	if st := m.View(Current()).Lines[0].Status; st != c.StatusWaiting {
		t.Fatalf("offline = %q", st)
	}
	m.SetConfig(cfg("available", sp("Ann")))
	if st := m.View(Current()).Lines[0].Status; st != c.StatusSending {
		t.Fatalf("back online = %q", st)
	}
}

func TestModelClosedRequestAndNextMessageOpensNew(t *testing.T) {
	c := Current().Chat
	m := newChatModel()
	m.SetConfig(cfg("available", sp("Ann")))
	m.Thread(ChatThreadMsg{RequestID: sp("rq_1"), State: sp("closed"), CloseReason: "support", Messages: raw([]any{
		map[string]any{"id": 1, "from": "user", "text": "q"}, map[string]any{"id": 2, "from": "support", "text": "done", "operator": "Bob"}})})
	if m.View(Current()).Notice != c.Closed {
		t.Fatalf("%q", m.View(Current()).Notice)
	}
	// idle and pc_removed are "Closed", not "Closed by support"
	for _, reason := range []string{"idle", "pc_removed"} {
		m.State(ChatStateMsg{RequestID: "rq_1", State: "closed", Reason: reason})
		if got := m.View(Current()).Notice; got != c.ClosedOther || got == c.Closed {
			t.Fatalf("%s: %q", reason, got)
		}
	}
	m.State(ChatStateMsg{RequestID: "rq_1", State: "closed", Reason: "support"})
	if m.View(Current()).Notice != c.Closed {
		t.Fatal("support close")
	}
	m.Sent("n1", "new problem")
	m.Ack(ChatAckMsg{CMID: "n1", OK: true, RequestID: "rq_2", MsgID: 1})
	v := m.View(Current())
	if v.Notice != "" || len(v.Lines) != 1 || v.Lines[0].Text != "new problem" {
		t.Fatalf("%+v", v)
	}
}

func TestChatTextsHaveEveryStringInBothLocales(t *testing.T) {
	for _, l := range []Locale{LocaleEN, LocaleRU} {
		c := TextsFor(l).Chat
		for name, s := range map[string]string{"ChatHeader": c.ChatHeader, "UnreadMark": c.UnreadMark, "You": c.You, "YouAre": c.YouAre, "Change": c.Change,
			"NameLabel": c.NameLabel, "NameSave": c.NameSave, "NameCancel": c.NameCancel, "NamePrompt": c.NamePrompt, "NameInvalid": c.NameInvalid,
			"NameSaveFailed": c.NameSaveFailed, "Send": c.Send, "InputHint": c.InputHint, "Unsupported": c.Unsupported, "Closed": c.Closed, "ClosedOther": c.ClosedOther,
			"MenuChat": c.MenuChat, "MenuExit": c.MenuExit, "NotifyTitle": c.NotifyTitle, "NotifyText": c.NotifyText,
			"AIFrom": c.AIFrom, "StatusSending": c.StatusSending, "StatusDelivered": c.StatusDelivered, "StatusRead": c.StatusRead,
			"StatusWaiting": c.StatusWaiting, "StatusFailed": c.StatusFailed, "Offline": c.Offline, "Empty": c.Empty} {
			if s == "" {
				t.Errorf("%s: %s is empty", l, name)
			}
		}
		for _, code := range []string{"name_required", "outbox_full", "unsupported", "rate_limited", "text_too_long", "text_invalid", "too_many_requests", "unavailable", "journal_failed", "store_failed", "bad_request"} {
			if c.Reason(code) == code {
				t.Errorf("%s: no text for %s", l, code)
			}
		}
	}
	ru := TextsFor(LocaleRU).Chat
	if ru.SenderLabel("Анна", "ai") != "ИИ от имени Анна" || ru.You != "Вы" {
		t.Fatal("russian chat labels")
	}
	// the tooltip is the product name only, session or not
	for _, l := range []Locale{LocaleEN, LocaleRU} {
		tx := TextsFor(l)
		if tx.TrayTooltip() != brand.DisplayName || tx.TrayTooltip([]IndicatorOperator{{Name: "Ann", Kind: "manual"}}) != brand.DisplayName {
			t.Fatalf("tooltip %q", tx.TrayTooltip())
		}
	}
}
