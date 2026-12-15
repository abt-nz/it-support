// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package helper

import (
	"encoding/json"
	"sync"
)

// ChatLine is one rendered message of the chat pane. Plain text only: the window must never interpret Text
// as HTML or rich text, and links are not clickable.
type ChatLine struct {
	Mine   bool
	Label  string // "You", the operator's name, "AI on behalf of <operator>"
	Text   string
	Status string // user messages only
	Failed bool   // the user may resend
	CMID   string
}

// ChatView is everything the window draws of the chat pane.
type ChatView struct {
	Available bool   // the input is enabled
	Notice    string // Unsupported / Offline / Closed line ("" = none)
	FullName  string // "" = no name stored: the pane shows the profile form
	Company   string // "" = no company stored: the pane shows the profile form
	NeedName  bool   // the full name OR the company is missing: the profile form is shown, nothing can be sent
	PCName    string
	Login     string
	Lines     []ChatLine
	Unread    bool
	Header    string // collapsed header text
	NameError string // the last name save failed ("" = no error)
	CanResend bool   // the last user message failed: the window offers Resend
}

type chatEntry struct {
	reqID    string
	id       int
	mine     bool
	text     string
	operator string
	kind     string
	cmid     string
	pending  bool // no final ack yet
	failCode string
	seen     bool // server says an agent read it
}

// ErrCodeInvalid is profile_result.error for a name the service refused.
const ErrCodeInvalid = "invalid"

// chatModel is the state of the chat pane as the tray host knows it from the service: platform independent,
// so the logic (statuses, unread, closed requests, the name rule) is unit tested on any host.
type chatModel struct {
	mu       sync.Mutex
	cfg      TrayConfigMsg
	haveCfg  bool
	reqID    string
	state    string // "open" | "closed" | ""
	reason   string
	seenUpto int
	entries  []chatEntry
	unread   bool
	nameErr  string // last profile_result error code
	// signalled are the support message ids per request this tray host already signalled as new (a fresh
	// process has none, so a reply stored while it was not running is signalled once on the first thread).
	signalled map[string]map[int]bool
}

func newChatModel() *chatModel { return &chatModel{} }

// SetConfig applies tray_config.
func (m *chatModel) SetConfig(c TrayConfigMsg) {
	m.mu.Lock()
	defer m.mu.Unlock()
	m.cfg, m.haveCfg = c, true
	m.nameErr = ""
}

// ChatAvailable is true when messages can be sent now or queued (not "unsupported").
func (m *chatModel) chatMode() string {
	if !m.haveCfg {
		return "offline"
	}
	return m.cfg.Chat
}

// NameCode returns the last profile_result error ("" none) and clears it.
func (m *chatModel) NameError() string {
	m.mu.Lock()
	defer m.mu.Unlock()
	e := m.nameErr
	m.nameErr = ""
	return e
}

// ProfileResult applies profile_result.
func (m *chatModel) ProfileResult(r ProfileResultMsg) {
	m.mu.Lock()
	defer m.mu.Unlock()
	if r.OK {
		m.nameErr = ""
		n := r.FullName
		m.cfg.FullName = &n // tray_config follows, this only makes the form close at once
		if r.Company != "" {
			c := r.Company
			m.cfg.Company = &c
		}
		return
	}
	m.nameErr = r.Error
}

type wireMsg struct {
	ID       int    `json:"id"`
	From     string `json:"from"`
	Text     string `json:"text"`
	Operator string `json:"operator"`
	Kind     string `json:"kind"`
	CMID     string `json:"cmid"`
	Status   string `json:"status"`
	Shown    *bool  `json:"shown"` // support messages: false = never shown on this PC yet
}

// signal marks a support message as signalled and reports whether it was new. mu held.
func (m *chatModel) signal(reqID string, id int) bool {
	if m.signalled == nil {
		m.signalled = map[string]map[int]bool{}
	}
	set := m.signalled[reqID]
	if set == nil {
		set = map[int]bool{}
		m.signalled[reqID] = set
	}
	if set[id] {
		return false
	}
	set[id] = true
	return true
}

