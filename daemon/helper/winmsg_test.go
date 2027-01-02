// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package helper

import (
	"bytes"
	"encoding/binary"
	"errors"
	"io"
	"reflect"
	"strings"
	"testing"
	"time"
)

// The channel between the helper and the process of its windows: messages, limits and the strict decoding.

func TestWindowMessagesRoundTrip(t *testing.T) {
	check := func(limit int, types map[string]func() any, msgs ...any) {
		t.Helper()
		seen := map[reflect.Type]bool{}
		for _, msg := range msgs {
			frame, err := encodeWindowMsg(msg, limit)
			if err != nil {
				t.Fatalf("%T: %v", msg, err)
			}
			got, err := readWindowMsg(bytes.NewReader(frame), limit, types)
			if err != nil {
				t.Fatalf("%T: %v", msg, err)
			}
			if !reflect.DeepEqual(got, msg) {
				t.Fatalf("got %#v, sent %#v", got, msg)
			}
			seen[reflect.TypeOf(msg)] = true
		}
		if len(seen) != len(types) {
			t.Fatalf("%d of %d messages were tried", len(seen), len(types))
		}
	}
	check(maxToWindows, toWindows,
		&winPromptOpen{T: "prompt_open", N: 1, Request: ConsentRequestMsg{T: "consent_request", Operator: "Ann", Mode: "ask",
			Kind: "manual", Purpose: "printer", TimeoutS: 60, Join: true, Connected: []string{"Bo"}}},
		&winPromptClose{T: "prompt_close", N: 2},
		&winIndicatorShow{T: "indicator_show", N: 3, Operators: []IndicatorOperator{{Name: "Ann", Kind: "ai"}}, AIActions: true},
		&IndicatorHideMsg{T: "indicator_hide"},
		&IndicatorActionsMsg{T: "indicator_actions",
			Running: &RunningActions{Count: 1, Who: []string{"Ann"}, Shell: "cmd", RunAs: "user", Note: "n", NoteWho: "Ann"},
			Past:    []PastAction{{Code: "file_get", At: 5, Count: 2, Who: "Ann", File: "a.txt"}}},
		&winIndicatorPlace{T: "indicator_place", N: 4, Corner: "top_left", WaitS: 3, Expires: 1_900_000_000_000},
		&winPing{T: "ping", N: 4294967295},
	)
	check(maxFromWindows, fromWindows,
		&winReady{T: "ready", Error: "no hooks"},
		&winPromptShown{T: "prompt_shown", N: 1, Window: 65538},
		&winPromptAnswer{T: "prompt_answer", N: 1, Allow: true},
		&winPromptClosed{T: "prompt_closed", N: 1},
		&winIndicatorShown{T: "indicator_shown", N: 2, Window: 7, Error: "x"},
		&winIndicatorLost{T: "indicator_lost", N: 2, Error: "gone"},
		&winAbort{T: "abort", N: 2},
		&winPlaceResult{T: "place_result", N: 3, Result: "refused", Reason: "too_soon"},
		&winRefused{T: "refused", Window: "prompt", By: "viewer", Count: 3},
		&winPong{T: "pong", N: 4, Held: true},
		&winBeat{T: "beat", N: 4},
	)
}

// wmFrame is a frame with this marker and body.
func wmFrame(marker byte, body string) []byte {
	b := binary.BigEndian.AppendUint32(nil, uint32(1+len(body)))
	return append(append(b, marker), body...)
}

