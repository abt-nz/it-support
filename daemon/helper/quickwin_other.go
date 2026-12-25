// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build !windows

package helper

import "sync"

// stubQuickWindow is the non-Windows quick window: no UI, the status line is kept in memory (Text) so the
// headless build and tests can read it. It follows the same states as the Windows window: plain (close
// button), session (indicator text, abort button), ended.
type stubQuickWindow struct {
	mu      sync.Mutex
	text    string
	session bool // between ShowIndicator and HideIndicator / a final SetText
	closed  chan struct{}
	once    sync.Once
	abortCh chan struct{}
	lostCh  chan error // the stub never reports a lost indicator itself
}

// NewQuickWindow opens the quick-support window with its first status line.
func NewQuickWindow(text string) (QuickWindow, error) {
	return &stubQuickWindow{text: text, closed: make(chan struct{}), abortCh: make(chan struct{}, 1),
		lostCh: make(chan error, 1)}, nil
}

func (w *stubQuickWindow) SetText(text string) {
	w.mu.Lock()
	w.text = text
	w.session = false
	w.mu.Unlock()
}

// Text is the current status line (stub only; tests reach it through an interface assertion).
func (w *stubQuickWindow) Text() string {
	w.mu.Lock()
	defer w.mu.Unlock()
	return w.text
}

// Click plays the PC user's click on the button or [X] (stub only, for tests): an Abort during a session,
// closing the window otherwise.
func (w *stubQuickWindow) Click() {
	w.mu.Lock()
	session := w.session
	w.mu.Unlock()
	if !session {
		w.once.Do(func() { close(w.closed) })
		return
	}
	select {
	case w.abortCh <- struct{}{}:
	default:
	}
}

func (w *stubQuickWindow) ShowIndicator(ops []IndicatorOperator) error {
	select {
	case <-w.closed:
		return errQuickWindowClosed
	default:
	}
	w.mu.Lock()
	w.text = IndicatorBody(ops)
	w.session = true
	w.mu.Unlock()
	return nil
}

func (w *stubQuickWindow) HideIndicator() {
	w.mu.Lock()
	if w.session {
		w.text = Current().QuickEndedText
		w.session = false
	}
	w.mu.Unlock()
}

func (w *stubQuickWindow) AbortChan() <-chan struct{}  { return w.abortCh }
func (w *stubQuickWindow) IndicatorLost() <-chan error { return w.lostCh }
func (w *stubQuickWindow) Closed() <-chan struct{}     { return w.closed }
func (w *stubQuickWindow) Close()                      { w.once.Do(func() { close(w.closed) }) }
