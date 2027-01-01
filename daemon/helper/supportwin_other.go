// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build !windows

package helper

import "sync"

// stubSupport is the non-Windows chat window: no UI. It keeps the state the Windows window would draw, so the
// headless build and the tests can read it.
type stubSupport struct {
	mu       sync.Mutex
	view     ChatView
	notified int
	closed   bool
	title    string // the access notification that is up
	text     string
	events   chan WinEvent
}

func newSupportSurface() (SupportSurface, error) {
	return &stubSupport{events: make(chan WinEvent, 16)}, nil
}

func (s *stubSupport) SetView(v ChatView) {
	s.mu.Lock()
	s.view = v
	s.mu.Unlock()
}

func (s *stubSupport) Notify() {
	s.mu.Lock()
	s.notified++
	s.mu.Unlock()
}

func (s *stubSupport) Announce(build func() (title, text string)) {
	title, text := build()
	if text == "" {
		return
	}
	s.mu.Lock()
	s.title, s.text = title, text
	s.mu.Unlock()
}

func (s *stubSupport) Retract() {
	s.mu.Lock()
	s.title, s.text = "", ""
	s.mu.Unlock()
}

func (s *stubSupport) Events() <-chan WinEvent { return s.events }

func (s *stubSupport) Close() {
	s.mu.Lock()
	s.closed = true
	s.mu.Unlock()
}

// snapshot helpers (tests).
func (s *stubSupport) currentView() ChatView {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.view
}