func TestWindowMessagesAreStrict(t *testing.T) {
	refused := func(name string, frame []byte, types map[string]func() any) {
		t.Helper()
		msg, err := readWindowMsg(bytes.NewReader(frame), maxFromWindows, types)
		var bad frameError
		if !errors.As(err, &bad) {
			t.Errorf("%s: %#v, %v", name, msg, err)
		}
	}
	for name, body := range map[string]string{
		"unknown type":          `{"t":"nope"}`,
		"type of the other way": `{"t":"ping","n":1}`,
		"no type":               `{"n":1}`,
		"type that is no text":  `{"t":1}`,
		"unknown field":         `{"t":"pong","n":1,"held":false,"x":1}`,
		"field in another case": `{"t":"pong","N":1,"held":false}`,
		"text for a number":     `{"t":"pong","n":"1","held":false}`,
		"negative number":       `{"t":"pong","n":-1,"held":false}`,
		"number too large":      `{"t":"pong","n":4294967296,"held":false}`,
		"fraction":              `{"t":"pong","n":1.5,"held":false}`,
		"number for a bool":     `{"t":"prompt_answer","n":1,"allow":1}`,
		"null":                  `{"t":"pong","n":null,"held":false}`,
		"second value":          `{"t":"pong","n":1,"held":false}{}`,
		"text behind it":        `{"t":"pong","n":1,"held":false} x`,
		"array":                 `[]`,
		"null object":           `null`,
		"nothing":               ``,
	} {
		refused(name, wmFrame(frameKindJSON, body), fromWindows)
	}
	refused("unknown field inside", wmFrame(frameKindJSON,
		`{"t":"prompt_open","n":1,"request":{"operator":"a","x":1}}`), toWindows)
	refused("tile", wmFrame(frameKindTile, "x"), fromWindows)
	refused("chunk", wmFrame(frameKindChunk, "x"), fromWindows)
	refused("unknown marker", wmFrame(0x07, "x"), fromWindows)
	refused("length 0", []byte{0, 0, 0, 0}, fromWindows)

	// a frame over the limit: its body is not read
	r := bytes.NewReader(append(binary.BigEndian.AppendUint32(nil, maxFromWindows+1), "ab"...))
	_, err := readWindowMsg(r, maxFromWindows, fromWindows)
	var bad frameError
	if !errors.As(err, &bad) || r.Len() != 2 {
		t.Errorf("over the limit: %v, %d bytes left", err, r.Len())
	}
	// the reader's own errors are not a broken rule
	whole := wmFrame(frameKindJSON, `{"t":"beat","n":1}`)
	for name, c := range map[string]struct {
		frame []byte
		want  error
	}{"end": {nil, io.EOF}, "cut": {whole[:len(whole)-3], io.ErrUnexpectedEOF}} {
		if _, err := readWindowMsg(bytes.NewReader(c.frame), maxFromWindows, fromWindows); !errors.Is(err, c.want) ||
			errors.As(err, &bad) {
			t.Errorf("%s: %v", name, err)
		}
	}
	// and what is over the limit is not sent either
	if _, err := encodeWindowMsg(winReady{T: "ready", Error: strings.Repeat("a", maxFromWindows)}, maxFromWindows); err == nil {
		t.Error("a frame over the limit was encoded")
	}
}

func TestWindowMessageRate(t *testing.T) {
	b := newTokenBucket(windowFrameRate, windowFrameBurst)
	now := time.Unix(1000, 0)
	take := func(at time.Time) (n int) {
		for b.take(at) {
			n++
		}
		return n
	}
	if n := take(now); n != 200 {
		t.Fatalf("burst %d", n)
	}
	if n := take(now.Add(time.Second)); n != 50 {
		t.Fatalf("after a second %d", n)
	}
	if n := take(now.Add(time.Hour)); n != 200 {
		t.Fatalf("after an hour %d", n)
	}
}

func TestWindowErrorTextIsCleaned(t *testing.T) {
	if got := cleanWindowError("a\nb\tй\x7f"); got != "a?b???" {
		t.Errorf("%q", got)
	}
	if got := cleanWindowError(strings.Repeat("é", 500)); got != strings.Repeat("?", 200) {
		t.Errorf("%d bytes: %q", len(got), got)
	}
	if got := cleanWindowError("win32 error 5"); got != "win32 error 5" {
		t.Errorf("%q", got)
	}
}