// Thread applies chat_thread: the relay's view replaces the history; messages still waiting for a final ack
// stay at the end unless the thread already holds a stored message with the same cmid (it replaces the local
// line, so a message is never shown twice). It returns how many support messages with shown:false this tray
// host had not signalled yet: when > 0 the unread mark is set and the caller shows ONE notification.
func (m *chatModel) Thread(t ChatThreadMsg) int {
	m.mu.Lock()
	defer m.mu.Unlock()
	var list []wireMsg
	_ = json.Unmarshal(t.Messages, &list)
	m.reqID, m.state, m.reason, m.seenUpto = "", "", t.CloseReason, t.SeenUpto
	if t.RequestID != nil {
		m.reqID = *t.RequestID
	}
	if t.State != nil {
		m.state = *t.State
	}
	stored := map[string]bool{}
	for _, w := range list {
		if w.ID > 0 && w.From == "user" && w.CMID != "" {
			stored[w.CMID] = true
		}
	}
	var keep []chatEntry
	for _, e := range m.entries {
		if (e.pending || e.failCode != "") && !(e.cmid != "" && stored[e.cmid]) {
			keep = append(keep, e)
		}
	}
	m.entries = m.entries[:0]
	fresh := 0
	for _, w := range list {
		if w.ID <= 0 {
			continue
		}
		m.entries = append(m.entries, chatEntry{reqID: m.reqID, id: w.ID, mine: w.From == "user", text: w.Text,
			operator: w.Operator, kind: w.Kind, cmid: w.CMID, seen: w.Status == "seen"})
		if w.From == "support" && m.reqID != "" && w.Shown != nil && !*w.Shown && m.signal(m.reqID, w.ID) {
			fresh++
		}
	}
	m.entries = append(m.entries, keep...)
	if fresh > 0 {
		m.unread = true
	}
	return fresh
}

func (m *chatModel) maxSupportID() int {
	n := 0
	for _, e := range m.entries {
		if !e.mine && e.id > n {
			n = e.id
		}
	}
	return n
}

// Msg applies chat_msg and reports whether it is a new reply (the tray then signals it).
func (m *chatModel) Msg(c ChatMsgMsg) bool {
	m.mu.Lock()
	defer m.mu.Unlock()
	var w wireMsg
	if json.Unmarshal(c.Msg, &w) != nil || w.ID <= 0 {
		return false
	}
	for _, e := range m.entries {
		if !e.mine && e.id == w.ID && e.reqID == c.RequestID {
			return false // already in the history
		}
	}
	if c.RequestID != m.reqID {
		m.reqID, m.state, m.reason, m.seenUpto = c.RequestID, "open", "", 0
		m.dropOtherRequests()
	}
	m.entries = append(m.entries, chatEntry{reqID: c.RequestID, id: w.ID, text: w.Text, operator: w.Operator, kind: w.Kind})
	m.signal(c.RequestID, w.ID)
	m.unread = true
	return true
}

func (m *chatModel) dropOtherRequests() {
	out := m.entries[:0]
	for _, e := range m.entries {
		if e.reqID == m.reqID || e.pending || e.failCode != "" {
			out = append(out, e)
		}
	}
	m.entries = out
}

// State applies chat_state.
func (m *chatModel) State(s ChatStateMsg) {
	m.mu.Lock()
	defer m.mu.Unlock()
	if m.reqID != "" && s.RequestID != m.reqID {
		return
	}
	m.state, m.reason = s.State, s.Reason
	if s.SeenUpto > m.seenUpto {
		m.seenUpto = s.SeenUpto
	}
}

// Sent records a message the user just sent (status "Sending…") and returns false when it cannot be sent:
// no name or no company yet (the profile form is shown), or the chat is unsupported.
func (m *chatModel) Sent(cmid, text string) bool {
	m.mu.Lock()
	defer m.mu.Unlock()
	if m.chatMode() == "unsupported" || m.cfg.FullName == nil || m.cfg.Company == nil {
		return false
	}
	m.entries = append(m.entries, chatEntry{reqID: m.reqID, mine: true, text: text, cmid: cmid, pending: true})
	return true
}

