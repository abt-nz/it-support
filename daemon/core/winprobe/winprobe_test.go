// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package winprobe

import (
	"image"
	"strings"
	"testing"
)

func TestCollectorFiltersPidsAndCapsWindows(t *testing.T) {
	c := NewCollector([]int{10, 11})
	if c.Wants(99) || !c.Wants(10) {
		t.Fatal("pid filter")
	}
	for i := 0; i < MaxWindows+5; i++ {
		c.Add(Window{PID: 10, Title: "w"})
	}
	if n := len(c.Windows()); n != MaxWindows {
		t.Fatalf("%d windows kept", n)
	}
	if !c.Full() || c.Wants(10) {
		t.Fatal("a full collector wants nothing more")
	}
	if c.Add(Window{PID: 10}) != -1 {
		t.Fatal("Add over the cap")
	}
}

func TestCollectorCapsControlsOverAllWindows(t *testing.T) {
	c := NewCollector([]int{1})
	mk := func(n int) []Control {
		out := make([]Control, n)
		for i := range out {
			out[i] = Control{Class: "Button", Text: "ok", ID: i}
		}
		return out
	}
	c.Add(Window{PID: 1, Controls: mk(150)})
	if c.ControlRoom() != 50 {
		t.Fatalf("room = %d", c.ControlRoom())
	}
	c.Add(Window{PID: 1, Controls: mk(150)})
	ws := c.Windows()
	if len(ws[0].Controls) != 150 || len(ws[1].Controls) != 50 || c.ControlRoom() != 0 {
		t.Fatalf("controls %d/%d room %d", len(ws[0].Controls), len(ws[1].Controls), c.ControlRoom())
	}
	var w Window
	if c.AddControl(&w, Control{Text: "x"}) {
		t.Fatal("control over the cap")
	}
}

func TestCleanTextCapsAndStripsControls(t *testing.T) {
	long := strings.Repeat("я", 600)
	if got := Clean(long, MaxText); len([]rune(got)) != MaxText {
		t.Fatalf("len = %d", len([]rune(got)))
	}
	if got := Clean("a\x00b\r\nc\x1b[31m\xff", 100); got != "a b  c [31m" {
		t.Fatalf("%q", got)
	}
	if Clean("   ", 10) != "" {
		t.Fatal("blank")
	}
	c := NewCollector([]int{1})
	c.Add(Window{PID: 1, Title: strings.Repeat("t", 900), Class: strings.Repeat("c", 300), Controls: []Control{{Class: "Static", Text: "line1\nline2"}}})
	w := c.Windows()[0]
	if len(w.Title) != MaxText || len(w.Class) != MaxName || w.Controls[0].Text != "line1 line2" {
		t.Fatalf("%d %d %q", len(w.Title), len(w.Class), w.Controls[0].Text)
	}
}

func TestSanitizeReappliesCaps(t *testing.T) {
	var in []Window
	for i := 0; i < 30; i++ {
		in = append(in, Window{PID: i, Title: "a\x00b", Visible: true})
	}
	out := Sanitize(in)
	if len(out) != MaxWindows || out[0].Title != "a b" || Visible(out) != MaxWindows {
		t.Fatalf("%d %q", len(out), out[0].Title)
	}
	if got := Sanitize(nil); got == nil || len(got) != 0 {
		t.Fatal("nil in must give an empty, non-nil list (it is JSON)")
	}
}

func TestBlankDetection(t *testing.T) {
	if !Blank(nil) || !Blank(image.NewRGBA(image.Rect(0, 0, 0, 0))) {
		t.Fatal("nil/empty")
	}
	img := image.NewRGBA(image.Rect(0, 0, 4, 4))
	if !Blank(img) {
		t.Fatal("all-black is blank")
	}
	img.Pix[4*5] = 200
	if Blank(img) {
		t.Fatal("one lit pixel is content")
	}
}

func TestUnionBoundsAndClamp(t *testing.T) {
	x, y, w, h, ok := Union([][4]int{{100, 50, 200, 100}, {-20, 10, 50, 50}, {0, 0, 0, 0}})
	if !ok || x != -20 || y != 10 || w != 320 || h != 140 {
		t.Fatalf("%d %d %d %d %v", x, y, w, h, ok)
	}
	if _, _, _, _, ok := Union([][4]int{{1, 1, 0, 5}}); ok {
		t.Fatal("empty rects")
	}
	_, _, w, h, _ = Union([][4]int{{0, 0, 10000, 9000}})
	if w != MaxShotSide || h != MaxShotSide {
		t.Fatalf("not clamped: %d %d", w, h)
	}
}

func TestProbeUnsupportedOffWindows(t *testing.T) {
	if Supported {
		t.Skip("windows")
	}
	if _, err := Probe(nil, []int{1}); err != ErrUnsupported {
		t.Fatal(err)
	}
}
