// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package helper

import (
	"image"
	"time"
)

// Backend is everything that differs between a real Windows desktop and the
// non-Windows stub. runner.go drives it through this interface and does
// every bit of translation that does not need the OS (coordinate mapping,
// keymap, tile diffing, JPEG tile/chunk framing), so that logic stays
// unit-tested without a Windows host.
type Backend interface {
	// Hello returns the process id, the desktop kind ("default" or
	// "winlogon" — the secure-desktop edge case), and the current monitor
	// layout, for the H→S `hello` message.
	Hello() (pid int, desktop string, monitors []Monitor)

	// CurrentMonitors re-enumerates monitors (hot-plug detection). Returning
	// a different list than the last Hello/CurrentMonitors call tells the
	// runner to emit H→S `monitors`.
	CurrentMonitors() ([]Monitor, error)

	// CaptureMonitor returns one full-frame RGBA snapshot of the given
	// monitor index, in that monitor's own physical-pixel size.
	CaptureMonitor(monitor int) (*image.RGBA, error)

	// SendInputEvents applies an already-resolved batch (see
	// ResolveInputEvents) to the desktop. The error holds the syscall.Errno when Windows gave one (callErrno).
	SendInputEvents(evs []ResolvedInputEvent) error

	// GetClipboardText and SetClipboardText: the error wraps errClipboardNotOpen when the clipboard was not opened.
	// A nil error of SetClipboardText means that the text was taken.
	GetClipboardText() (string, error)
	SetClipboardText(text string) error

	// CursorPos returns the current pointer position in virtual-desktop
	// physical pixels, for the H→S `cursor` message the runner relays
	// during an active stream.
	CursorPos() (x, y int, err error)

	// ShowConsentDialog presents the "ask" consent UI. It must call
	// countdown.Grant()/Deny() itself when the operator answers (clicks a
	// button); it must NOT block — the runner calls countdown.Wait with the
	// §A/§E timeout_s and then CloseConsentDialog regardless of outcome. The channel of CloseConsentDialog is
	// closed once no prompt is on the screen (at once when there was none); remote input waits for it.
	ShowConsentDialog(req ConsentRequestMsg, countdown *ConsentCountdown)
	CloseConsentDialog() <-chan struct{}

	// ShowIndicator/HideIndicator control the always-on-top "operator is
	// watching" indicator with its Abort control. As an edge case,
	// the indicator itself cannot be closed — only Abort ends the session.
	// ShowIndicator names every connected operator (up to 3, one line each);
	// called again it re-labels the window. It returns nil only once the indicator window is really
	// visible with the names and the Abort button; an error means it is NOT up, and
	// the runner then ends the session (fail closed).
	ShowIndicator(operators []IndicatorOperator) error
	HideIndicator()

	// AbortChan delivers a value every time the local Abort control is
	// used. The runner relays it as H→S `abort`.
	AbortChan() <-chan struct{}

	// IndicatorLost delivers why, once, when an indicator that was shown can no longer be kept on screen.
	// The runner then ends the session (fail closed).
	IndicatorLost() <-chan error

	// Close releases every backend resource (windows, message-loop thread,
	// dialog). Called once, when Run is returning.
	Close()
}

// ActionShower is a Backend whose indicator has rows for the actions of an AI agent. The rows are optional: neither
// call can fail, and nothing about them is part of what ShowIndicator confirms.
type ActionShower interface {
	// ReserveActions says whether the indicator that the next ShowIndicator shows or re-labels keeps the rows.
	ReserveActions(on bool)
	// ShowActions draws the latest state in the rows. It does not wait for the drawing.
	ShowActions(msg IndicatorActionsMsg)
}

// IndicatorMover is a Backend whose indicator can be asked into another corner. It answers by until at the latest and
// moves nothing after it.
type IndicatorMover interface {
	PlaceIndicator(corner string, waitS int, until time.Time) (result, reason string)
}
