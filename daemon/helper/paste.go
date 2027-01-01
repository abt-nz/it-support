// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package helper

import (
	"context"
	"strings"
	"time"
	"unicode/utf16"

	"github.com/abt-nz/it-support/daemon/core/link"
)

// Entering a text by paste (PROTOCOL.md "Entering text by paste"): read the clipboard, put the text on it, send
// ctrl+v (one job of the desktop worker), wait for the program with the focus to read it, put the old content back
// (a second job). Nothing here logs, and no result carries the text.

// pasteChromiumClass reports whether a window class is one of Chromium: Edge, Chrome, Electron programs and programs
// that embed it.
func pasteChromiumClass(name string) bool {
	return strings.HasPrefix(name, "Chrome_WidgetWin_") || name == "Chrome_RenderWidgetHostHWND"
}

// Paster is a Backend that can enter a text through the clipboard. BeginPaste and PutBack run on the desktop worker.
type Paster interface {
	// BeginPaste takes text over (UTF-16, no NUL at the end) and clears it when it is no longer needed. code "" = ctrl+v
	// was sent. run is nil exactly when the clipboard was not changed; otherwise, also with a code, PutBack and End
	// follow. send runs the key chord unless a consent prompt is up.
	BeginPaste(text []uint16, until time.Time, send func(chord func() error) (paused bool, err error)) (run PasteRun, code string)
}

// PasteRun is one paste that has changed the clipboard.
type PasteRun interface {
	Read() <-chan struct{}       // closed when the text has been handed to a reader that may have it
	Lost() <-chan struct{}       // closed when another program has emptied or replaced the clipboard
	PutBack() (clipboard string) // one try; link.PasteNotRestored: try again
	Asked() string               // "", "other", "unknown": who was refused the text
	Reader() string              // "" or link.PasteReaderUnverified: who was handed the text could not be told
	End()                        // ends the window; waits at most 500 ms
}

const (
	pasteReadWait = 4 * time.Second        // for the target to read the text
	pasteSettle   = 500 * time.Millisecond // after its first read, for a second one
	pasteEvery    = 250 * time.Millisecond // between the tries to put the clipboard back
	pasteTries    = 8

	// After a read by a reader that could not be told: the target may not have been that one, and may read later.
	pasteSettleUnverified = 1500 * time.Millisecond

	// A run that ends: the service kills the helper 2 s after it closed the pipe.
	pasteEndEvery = 100 * time.Millisecond
	pasteEndFor   = 1200 * time.Millisecond
	pasteEndWait  = 1500 * time.Millisecond
)

// pasteTimes replaces the waits in tests; 0 = the constants.
type pasteTimes struct{ read, settle, unverified, every time.Duration }

func (t pasteTimes) withDefaults() pasteTimes {
	if t.read <= 0 {
		t.read = pasteReadWait
	}
	if t.settle <= 0 {
		t.settle = pasteSettle
	}
	if t.unverified <= 0 {
		t.unverified = pasteSettleUnverified
	}
	if t.every <= 0 {
		t.every = pasteEvery
	}
	return t
}

// pasterOf is the Paster behind b, nil when b cannot paste. The quick exe's surface wrapper hides the optional
// interfaces of the backend inside it.
func pasterOf(b Backend) Paster {
	if s, ok := b.(*surfaceBackend); ok {
		b = s.Backend
	}
	p, _ := b.(Paster)
	return p
}

// handlePaste answers a paste with exactly one paste_result. It runs on the reader and does not wait: the first job
// is queued from here, behind the input that came before.
func (r *runner) handlePaste(ctx context.Context, msg PasteMsg) {
	p := pasterOf(r.backend)
	if p == nil {
		r.pasteResult(PasteResultMsg{Req: msg.Req, Error: "unsupported"})
		return
	}
	if !r.pasting.CompareAndSwap(false, true) {
		r.pasteResult(PasteResultMsg{Req: msg.Req, Error: link.PasteBusy})
		return
	}
	text, until := utf16.Encode([]rune(msg.Text)), time.UnixMilli(msg.Expires)
	r.pasteWG.Add(1)
	r.deskPost(func() { r.beginPaste(ctx, p, msg.Req, text, until) })
}

