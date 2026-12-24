// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package helper

// retiredSet holds the windows that are done for good: a window is live until add and never again after it.
// Entries stay, as the windows themselves do (see retire in look_windows.go). The zero value is not usable,
// make it first; it is not safe for concurrent use.
type retiredSet[W comparable] map[W]struct{}

func (s retiredSet[W]) add(w W) { s[w] = struct{}{} }

// retiredLimit is how many retired windows a process keeps before it makes no new window.
const retiredLimit = 200

// full reports whether retiredLimit windows, of whatever kind, were added: no new window may be made then.
func (s retiredSet[W]) full() bool { return len(s) >= retiredLimit }

// live reports whether w was never added.
func (s retiredSet[W]) live(w W) bool {
	_, retired := s[w]
	return !retired
}

// counts reports whether a click, key or close on w may still count as an answer: w is live and its owner has
// not given it up by closing done (a nil done is never closed). The owner closes done before the UI thread
// gets to retiring the window, so done covers that gap.
func (s retiredSet[W]) counts(w W, done <-chan struct{}) bool {
	select {
	case <-done:
		return false
	default:
		return s.live(w)
	}
}
