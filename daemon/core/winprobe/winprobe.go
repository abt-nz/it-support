// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

// Package winprobe lists the windows a set of processes owns, for the stall report of a background job (PROTOCOL.md
// §A "Background jobs": job_report). A desktop can only be enumerated from inside its own window station, so the probe runs
// in two places: the service (session 0, where a run_as=system job lives) and the helper (the user's console session).
// Both call Probe, which walks every desktop of the CALLING process's window station and keeps only the windows whose
// owning process is in pids.
//
// The Windows code is in walk_windows.go and shot_windows.go and cannot run in the linux CI (they are compiled with
// GOOS=windows go vet/build); everything that decides what is kept (the caps, the text clean-up, the pid filter, the
// blank-frame test) lives in this file and is unit-tested on every platform.
package winprobe

import (
	"context"
	"errors"
	"fmt"
	"image"
	"strings"
	"time"
	"unicode"
	"unicode/utf8"
)

// Limits of one probe (PROTOCOL.md §A job_report).
const (
	MaxWindows  = 20  // top-level windows kept
	MaxControls = 200 // child controls kept, over all windows
	MaxText     = 512 // characters of one title or control text
	MaxName     = 128 // class, station and desktop names
	MaxImage    = 260 // image path
	// MsgTimeout caps one WM_GETTEXT (SMTO_ABORTIFHUNG): a hung window must not hold the probe.
	MsgTimeout = 500 * time.Millisecond
	// Budget is the whole probe's time; the caller puts it on the context.
	Budget = 10 * time.Second
	// MaxShotSide bounds one composed window picture.
	MaxShotSide = 4096
)

// ErrUnsupported is returned where there is no window enumeration (not Windows).
var ErrUnsupported = errors.New("unsupported")

// Control is one child control of a window (class, text, dialog control id).
type Control struct {
	Class string `json:"class"`
	Text  string `json:"text"`
	ID    int    `json:"id"`
}

// Window is one top-level window of a job's process.
type Window struct {
	PID      int       `json:"pid"`
	Station  string    `json:"station"`
	Desktop  string    `json:"desktop"`
	Title    string    `json:"title"`
	Class    string    `json:"class"`
	Rect     [4]int    `json:"rect"` // x, y, w, h in virtual-screen pixels
	Visible  bool      `json:"visible"`
	Controls []Control `json:"controls"`
}

// Desktop is one desktop that was looked at; Error says why it could not be.
type Desktop struct {
	Station   string `json:"station"`
	Desktop   string `json:"desktop"`
	SessionID int    `json:"session_id"`
	Error     string `json:"error,omitempty"`
}

// Result is what one probe saw.
type Result struct {
	Desktops []Desktop `json:"desktops"`
	Windows  []Window  `json:"windows"`
}

// Collector applies the pid filter, the text clean-up and the caps while a platform walker feeds it. It is not safe for
// concurrent use.
type Collector struct {
	pids     map[int]bool
	windows  []Window
	controls int
}

// NewCollector keeps only windows of pids.
func NewCollector(pids []int) *Collector {
	c := &Collector{pids: make(map[int]bool, len(pids))}
	for _, p := range pids {
		c.pids[p] = true
	}
	return c
}

// Wants reports whether a window of pid should be looked at (it is one of the job's and the window cap is not reached).
func (c *Collector) Wants(pid int) bool { return c.pids[pid] && len(c.windows) < MaxWindows }

// Full reports that no further window is kept.
func (c *Collector) Full() bool { return len(c.windows) >= MaxWindows }

// ControlRoom is how many more controls may be added.
func (c *Collector) ControlRoom() int { return MaxControls - c.controls }

// Add keeps a window (its text cleaned and capped) and returns the index of the kept copy, or -1 when over the cap.
func (c *Collector) Add(w Window) int {
	if len(c.windows) >= MaxWindows {
		return -1
	}
	w.Title, w.Class = Clean(w.Title, MaxText), Clean(w.Class, MaxName)
	w.Station, w.Desktop = Clean(w.Station, MaxName), Clean(w.Desktop, MaxName)
	ctl := w.Controls
	w.Controls = []Control{}
	for _, k := range ctl {
		if !c.AddControl(&w, k) {
			break
		}
	}
	c.windows = append(c.windows, w)
	return len(c.windows) - 1
}

// AddControl appends a cleaned control to w within the controls cap; false once the cap is reached.
func (c *Collector) AddControl(w *Window, k Control) bool {
	if c.controls >= MaxControls {
		return false
	}
	k.Class, k.Text = Clean(k.Class, MaxName), Clean(k.Text, MaxText)
	w.Controls = append(w.Controls, k)
	c.controls++
	return true
}

// Windows returns what was kept.
func (c *Collector) Windows() []Window {
	if c.windows == nil {
		return []Window{}
	}
	return c.windows
}

