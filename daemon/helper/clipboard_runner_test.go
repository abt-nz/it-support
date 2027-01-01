// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build !windows

package helper

import (
	"context"
	"errors"
	"fmt"
	"reflect"
	"strings"
	"sync"
	"testing"
	"time"
	"unicode/utf16"

	"github.com/abt-nz/it-support/daemon/core/link"
)

// The helper's answers to clip_set and clip_get (PROTOCOL.md, the service and the helper): one answer for every
// request, with its req, and a word when it was not carried out. The real clipboard is in clipboard_windows_test.go.

// clipBackend is the platform's backend with a clipboard of the test's own.
type clipBackend struct {
	Backend
	mu             sync.Mutex
	text           string
	setErr, getErr error
	calls          int
}

func (b *clipBackend) GetClipboardText() (string, error) {
	b.mu.Lock()
	defer b.mu.Unlock()
	b.calls++
	if b.getErr != nil {
		return "", b.getErr
	}
	return b.text, nil
}

func (b *clipBackend) SetClipboardText(text string) error {
	b.mu.Lock()
	defer b.mu.Unlock()
	b.calls++
	if b.setErr != nil {
		return b.setErr
	}
	b.text = text
	return nil
}

func (b *clipBackend) used() int {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.calls
}

// clipRun is a runner that is given its messages directly; frames are what it sends.
type clipRun struct {
	t      *testing.T
	r      *runner
	b      *clipBackend
	frames <-chan map[string]any
}

func newClipRun(t *testing.T, shown bool) *clipRun {
	t.Helper()
	b := &clipBackend{Backend: newBackend(), text: "from-pc"}
	r, peer, _, _ := newTestRunner(t, b)
	r.indicatorUp.Store(shown)
	return &clipRun{t: t, r: r, b: b, frames: readFrames(peer, 32)}
}

func (c *clipRun) send(payload string) { c.r.dispatch(context.Background(), []byte(payload)) }

// want wants the next message to be exactly this one.
func (c *clipRun) want(want map[string]any) {
	c.t.Helper()
	if got := nextFrame(c.t, c.frames); !reflect.DeepEqual(got, want) {
		c.t.Errorf("the helper sends %v, want %v", got, want)
	}
}

// nothingMore sends one more request, which is refused: a second answer to an earlier one would stand before its answer.
func (c *clipRun) nothingMore() {
	c.t.Helper()
	c.send(`{"t":"clip_set","req":"end","text":5}`)
	c.want(setResult("end", link.ClipNotDone))
	select {
	case m := <-c.frames:
		c.t.Errorf("one more message: %v", m)
	case <-time.After(100 * time.Millisecond):
	}
}

func setResult(req, word string) map[string]any {
	m := map[string]any{"t": "clip_set_result", "req": req}
	if word != "" {
		m["error"] = word
	}
	return m
}

func clipAnswerOf(req, text, word string) map[string]any {
	m := map[string]any{"t": "clip", "req": req, "text": text}
	if word != "" {
		m["error"] = word
	}
	return m
}

func TestClipIsRefusedWithoutTheIndicator(t *testing.T) {
	c := newClipRun(t, false)
	c.send(`{"t":"clip_set","req":"s1","text":"invented"}`)
	c.want(setResult("s1", link.ClipNotDone))
	c.send(`{"t":"clip_get","req":"g1"}`)
	c.want(clipAnswerOf("g1", "", link.ClipNotDone))
	c.nothingMore()
	if n := c.b.used(); n != 0 {
		t.Errorf("the clipboard was used %d times", n)
	}
}

func TestClipThatCannotBeParsedIsRefused(t *testing.T) {
	c := newClipRun(t, true)
	c.send(`{"t":"clip_set","req":"r1","text":5}`)
	c.want(setResult("r1", link.ClipNotDone))
	c.send(`{"t":"clip_get","req":5}`)
	c.want(clipAnswerOf("", "", link.ClipNotDone))
	c.nothingMore()
	if n := c.b.used(); n != 0 {
		t.Errorf("the clipboard was used %d times", n)
	}
}

