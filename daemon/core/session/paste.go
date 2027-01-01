// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package session

import (
	"context"
	"encoding/json"
	"slices"
	"sync"
	"time"
	"unicode/utf8"

	"github.com/google/uuid"

	"github.com/abt-nz/it-support/daemon/core/link"
)

// Entering a text by paste (feature "paste_text", PROTOCOL.md "Entering text by paste"). The helper does all of it.
// The service checks the request, holds the session's clipboard lock so that no clip_get or clip_set of any operator
// lands inside, and passes on fixed words only: the text may be a password, so it is in no log and no answer.

const (
	pasteLockWait  = 2 * time.Second // for the session's clipboard lock: paste, clip_get, clip_set
	pasteLockEvery = 50 * time.Millisecond
	pasteExpires   = 1500 * time.Millisecond // the helper sends no ctrl+v after this
)

// pasteAsked: who was refused the text on the PC; told to the PC's own log only.
var pasteAsked = []string{"other", "unknown"}

// pasteAnswer is H->S paste_result.
type pasteAnswer struct {
	Req       string `json:"req"`
	Error     string `json:"error"`
	Clipboard string `json:"clipboard"`
	Asked     string `json:"asked"`
	Reader    string `json:"reader"`

	ClipboardRetry string `json:"clipboard_retry"`
	TextLeft       bool   `json:"text_left"`
}

// pasteText serves R->D paste_text. It answers the request exactly once.
func (m *Manager) pasteText(req request) {
	s, _, code := m.gate(req.SessionID)
	if code != "" {
		m.replyErr(req.ID, code)
		return
	}
	if req.Text == nil || !link.PasteTextOK(*req.Text) {
		m.replyErr(req.ID, "bad_request: text required, without line breaks and control characters")
		return
	}
	if utf8.RuneCountInString(*req.Text) > link.PasteMaxChars {
		m.replyErr(req.ID, "too_large: the text is over 4096 characters")
		return
	}
	if !lockWithin(s.ctx, &s.clipMu, pasteLockWait) {
		// not session_ended: the relay takes that word for a paste that may have been entered
		if s.ctx.Err() != nil {
			m.logPaste(s, "no_session", "", "", "", "")
			m.replyErr(req.ID, "no_session: the support session ended; nothing was entered")
			return
		}
		m.logPaste(s, link.PasteBusy, "", "", "", "")
		m.replyErr(req.ID, link.PasteBusy)
		return
	}
	// held until the answer: the clipboard is the paste's until then
	defer s.clipMu.Unlock()
	_, hc, code := m.gate(req.SessionID) // looked at after the wait: the helper may have been replaced meanwhile
	if code != "" {
		m.replyErr(req.ID, code)
		return
	}
	m.noteAction(s, req.AIAction)

	id := uuid.NewString()
	m.mu.Lock()
	now := m.now()
	hc.pasteReq = id
	select { // drop the answer of an earlier request that nobody took
	case <-hc.paste:
	default:
	}
	m.mu.Unlock()

	t := time.NewTimer(m.t.pasteWait())
	defer t.Stop()
	fail := func(word, reply string) {
		m.logPaste(s, word, "", "", "", "")
		m.replyErr(req.ID, reply)
	}
	if hc.send(map[string]any{"t": "paste", "req": id, "text": *req.Text, "expires": now.Add(pasteExpires).UnixMilli()}) != nil {
		fail("helper_lost", "helper_lost")
		return
	}
	select {
	case a := <-hc.paste:
		m.pasteDone(s, req.ID, a)
	case <-t.C:
		fail("timeout", "timeout: the PC's program did not answer the paste")
	case <-hc.lost:
		fail("helper_lost", "helper_lost")
	case <-s.ctx.Done():
		fail("session_ended", "session_ended")
	}
}

