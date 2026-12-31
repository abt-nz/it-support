// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build windows

package helper

import (
	"image"
	"os"
	"time"
)

// windowsBackend is the real Backend: GDI capture, SendInput, the system
// clipboard, and the walk consent dialog / indicator (ui_windows.go).
type windowsBackend struct {
	ui        *uiThread
	uiErr     error
	indicator *indicatorWindow
	consent   *consentDialog
}

func newBackend() Backend {
	b := &windowsBackend{
		indicator: newIndicatorWindow(),
		consent:   newConsentDialog(),
	}
	b.ui, b.uiErr = guardedUIThread()
	return b
}

// newQuickBackend is the quick exe's in-process backend: the consent prompt keeps its original layout.
func newQuickBackend() Backend {
	b := &windowsBackend{
		indicator: newIndicatorWindow(),
		consent:   newQuickConsentDialog(),
	}
	b.ui, b.uiErr = guardedUIThread()
	return b
}

func (b *windowsBackend) Hello() (pid int, desktop string, monitors []Monitor) {
	mons, err := enumMonitors()
	if err != nil {
		mons = nil // the caller still gets pid/desktop; an empty list is visible in the hello itself
	}
	return os.Getpid(), currentDesktopName(), mons
}

func (b *windowsBackend) CurrentMonitors() ([]Monitor, error) {
	return enumMonitors()
}

func (b *windowsBackend) CaptureMonitor(monitor int) (*image.RGBA, error) {
	mons, err := enumMonitors()
	if err != nil {
		return nil, err
	}
	for _, m := range mons {
		if m.I == monitor {
			return captureMonitor(m)
		}
	}
	return nil, &ScreenError{Code: "monitors", Step: "missing"}
}

// AttachInputDesktop makes windowsBackend a DesktopFollower: the runner's desktop worker calls it on its own
// locked thread before every capture / input / cursor / clipboard job.
func (b *windowsBackend) AttachInputDesktop() (string, error) { return attachInputDesktopKind() }

func (b *windowsBackend) SendInputEvents(evs []ResolvedInputEvent) error {
	return sendInputEventsWindows(evs)
}

func (b *windowsBackend) GetClipboardText() (string, error)  { return clipboardGetText() }
func (b *windowsBackend) SetClipboardText(text string) error { return clipboardSetText(text) }
func (b *windowsBackend) CursorPos() (int, int, error)       { return getCursorPos() }

// BeginPaste makes windowsBackend a Paster (paste_windows.go).
func (b *windowsBackend) BeginPaste(text []uint16, until time.Time, send func(chord func() error) (bool, error)) (PasteRun, string) {
	return beginPasteWindows(text, until, send)
}

func (b *windowsBackend) ShowConsentDialog(req ConsentRequestMsg, countdown *ConsentCountdown) {
	if b.uiErr != nil {
		countdown.Deny() // no UI thread: fail closed, never silently granted
		return
	}
	b.consent.show(b.ui, req, countdown)
}

func (b *windowsBackend) CloseConsentDialog() <-chan struct{} {
	if b.uiErr != nil {
		return noPrompt // none was made
	}
	return b.consent.close(b.ui)
}

func (b *windowsBackend) ShowIndicator(operators []IndicatorOperator) error {
	if b.uiErr != nil {
		return b.uiErr // no UI thread: the indicator cannot be shown, the runner ends the session
	}
	return b.indicator.show(b.ui, operators)
}

func (b *windowsBackend) ReserveActions(on bool) { b.indicator.reserveActions(on) }

func (b *windowsBackend) ShowActions(msg IndicatorActionsMsg) {
	if b.uiErr != nil {
		return
	}
	b.indicator.showActions(msg)
}

// PlaceIndicator makes windowsBackend an IndicatorMover.
func (b *windowsBackend) PlaceIndicator(corner string, waitS int, until time.Time) (result, reason string) {
	if b.uiErr != nil {
		return "busy", ""
	}
	return b.indicator.place(corner, waitS, until)
}

func (b *windowsBackend) HideIndicator() {
	if b.uiErr != nil {
		return
	}
	b.indicator.hide(b.ui)
}

func (b *windowsBackend) AbortChan() <-chan struct{} { return b.indicator.abortCh }

func (b *windowsBackend) IndicatorLost() <-chan error { return b.indicator.lostCh }

func (b *windowsBackend) Close() {
	if b.uiErr != nil {
		return
	}
	b.indicator.hide(b.ui)
	b.consent.close(b.ui)
}
