// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package helper

// IndicatorSurface is where a helper draws the "operator is watching" indicator. The service's helper
// process draws its own standalone window (ui_windows.go); the quick-support exe has ONE window that is
// both its status window and the indicator, and hands that window to its in-process helper through this
// interface (RunConnWith). The contract is the Backend's: ShowIndicator returns nil only once the
// operator names and the Abort button are really on screen (an error ends the session, fail closed),
// AbortChan delivers a value every time the PC user aborts, and IndicatorLost says when a shown indicator
// cannot be kept.
type IndicatorSurface interface {
	ShowIndicator(operators []IndicatorOperator) error
	HideIndicator()
	AbortChan() <-chan struct{}
	// IndicatorLost delivers why, once, when an indicator that was shown can no longer be kept on screen.
	IndicatorLost() <-chan error
}

// QuickWindow is the ONE window of a quick-support exe. Before an operator connects it names the
// operator being waited for ("Подключение к оператору X…") with a close button; during a session it is
// the indicator (names every connected operator, "Прервать"); after the session it shows the final text.
// Closing it before a session ends the run; a click on the button or [X] during a session is an Abort
// (it reaches the session manager as the helper's `abort`, journaled as client_abort). It carries the
// fail-closed guarantee of the indicator: the helper opens nothing until ShowIndicator succeeded.
// Windows: walk (quickwin_windows.go); elsewhere an in-memory stub (quickwin_other.go).
// Methods are safe for concurrent use.
type QuickWindow interface {
	IndicatorSurface
	// SetText replaces the status line (a final text: a window that was in the session state goes back to
	// the plain state with a close button).
	SetText(text string)
	// Closed is closed when the user closes the window before a session is up (button or [X]) or Close
	// was called.
	Closed() <-chan struct{}
	// Close removes the window (idempotent).
	Close()
}