// pasteDone turns the helper's answer into the relay's. Only listed words go on: the rest of what came is dropped.
func (m *Manager) pasteDone(s *sess, id string, a pasteAnswer) {
	clip := ""
	if slices.Contains(link.PasteClipboard, a.Clipboard) {
		clip = a.Clipboard
	}
	asked := ""
	if slices.Contains(pasteAsked, a.Asked) {
		asked = a.Asked
	}
	retry := ""
	if clip == link.PasteNotRestored && slices.Contains(link.PasteRetries, a.ClipboardRetry) {
		retry = a.ClipboardRetry
	}
	word, reply := a.Error, a.Error
	switch {
	case a.Error == "" && clip != "":
		ok, reader := map[string]any{"clipboard": clip}, ""
		if slices.Contains(link.PasteReaders, a.Reader) { // another word is dropped, the paste stays a success
			reader = a.Reader
			ok["reader"] = reader
		}
		if retry != "" {
			ok["clipboard_retry"] = retry
		}
		if clip != link.PasteRestored || reader != "" {
			m.logPaste(s, "ok", clip, asked, reader, retry)
		}
		m.reply(id, ok)
		return
	case a.Error == "unsupported":
		reply = "unsupported: paste_text"
	case !slices.Contains(link.PasteErrors, a.Error):
		word, reply = "failed", "failed: the PC's program gave no usable answer to the paste"
	}
	m.logPaste(s, word, clip, asked, "", retry)
	var extra map[string]any
	if clip != "" {
		extra = map[string]any{"clipboard": clip}
		if retry != "" {
			extra["clipboard_retry"] = retry
		}
	}
	m.replyErrFields(id, reply, extra)
}

// logPaste writes what went wrong, or could not be told, to the PC's log, in fixed words: no text, no length, no
// window or program. " reader=" is there only with a reader, " clipboard_retry=" only with a retry.
func (m *Manager) logPaste(s *sess, word, clipboard, asked, reader, retry string) {
	or := func(v string) string {
		if v == "" {
			return "-"
		}
		return v
	}
	tail := ""
	if reader != "" {
		tail = " reader=" + reader
	}
	if retry != "" {
		tail += " clipboard_retry=" + retry
	}
	m.logf("session %s: paste: %s clipboard=%s asked=%s%s", s.id, word, or(clipboard), or(asked), tail)
}

// onPasteResult offers the answer to the request it belongs to. A restore that goes on is noted first, also of an
// answer that came too late for its request.
func (m *Manager) onPasteResult(hc *helperConn, raw []byte) {
	var a pasteAnswer
	if json.Unmarshal(raw, &a) != nil {
		return
	}
	m.mu.Lock()
	defer m.mu.Unlock()
	if a.Req != "" && a.Clipboard == link.PasteNotRestored && slices.Contains(link.PasteRetries, a.ClipboardRetry) {
		hc.restoring, hc.restoreLeft = a.Req, a.TextLeft
	}
	if a.Req != "" && a.Req == hc.pasteReq {
		offer(hc.paste, a)
	}
}

// onPasteRestore logs the later result of a restore that waited, once and only for the paste that announced it.
func (m *Manager) onPasteRestore(s *sess, hc *helperConn, raw []byte) {
	var a struct {
		Req      string `json:"req"`
		Result   string `json:"result"`
		TextLeft bool   `json:"text_left"`
	}
	if json.Unmarshal(raw, &a) != nil {
		return
	}
	m.mu.Lock()
	waited := a.Req != "" && a.Req == hc.restoring
	if waited {
		hc.restoring = ""
	}
	m.mu.Unlock()
	if !waited {
		return
	}
	result := "unknown"
	if slices.Contains(link.PasteRestoreResults, a.Result) {
		result = a.Result
	}
	m.logRestore(s, result, a.TextLeft)
}

// restoreCut logs a restore that was still waiting when its helper run ended.
func (m *Manager) restoreCut(s *sess, hc *helperConn) {
	m.mu.Lock()
	waited, left := hc.restoring != "", hc.restoreLeft
	hc.restoring = ""
	m.mu.Unlock()
	if waited {
		m.logRestore(s, "run_ended", left)
	}
}

// logRestore writes the end of a restore that waited; left: the entered text may be on the clipboard.
func (m *Manager) logRestore(s *sess, result string, left bool) {
	text := "not_left"
	if left {
		text = "may_be_left"
	}
	m.logf("session %s: paste: restore %s entered_text=%s", s.id, result, text)
}

// lockWithin takes mu, giving up after wait or when ctx ends.
func lockWithin(ctx context.Context, mu *sync.Mutex, wait time.Duration) bool {
	end := time.Now().Add(wait)
	for !mu.TryLock() {
		if !time.Now().Before(end) {
			return false
		}
		select {
		case <-ctx.Done():
			return false
		case <-time.After(pasteLockEvery):
		}
	}
	return true
}
