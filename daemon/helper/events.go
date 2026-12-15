// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package helper

// InputEvent is one element of §A/§E `input {ev:[...]}`. Only the fields the
// event kind needs are populated; the rest are left at their zero value.
type InputEvent struct {
	K    string `json:"k"`              // "move" | "down" | "up" | "wheel" | "key" | "text"
	X    int    `json:"x,omitempty"`    // move: physical pixel, monitor-local
	Y    int    `json:"y,omitempty"`    // move: physical pixel, monitor-local
	B    string `json:"b,omitempty"`    // down/up: "left" | "right" | "middle"
	Dy   int    `json:"dy,omitempty"`   // wheel: pixels, positive = scroll down
	Code string `json:"code,omitempty"` // key: DOM KeyboardEvent.code
	Down bool   `json:"down,omitempty"` // key
	S    string `json:"s,omitempty"`    // text
}