// Set replaces the kept window at index i (a walker that adds controls after Add).
func (c *Collector) Set(i int, w Window) {
	if i >= 0 && i < len(c.windows) {
		c.windows[i] = w
	}
}

// Clean makes a title or control text safe to carry: control characters become spaces, invalid UTF-8 is dropped, the
// result is trimmed and cut to max characters.
func Clean(s string, max int) string {
	if !utf8.ValidString(s) {
		s = strings.ToValidUTF8(s, "")
	}
	s = strings.Map(func(r rune) rune {
		if unicode.IsControl(r) || r == 0xFFFD {
			return ' '
		}
		return r
	}, s)
	s = strings.TrimSpace(s)
	if r := []rune(s); len(r) > max {
		s = strings.TrimSpace(string(r[:max]))
	}
	return s
}

// Visible counts the visible windows.
func Visible(ws []Window) int {
	n := 0
	for _, w := range ws {
		if w.Visible {
			n++
		}
	}
	return n
}

// DesktopNames decides which desktops to walk, from what EnumDesktops gave: names, and err when the call failed. Listed
// names are walked, after a failure too. Access denied with no names (the station of a LocalSystem service does not let it
// list its desktops) falls back to current, the calling thread's desktop, or "Default" when that is unknown; any other
// failure with no names stays an error.
func DesktopNames(names []string, err error, denied bool, current string) ([]string, error) {
	if err == nil || len(names) > 0 {
		return names, nil
	}
	if !denied {
		return nil, err
	}
	if current == "" {
		current = "Default"
	}
	return []string{current}, nil
}

const styleVisible = 0x10000000 // WS_VISIBLE

// TopLevelVisible says whether a top-level window counts as visible: IsWindowVisible (isVisible) says so, or, on a window
// station other than WinSta0 whose desktop window is itself not visible (IsWindowVisible is then false for every window),
// the window's own style has WS_VISIBLE.
func TopLevelVisible(isVisible bool, station string, desktopVisible bool, style uint32) bool {
	if isVisible {
		return true
	}
	return !strings.EqualFold(station, "WinSta0") && !desktopVisible && style&styleVisible != 0
}

// bounded runs fn on a goroutine of its own and stops waiting when ctx ends: a Windows call that blocks cannot be
// cancelled. An abandoned fn keeps its place in slot until it returns, so at most cap(slot) of them (each with its thread)
// exist at any time, however often bounded is called; a later call waits for a place only as long as its own ctx. The
// result travels through the channel only: fn must not write anything its caller reads.
func bounded[T any](ctx context.Context, slot chan struct{}, fn func() (T, error)) (T, error) {
	var zero T
	if err := ctx.Err(); err != nil {
		return zero, err
	}
	select {
	case slot <- struct{}{}:
	case <-ctx.Done():
		return zero, fmt.Errorf("an earlier call has not returned: %w", ctx.Err())
	}
	type result struct {
		v   T
		err error
	}
	done := make(chan result, 1)
	go func() {
		defer func() { <-slot }()
		v, err := fn()
		done <- result{v, err}
	}()
	select {
	case r := <-done:
		return r.v, r.err
	case <-ctx.Done():
		return zero, ctx.Err()
	}
}

// Blank reports an image with no visible content: every pixel one colour (a black frame from a window the system did not
// render). A nil or empty image is blank.
func Blank(img *image.RGBA) bool {
	if img == nil || len(img.Pix) < 4 {
		return true
	}
	r0, g0, b0 := img.Pix[0], img.Pix[1], img.Pix[2]
	for i := 4; i+2 < len(img.Pix); i += 4 {
		if img.Pix[i] != r0 || img.Pix[i+1] != g0 || img.Pix[i+2] != b0 {
			return false
		}
	}
	return true
}

// ShotImage is one composed picture of a desktop's windows.
type ShotImage struct {
	Station, Desktop string
	Img              *image.RGBA
}

// Union returns the bounding box of rects ({x,y,w,h}) clamped to MaxShotSide on each side, and false when there is none.
func Union(rects [][4]int) (x, y, w, h int, ok bool) {
	first := true
	var x1, y1 int
	for _, r := range rects {
		if r[2] <= 0 || r[3] <= 0 {
			continue
		}
		if first {
			x, y, x1, y1, first = r[0], r[1], r[0]+r[2], r[1]+r[3], false
			continue
		}
		x, y = min(x, r[0]), min(y, r[1])
		x1, y1 = max(x1, r[0]+r[2]), max(y1, r[1]+r[3])
	}
	if first {
		return 0, 0, 0, 0, false
	}
	return x, y, min(x1-x, MaxShotSide), min(y1-y, MaxShotSide), true
}

// Sanitize re-applies the caps and the text clean-up to windows that came from another process (the helper's answer).
func Sanitize(ws []Window) []Window {
	c := NewCollector(nil)
	for _, w := range ws {
		if c.Add(w) < 0 {
			break
		}
	}
	return c.Windows()
}