// Ack applies chat_ack.
func (m *chatModel) Ack(a ChatAckMsg) {
	m.mu.Lock()
	defer m.mu.Unlock()
	for i := range m.entries {
		e := &m.entries[i]
		if e.cmid != a.CMID || !e.mine {
			continue
		}
		if e.id > 0 {
			return // already the stored message (a chat_thread merged it): a late ack changes nothing
		}
		switch {
		case a.OK && a.Pending:
			e.pending, e.failCode = true, ""
		case a.OK:
			e.pending, e.failCode = false, ""
			e.id = a.MsgID
			if a.RequestID != "" {
				e.reqID = a.RequestID
			}
			if a.RequestID != "" && a.RequestID != m.reqID {
				// the message opened a new request (the old one was closed)
				m.reqID, m.state, m.reason, m.seenUpto = a.RequestID, "open", "", 0
				m.dropOtherRequests()
			}
			if m.state == "" || m.state == "closed" {
				m.state, m.reason = "open", ""
			}
		default:
			e.pending, e.failCode = false, a.Error
			if e.failCode == "" {
				e.failCode = "unavailable"
			}
		}
		return
	}
}

// Resend marks a failed message as sending again and returns its text (ok false when cmid is not a failed one).
func (m *chatModel) Resend(oldCMID, newCMID string) (string, bool) {
	m.mu.Lock()
	defer m.mu.Unlock()
	for i := range m.entries {
		e := &m.entries[i]
		if e.cmid == oldCMID && e.mine && e.failCode != "" {
			e.cmid, e.failCode, e.pending = newCMID, "", true
			return e.text, true
		}
	}
	return "", false
}

// ClearUnread is called when the user opens the chat pane.
func (m *chatModel) ClearUnread() {
	m.mu.Lock()
	m.unread = false
	m.mu.Unlock()
}

// View renders the pane state for locale t.
func (m *chatModel) View(t *Texts) ChatView {
	m.mu.Lock()
	defer m.mu.Unlock()
	c := t.Chat
	v := ChatView{PCName: m.cfg.PCName, Login: m.cfg.Login, Unread: m.unread, Header: c.ChatHeader}
	if m.unread {
		v.Header += c.UnreadMark
	}
	if m.cfg.FullName != nil {
		v.FullName = *m.cfg.FullName
	}
	if m.cfg.Company != nil {
		v.Company = *m.cfg.Company
	}
	v.NeedName = m.cfg.FullName == nil || m.cfg.Company == nil
	switch m.nameErr {
	case "":
	case ErrCodeInvalid:
		v.NameError = c.NameInvalid
	default:
		v.NameError = c.NameSaveFailed
	}
	switch m.chatMode() {
	case "unsupported":
		v.Notice = c.Unsupported
	case "offline":
		v.Available = true
		v.Notice = c.Offline
	default:
		v.Available = true
	}
	if v.Notice == "" && m.state == "closed" {
		if m.reason == "support" {
			v.Notice = c.Closed
		} else {
			v.Notice = c.ClosedOther
		}
	}
	for _, e := range m.entries {
		if e.mine {
			l := ChatLine{Mine: true, Label: c.You, Text: e.text, CMID: e.cmid}
			switch {
			case e.failCode != "":
				l.Status, l.Failed = c.Failed(e.failCode), true
			case e.pending && m.chatMode() == "offline":
				l.Status = c.StatusWaiting // only with the relay unreachable; pending:true while online is "Sending…"
			case e.pending:
				l.Status = c.StatusSending
			case e.seen || (e.id > 0 && e.id <= m.seenUpto):
				l.Status = c.StatusRead
			default:
				l.Status = c.StatusDelivered
			}
			v.Lines = append(v.Lines, l)
			v.CanResend = l.Failed
			continue
		}
		v.Lines = append(v.Lines, ChatLine{Label: c.SenderLabel(e.operator, e.kind), Text: e.text})
	}
	return v
}
