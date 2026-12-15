// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package winprobe

import (
	"fmt"
	"image"
	"image/color"
	"strings"
	"testing"
)

// WP-D independent spec tests for the platform-independent part of the window probe (plan: caps 20 windows, 200 controls,
// 512 chars; pid filter; text clean-up).

func specWin(pid int, title string, nctl int) Window {
	w := Window{PID: pid, Station: "WinSta0", Desktop: "Default", Title: title, Class: "#32770", Rect: [4]int{1, 2, 3, 4}, Visible: true}
	for i := 0; i < nctl; i++ {
		w.Controls = append(w.Controls, Control{Class: "Button", Text: fmt.Sprintf("b%d", i), ID: i})
	}
	return w
}

func TestSpecCapsConstants(t *testing.T) {
	if MaxWindows != 20 || MaxControls != 200 || MaxText != 512 {
		t.Fatalf("%d %d %d", MaxWindows, MaxControls, MaxText)
	}
	if MsgTimeout.Milliseconds() != 500 || Budget.Seconds() != 10 {
		t.Fatalf("%v %v", MsgTimeout, Budget)
	}
}

func TestSpecCollectorFiltersByPID(t *testing.T) {
	c := NewCollector([]int{10, 11})
	if !c.Wants(10) || !c.Wants(11) || c.Wants(12) {
		t.Fatal("pid filter")
	}
	c = NewCollector(nil)
	if c.Wants(1) {
		t.Fatal("empty pid set wants a window")
	}
}

func TestSpecCollectorWindowCap(t *testing.T) {
	c := NewCollector([]int{1})
	for i := 0; i < 30; i++ {
		idx := c.Add(specWin(1, fmt.Sprintf("w%d", i), 0))
		if i < MaxWindows && idx != i {
			t.Fatalf("add %d -> %d", i, idx)
		}
		if i >= MaxWindows && idx != -1 {
			t.Fatalf("over cap add %d -> %d", i, idx)
		}
	}
	if len(c.Windows()) != 20 || !c.Full() || c.Wants(1) {
		t.Fatalf("len %d full %v", len(c.Windows()), c.Full())
	}
}

func TestSpecCollectorControlCapOverAllWindows(t *testing.T) {
	c := NewCollector([]int{1})
	c.Add(specWin(1, "a", 150))
	c.Add(specWin(1, "b", 150))
	total := 0
	for _, w := range c.Windows() {
		total += len(w.Controls)
	}
	if total != MaxControls || len(c.Windows()[0].Controls) != 150 || len(c.Windows()[1].Controls) != 50 {
		t.Fatalf("total %d (%d,%d)", total, len(c.Windows()[0].Controls), len(c.Windows()[1].Controls))
	}
	if c.ControlRoom() != 0 {
		t.Fatalf("room %d", c.ControlRoom())
	}
}

func TestSpecTextCappedAndCleaned(t *testing.T) {
	c := NewCollector([]int{1})
	long := strings.Repeat("é", 2000)
	w := specWin(1, long, 0)
	w.Controls = []Control{{Class: "Static", Text: long, ID: 1}}
	c.Add(w)
	got := c.Windows()[0]
	if n := len([]rune(got.Title)); n != MaxText {
		t.Fatalf("title %d chars", n)
	}
	if n := len([]rune(got.Controls[0].Text)); n != MaxText {
		t.Fatalf("control text %d chars", n)
	}
	if Clean("a\x00b\x1b[31mc\n", 100) != "a b [31mc" {
		t.Fatalf("%q", Clean("a\x00b\x1b[31mc\n", 100))
	}
	if Clean("ab\xffcd", 100) != "abcd" {
		t.Fatalf("%q", Clean("ab\xffcd", 100))
	}
	if Clean("  x  ", 100) != "x" {
		t.Fatal("trim")
	}
	if strings.ContainsAny(Clean("a\rb\tc\u0085d", 100), "\r\t\u0085") {
		t.Fatal("control characters survive")
	}
}

func TestSpecSanitizeReappliesCaps(t *testing.T) {
	var ws []Window
	for i := 0; i < 40; i++ {
		ws = append(ws, specWin(1, "t\x00"+strings.Repeat("x", 900), 0))
	}
	out := Sanitize(ws)
	if len(out) != MaxWindows {
		t.Fatalf("%d", len(out))
	}
	if strings.ContainsRune(out[0].Title, 0) || len([]rune(out[0].Title)) > MaxText {
		t.Fatal("title not cleaned")
	}
	if got := Sanitize(nil); got == nil || len(got) != 0 {
		t.Fatalf("%#v", got)
	}
}

func TestSpecVisibleCount(t *testing.T) {
	ws := []Window{{Visible: true}, {Visible: false}, {Visible: true}}
	if Visible(ws) != 2 || Visible(nil) != 0 {
		t.Fatal("visible")
	}
}

func TestSpecBlankDetection(t *testing.T) {
	if !Blank(nil) || !Blank(&image.RGBA{}) {
		t.Fatal("nil/empty is blank")
	}
	img := image.NewRGBA(image.Rect(0, 0, 10, 10))
	if !Blank(img) {
		t.Fatal("all-black frame is blank")
	}
	img.Set(7, 8, color.RGBA{R: 200, A: 255})
	if Blank(img) {
		t.Fatal("one different pixel is content")
	}
}

func TestSpecUnion(t *testing.T) {
	if _, _, _, _, ok := Union(nil); ok {
		t.Fatal("empty")
	}
	if _, _, _, _, ok := Union([][4]int{{0, 0, 0, 5}}); ok {
		t.Fatal("zero size rect counts")
	}
	x, y, w, h, ok := Union([][4]int{{10, 20, 100, 50}, {200, 5, 10, 10}})
	if !ok || x != 10 || y != 5 || w != 200 || h != 65 {
		t.Fatalf("%d %d %d %d", x, y, w, h)
	}
	_, _, w, h, ok = Union([][4]int{{0, 0, 9000, 9000}})
	if !ok || w != MaxShotSide || h != MaxShotSide {
		t.Fatalf("clamp %d %d", w, h)
	}
}
