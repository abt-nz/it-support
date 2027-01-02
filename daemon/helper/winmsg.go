// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package helper

import (
	"bytes"
	"encoding/json"
	"io"
	"reflect"
	"strings"
	"time"
)

// The channel between the helper and a process that shows its windows: frames as on the helper's pipe (protocol.go),
// JSON only, with limits of their own. Each end takes the other for an untrusted peer and decodes strictly. Every
// prompt, show of the indicator, request for a corner and ping has a number n: the helper counts from 1 and gives
// none twice.

const (
	maxToWindows   = 64 << 10 // bytes of one frame from the helper
	maxFromWindows = 4 << 10  // and of one to it

	windowFrameRate  = 50 // frames per second the helper takes from the window process
	windowFrameBurst = 200

	windowQueue    = 64  // frames that may wait to be written, each way
	windowErrorMax = 200 // bytes of an error text
)

// Helper to window process. indicator_hide and indicator_actions are IndicatorHideMsg and IndicatorActionsMsg.

type winPromptOpen struct {
	T       string            `json:"t"` // "prompt_open"
	N       uint32            `json:"n"`
	Request ConsentRequestMsg `json:"request"` // its timeout is for the countdown that is drawn, no more
}

type winPromptClose struct {
	T string `json:"t"` // "prompt_close"
	N uint32 `json:"n"`
}

type winIndicatorShow struct {
	T         string              `json:"t"` // "indicator_show"
	N         uint32              `json:"n"`
	Operators []IndicatorOperator `json:"operators,omitempty"`
	AIActions bool                `json:"ai_actions,omitempty"`
}

// winIndicatorPlace is IndicatorPlaceMsg with a number in place of its req.
type winIndicatorPlace struct {
	T       string `json:"t"` // "indicator_place"
	N       uint32 `json:"n"`
	Corner  string `json:"corner"`
	WaitS   int    `json:"wait_s,omitempty"`
	Expires int64  `json:"expires"`
}

type winPing struct {
	T string `json:"t"` // "ping"
	N uint32 `json:"n"`
}

// Window process to helper.

// winReady is the first frame, sent once. An Error says that no window can be shown.
type winReady struct {
	T     string `json:"t"` // "ready"
	Error string `json:"error,omitempty"`
}

type winPromptShown struct {
	T      string `json:"t"` // "prompt_shown"
	N      uint32 `json:"n"`
	Window uint32 `json:"window"` // its handle
}

type winPromptAnswer struct {
	T     string `json:"t"` // "prompt_answer"
	N     uint32 `json:"n"`
	Allow bool   `json:"allow"`
}

type winPromptClosed struct {
	T string `json:"t"` // "prompt_closed"
	N uint32 `json:"n"`
}

// winIndicatorShown answers indicator_show: a window, or why there is none.
type winIndicatorShown struct {
	T      string `json:"t"` // "indicator_shown"
	N      uint32 `json:"n"`
	Window uint32 `json:"window"`
	Error  string `json:"error,omitempty"`
}

type winIndicatorLost struct {
	T     string `json:"t"` // "indicator_lost"
	N     uint32 `json:"n"` // of the last show
	Error string `json:"error"`
}

type winAbort struct {
	T string `json:"t"` // "abort"
	N uint32 `json:"n"` // of the last show
}

type winPlaceResult struct {
	T      string `json:"t"` // "place_result"
	N      uint32 `json:"n"`
	Result string `json:"result"`
	Reason string `json:"reason,omitempty"`
}

// winRefused is InputRefusedMsg as the window process counted it.
type winRefused struct {
	T      string `json:"t"` // "refused"
	Window string `json:"window"`
	By     string `json:"by"`
	Count  int    `json:"count"`
}

// winPong is the answer of the reader of the window process to a ping. Held: the person holds a window.
type winPong struct {
	T    string `json:"t"` // "pong"
	N    uint32 `json:"n"`
	Held bool   `json:"held"`
}

// winBeat is the answer of the window thread. N is that of the ping that asked for it.
type winBeat struct {
	T string `json:"t"` // "beat"
	N uint32 `json:"n"`
}

