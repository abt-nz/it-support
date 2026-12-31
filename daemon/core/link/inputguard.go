// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package link

import "slices"

// FeatureInputGuard is the hello feature of "remote input does not act on the PC's own windows" (PROTOCOL.md): input
// may carry viewer:true, and the daemon sends input_refused {session_id, window, by, count} for what it dropped. Every
// build lists it (it is in DefaultFeatures); the welcome does not echo it.
const FeatureInputGuard = "input_guard"

// The words of input_refused: the window that was protected, and whose input it was.
const (
	RefusedWindowPrompt    = "prompt"
	RefusedWindowIndicator = "indicator" // in quick support its one window
	RefusedByViewer        = "viewer"    // input marked viewer
	RefusedByAgent         = "agent"     // input not marked
)

// RefusedCountMax is the largest count of one input_refused.
const RefusedCountMax = 1_000_000

// InputRefusedWindows and InputRefusedBy are the whole vocabulary of input_refused. It is the relay's
// (server/tests/vectors/input_guard_v1.json holds the shared copy). No coordinates, keys or text go on the wire.
var (
	InputRefusedWindows = []string{RefusedWindowPrompt, RefusedWindowIndicator}
	InputRefusedBy      = []string{RefusedByViewer, RefusedByAgent}
)

// ValidInputRefused reports whether the three values of an input_refused are as the lists and the limit say.
func ValidInputRefused(window, by string, count int) bool {
	return slices.Contains(InputRefusedWindows, window) && slices.Contains(InputRefusedBy, by) &&
		count >= 1 && count <= RefusedCountMax
}
