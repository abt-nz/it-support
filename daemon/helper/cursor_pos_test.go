// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package helper

import "testing"

func TestCursorDrawPos(t *testing.T) {
	cases := []struct {
		name                           string
		sx, sy, hx, hy, mx, my, mw, mh int
		wx, wy                         int
		ok                             bool
	}{
		{"primary", 100, 200, 0, 0, 0, 0, 1920, 1080, 100, 200, true},
		{"primary hotspot", 100, 200, 4, 6, 0, 0, 1920, 1080, 96, 194, true},
		{"secondary negative origin", -1000, 300, 0, 0, -1920, 0, 1920, 1080, 920, 300, true},
		{"secondary negative hotspot", -1000, 300, 10, 12, -1920, 0, 1920, 1080, 910, 288, true},
		{"negative y origin", 50, -500, 0, 0, 0, -1080, 1920, 1080, 50, 580, true},
		{"left edge inside", -1920, 0, 0, 0, -1920, 0, 1920, 1080, 0, 0, true},
		{"right edge outside", 0, 10, 0, 0, -1920, 0, 1920, 1080, 0, 0, false},
		{"last pixel inside", 1919, 1079, 0, 0, 0, 0, 1920, 1080, 1919, 1079, true},
		{"x equals monX+monW outside", 1920, 10, 0, 0, 0, 0, 1920, 1080, 0, 0, false},
		{"y equals monY+monH outside", 10, 1080, 0, 0, 0, 0, 1920, 1080, 0, 0, false},
		{"left of monitor", -1, 10, 0, 0, 0, 0, 1920, 1080, 0, 0, false},
		{"above monitor", 10, -1, 0, 0, 0, 0, 1920, 1080, 0, 0, false},
		{"hotspot does not affect inclusion", 2, 2, 5, 5, 0, 0, 100, 100, -3, -3, true},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			x, y, ok := cursorDrawPos(c.sx, c.sy, c.hx, c.hy, c.mx, c.my, c.mw, c.mh)
			if ok != c.ok {
				t.Fatalf("ok = %v, want %v", ok, c.ok)
			}
			if ok && (x != c.wx || y != c.wy) {
				t.Fatalf("pos = (%d,%d), want (%d,%d)", x, y, c.wx, c.wy)
			}
		})
	}
}
