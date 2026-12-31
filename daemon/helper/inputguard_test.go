// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package helper

import (
	"fmt"
	"testing"
)

// The whole table of the queue guard: what happens to a marked mouse message on the window thread. Input without a
// mark never gets to guardMouse.
func TestGuardMouseTable(t *testing.T) {
	kinds := map[string]guardKind{"move": guardMove, "leftDown": guardLeftDown, "leftUp": guardLeftUp, "other": guardOther}
	bools := []bool{false, true}
	// a viewer's drag runs inside a modal loop: drag without held does not happen
	loops := []struct{ held, drag bool }{{false, false}, {true, false}, {true, true}}
	for _, prompt := range bools {
		for _, loop := range loops {
			for _, viewer := range bools {
				for name, kind := range kinds {
					for _, caption := range bools {
						s := guardState{prompt: prompt, held: loop.held, drag: loop.drag}
						e := guardEvent{viewer: viewer, kind: kind, caption: caption}
						var pass, drag bool
						switch {
						case s.prompt: // nothing, moves included
						case s.drag: // the viewer's moves and left release; the release ends the drag
							pass = viewer && (kind == guardMove || kind == guardLeftUp)
							drag = !(viewer && kind == guardLeftUp)
						case s.held: // the person's move, resize or menu: nothing
						default: // moves; the viewer's left press on a title bar, which begins a drag
							begins := viewer && kind == guardLeftDown && caption
							pass = kind == guardMove || begins
							drag = begins
						}
						what := fmt.Sprintf("prompt=%v held=%v drag=%v viewer=%v kind=%s caption=%v", s.prompt, s.held, s.drag, viewer, name, caption)
						gotPass, gotDrag := guardMouse(s, e)
						if gotPass != pass {
							t.Errorf("%s: pass = %v, want %v", what, gotPass, pass)
						}
						// under a prompt nothing is said about a drag that already runs; none may begin
						if !(s.prompt && s.drag) && gotDrag != drag {
							t.Errorf("%s: drag = %v, want %v", what, gotDrag, drag)
						}
					}
				}
			}
		}
	}
}

// touchOrPen is how Windows marks the mouse messages it makes from touch and pen.
func touchOrPen(v uintptr) bool { return v&0xFFFFFF00 == 0xFF515700 }

func TestInputMarksAreOurOwn(t *testing.T) {
	for _, m := range []uintptr{markRemote, markViewer} {
		if m == 0 || touchOrPen(m) || uint64(m) >= 0x80000000 {
			t.Errorf("mark %#x: zero, the touch or pen signature, or not a positive 32-bit value", m)
		}
	}
	if uintptr(markRemote) == uintptr(markViewer) {
		t.Error("the two marks are equal")
	}
	for _, c := range []struct {
		v              uintptr
		viewer, remote bool
	}{
		{markRemote, false, true},
		{markViewer, true, true},
		{0, false, false}, // a person's input
		{1, false, false},
		{0xFF515700, false, false},
		{0xFF515780, false, false},
	} {
		if viewer, remote := markOf(c.v); viewer != c.viewer || remote != c.remote {
			t.Errorf("markOf(%#x) = viewer %v, remote %v; want %v, %v", c.v, viewer, remote, c.viewer, c.remote)
		}
	}
}