// beginPaste is the first job of a paste (on the desktop worker).
func (r *runner) beginPaste(ctx context.Context, p Paster, req string, text []uint16, until time.Time) {
	var run PasteRun
	code := ""
	switch {
	case ctx.Err() != nil || !time.Now().Before(until): // the run ends, or the service has given up
		code = link.PasteBusy
	case r.desk != nil && (r.desk.attachErr != nil || r.desk.last == "winlogon"): // the worker's own fields
		code = link.PasteSecureDesktop
	case r.gate.shut():
		code = link.PastePromptOpen
	default:
		run, code = p.BeginPaste(text, until, r.gate.chord)
		text = nil // the backend's now
	}
	clear(text)
	if code == link.PastePromptOpen {
		r.refusals.note(link.RefusedWindowPrompt, false, 1) // one press, as typing counts what it drops
	}
	if run != nil {
		go r.finishPaste(ctx, req, run, code)
		return
	}
	if code == "" { // ctrl+v cannot have been sent without a change of the clipboard
		code = link.PasteClipboardFailed
	}
	r.pasting.Store(false) // before the result: a paste right behind it must not be busy
	r.pasteResult(PasteResultMsg{Req: req, Error: code})
	r.pasteWG.Done()
}

// finishPaste waits, outside the worker, for the target to read the text, and puts the clipboard back. A run that
// ends does not wait for the read any more.
func (r *runner) finishPaste(ctx context.Context, req string, run PasteRun, code string) {
	defer r.pasteWG.Done()
	times := r.pasteT.withDefaults()
	if code == "" {
		t := time.NewTimer(times.read)
		defer t.Stop()
		select {
		case <-run.Read():
		case <-run.Lost():
		case <-t.C:
		case <-ctx.Done():
		}
		if signalled(run.Read()) {
			settle := times.settle
			if run.Reader() != "" {
				settle = times.unverified
			}
			select {
			case <-time.After(settle):
			case <-run.Lost():
			case <-ctx.Done():
			}
		}
	}
	clipboard := r.putBack(ctx, run, times.every)
	asked := run.Asked()
	run.End()
	// Looked at after the end, when nothing can be given any more: a target that read just before the restore has the
	// text, whatever the wait said.
	if code == "" && !signalled(run.Read()) {
		code = link.PasteNotRead
	}
	reader := ""
	if code == "" {
		reader = run.Reader()
	}
	r.pasting.Store(false) // before the result: a paste right behind it must not be busy
	r.pasteResult(PasteResultMsg{Req: req, Error: code, Clipboard: clipboard, Asked: asked, Reader: reader})
}

// putBack tries to restore the clipboard until it works or the tries are used up; in a run that ends, faster and for
// a shorter time.
func (r *runner) putBack(ctx context.Context, run PasteRun, every time.Duration) string {
	var giveUp time.Time
	for try := 1; ; try++ {
		clipboard := link.PasteNotRestored
		if !r.deskDo(func() { clipboard = run.PutBack() }) || clipboard != link.PasteNotRestored {
			return clipboard
		}
		if ctx.Err() == nil {
			if try >= pasteTries {
				return clipboard
			}
			select {
			case <-time.After(every):
			case <-ctx.Done():
			}
			continue
		}
		if giveUp.IsZero() {
			giveUp = time.Now().Add(pasteEndFor)
		} else if !time.Now().Before(giveUp) {
			return clipboard
		}
		time.Sleep(min(every, pasteEndEvery))
	}
}

// endPaste ends the run's context and gives a paste in flight the time to put the clipboard back.
func (r *runner) endPaste(cancel context.CancelFunc) {
	cancel()
	done := make(chan struct{})
	go func() {
		r.pasteWG.Wait()
		close(done)
	}()
	select {
	case <-done:
	case <-time.After(pasteEndWait):
	}
}

func (r *runner) pasteResult(m PasteResultMsg) {
	m.T = "paste_result"
	_ = r.conn.WriteJSON(m)
}

// signalled reports whether c is closed, without waiting.
func signalled(c <-chan struct{}) bool {
	select {
	case <-c:
		return true
	default:
		return false
	}
}
