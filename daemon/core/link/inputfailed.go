// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package link

import (
	"encoding/json"
	"slices"
)

// FeatureInputFailed is the hello feature of "input that Windows does not take is reported" (PROTOCOL.md): the daemon
// sends input_failed {session_id, kind, by, count, errno}. Every build lists it (it is in DefaultFeatures); the welcome
// does not echo it.
const FeatureInputFailed = "input_failed"

// The kinds of input_failed: what the first event that was not entered was.
const (
	InputFailedText   = "text"
	InputFailedKey    = "key"
	InputFailedButton = "button"
	InputFailedWheel  = "wheel"
	InputFailedMove   = "move"
)

// InputFailedKinds is the whole list of kinds. It is the relay's (server/tests/vectors/input_failed_v1.json holds the
// shared copy). by is InputRefusedBy and the largest count is RefusedCountMax.
var InputFailedKinds = []string{InputFailedText, InputFailedKey, InputFailedButton, InputFailedWheel, InputFailedMove}

// InputFailed is the checked content of one input_failed. Count 0 says that only a move or a release was not taken;
// Errno 0 says that Windows gave no error number.
type InputFailed struct {
	Kind, By string
	Count    int
	Errno    uint32
}

// ParseInputFailed reads an input_failed; ok is false when a value is missing or outside the lists and limits. Count
// and Errno may be 0, so a missing or null number must not pass as one.
func ParseInputFailed(raw []byte) (InputFailed, bool) {
	var e struct {
		Kind  string  `json:"kind"`
		By    string  `json:"by"`
		Count *int    `json:"count"` // anything but a whole number fails to decode
		Errno *uint32 `json:"errno"` // and here anything outside 0..4294967295 too
	}
	if json.Unmarshal(raw, &e) != nil || !slices.Contains(InputFailedKinds, e.Kind) ||
		!slices.Contains(InputRefusedBy, e.By) || e.Count == nil || e.Errno == nil ||
		*e.Count < 0 || *e.Count > RefusedCountMax {
		return InputFailed{}, false
	}
	return InputFailed{Kind: e.Kind, By: e.By, Count: *e.Count, Errno: *e.Errno}, true
}