// toWindows and fromWindows make an empty message for each t of a direction.
var (
	toWindows = map[string]func() any{
		"prompt_open":       func() any { return new(winPromptOpen) },
		"prompt_close":      func() any { return new(winPromptClose) },
		"indicator_show":    func() any { return new(winIndicatorShow) },
		"indicator_hide":    func() any { return new(IndicatorHideMsg) },
		"indicator_actions": func() any { return new(IndicatorActionsMsg) },
		"indicator_place":   func() any { return new(winIndicatorPlace) },
		"ping":              func() any { return new(winPing) },
	}
	fromWindows = map[string]func() any{
		"ready":           func() any { return new(winReady) },
		"prompt_shown":    func() any { return new(winPromptShown) },
		"prompt_answer":   func() any { return new(winPromptAnswer) },
		"prompt_closed":   func() any { return new(winPromptClosed) },
		"indicator_shown": func() any { return new(winIndicatorShown) },
		"indicator_lost":  func() any { return new(winIndicatorLost) },
		"abort":           func() any { return new(winAbort) },
		"place_result":    func() any { return new(winPlaceResult) },
		"refused":         func() any { return new(winRefused) },
		"pong":            func() any { return new(winPong) },
		"beat":            func() any { return new(winBeat) },
	}
)

// encodeWindowMsg is the whole frame of msg, its length included. It fails for a frame over limit.
func encodeWindowMsg(msg any, limit int) ([]byte, error) {
	var b bytes.Buffer
	if err := WriteJSON(&b, msg); err != nil {
		return nil, err
	}
	if b.Len()-4 > limit {
		return nil, frameError("helper: window message: too large to send")
	}
	return b.Bytes(), nil
}

// readWindowMsg reads one message of the direction that types stands for, as a pointer to its struct. A frameError
// says that the peer broke the rules; any other error is the reader's.
func readWindowMsg(r io.Reader, limit int, types map[string]func() any) (any, error) {
	kind, payload, err := readFrameMax(r, limit)
	if err != nil {
		return nil, err
	}
	if kind != frameKindJSON {
		return nil, frameError("helper: window message: a binary frame")
	}
	return decodeWindowMsg(payload, types)
}

// decodeWindowMsg takes one JSON object with a known t, with only the fields of its message, each of its type, and
// nothing behind it.
func decodeWindowMsg(payload []byte, types map[string]func() any) (any, error) {
	var fields map[string]json.RawMessage
	// Unmarshal takes one value and nothing after it.
	if json.Unmarshal(payload, &fields) != nil {
		return nil, frameError("helper: window message: not one JSON object")
	}
	var t string
	if json.Unmarshal(fields["t"], &t) != nil {
		return nil, frameError("helper: window message: no type")
	}
	empty, ok := types[t]
	if !ok {
		return nil, frameError("helper: window message: unknown type")
	}
	msg := empty()
	// encoding/json takes a key in any case, and null for any type: both are refused here.
	for key, value := range fields {
		if !hasJSONName(reflect.TypeOf(msg).Elem(), key) || string(value) == "null" {
			return nil, frameError("helper: window message: " + t + ": a field it does not have")
		}
	}
	dec := json.NewDecoder(bytes.NewReader(payload))
	dec.DisallowUnknownFields() // also inside the nested values
	if dec.Decode(msg) != nil {
		return nil, frameError("helper: window message: " + t + ": a wrong value")
	}
	return msg, nil
}

// hasJSONName reports whether a field of the struct type t is written as name.
func hasJSONName(t reflect.Type, name string) bool {
	for i := range t.NumField() {
		if tag, _, _ := strings.Cut(t.Field(i).Tag.Get("json"), ","); tag == name {
			return true
		}
	}
	return false
}

// tokenBucket allows rate events per second and burst of them at once. The zero time of last means full.
type tokenBucket struct {
	rate, burst, tokens float64
	last                time.Time
}

func newTokenBucket(rate, burst int) tokenBucket {
	return tokenBucket{rate: float64(rate), burst: float64(burst)}
}

// take reports whether one more event may happen at now.
func (b *tokenBucket) take(now time.Time) bool {
	if b.last.IsZero() {
		b.tokens = b.burst
	} else {
		b.tokens = min(b.burst, b.tokens+now.Sub(b.last).Seconds()*b.rate)
	}
	b.last = now
	if b.tokens < 1 {
		return false
	}
	b.tokens--
	return true
}

// cleanWindowError is s as an error text of the channel: printable ASCII, at most windowErrorMax bytes.
func cleanWindowError(s string) string {
	s = strings.Map(func(r rune) rune {
		if r < ' ' || r > '~' {
			return '?'
		}
		return r
	}, s)
	return s[:min(len(s), windowErrorMax)]
}