func TestClipIsRefusedByAStoppedWorker(t *testing.T) {
	c := newClipRun(t, true)
	c.r.desk = newDeskWorker(nil, "default", func(string) {}, 0)
	c.r.desk.Stop()
	<-c.r.desk.dead
	c.send(`{"t":"clip_set","req":"s1","text":"invented"}`)
	c.want(setResult("s1", link.ClipNotDone))
	c.send(`{"t":"clip_get","req":"g1"}`)
	c.want(clipAnswerOf("g1", "", link.ClipNotDone))
	c.nothingMore()
	if n := c.b.used(); n != 0 {
		t.Errorf("the clipboard was used %d times", n)
	}
}

func TestClipErrorsHaveTheirWords(t *testing.T) {
	for _, tc := range []struct {
		name string
		err  error
		word string
	}{
		{"not opened", errClipboardNotOpen, link.PasteClipboardBusy},
		{"not opened, wrapped", fmt.Errorf("get: %w", errClipboardNotOpen), link.PasteClipboardBusy},
		{"another refusal", errors.New("refused"), link.PasteClipboardFailed},
	} {
		t.Run(tc.name, func(t *testing.T) {
			c := newClipRun(t, true)
			c.b.setErr, c.b.getErr = tc.err, tc.err
			c.send(`{"t":"clip_set","req":"s1","text":"invented"}`)
			c.want(setResult("s1", tc.word))
			c.send(`{"t":"clip_get","req":"g1"}`)
			c.want(clipAnswerOf("g1", "", tc.word)) // never an empty text as if there were none
			c.nothingMore()
		})
	}
}

func TestClipAnswersCarryTheRequestId(t *testing.T) {
	c := newClipRun(t, true)
	c.send(`{"t":"clip_set","req":"s1","text":"invented"}`)
	c.want(setResult("s1", ""))
	c.send(`{"t":"clip_get","req":"g1"}`)
	c.want(clipAnswerOf("g1", "invented", ""))
	c.send(`{"t":"clip_get"}`)
	c.want(clipAnswerOf("", "invented", ""))
	c.nothingMore()
}

func TestClipText(t *testing.T) {
	units := func(s string) []uint16 { return utf16.Encode([]rune(s)) }
	full := strings.Repeat("a", MaxClipBytes)
	for _, tc := range []struct {
		name string
		in   []uint16
		want string
	}{
		{"nothing", nil, ""},
		{"empty", units("\x00"), ""},
		{"no NUL", units("abc \u0436 \U0001D11E"), "abc \u0436 \U0001D11E"},
		{"NUL inside", units("ab\x00cd\x00"), "ab"},
		{"1 MiB with its NUL", units(full + "\x00"), full},
		{"1 MiB without a NUL", units(full), full},
	} {
		if got := clipText(tc.in); got != tc.want {
			t.Errorf("%s: %d bytes, want %d", tc.name, len(got), len(tc.want))
		}
	}
	// a longer text is cut, but stays over the limit so that it is answered too_large
	if n := len(clipText(units(full + strings.Repeat("a", 100)))); n <= MaxClipBytes || n > MaxClipBytes+1 {
		t.Errorf("a longer text gives %d bytes, want %d", n, MaxClipBytes+1)
	}
}

func TestClipGetTellsExactlyOneMiBFromMore(t *testing.T) {
	c := newClipRun(t, true)
	full := strings.Repeat("a", MaxClipBytes)
	c.b.text = full
	c.send(`{"t":"clip_get","req":"g1"}`)
	if m := nextFrame(t, c.frames); m["req"] != "g1" || m["error"] != nil || m["text"] != full {
		t.Errorf("exactly 1 MiB: req %v, error %v", m["req"], m["error"])
	}
	c.b.mu.Lock()
	c.b.text = full + "a"
	c.b.mu.Unlock()
	c.send(`{"t":"clip_get","req":"g2"}`)
	c.want(clipAnswerOf("g2", "", "too_large"))
}
