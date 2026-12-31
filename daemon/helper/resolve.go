// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package helper

// ResolvedInputEvent is an InputEvent after the pure translation steps: DOM
// code → VK (CodeToVK) and monitor-local physical pixel → SendInput
// 0..65535 absolute coordinate (NormalizeToVirtualDesktop). The backend only
// has to turn this into syscalls; it does no mapping of its own, so the
// mapping itself stays unit-testable off Windows.
type ResolvedInputEvent struct {
	Kind       string // "move" | "down" | "up" | "wheel" | "key" | "text"
	AbsX, AbsY uint16 // valid for "move"
	Button     string // valid for "down"/"up": "left" | "right" | "middle"
	Wheel      int16  // valid for "wheel": WHEEL_DELTA units, negative = down (see WheelDeltaFromPixels)
	VK         uint16 // valid for "key"
	KeyDown    bool   // valid for "key"
	Text       string // valid for "text"
	Viewer     bool   // input of the web viewer: sent with its own mark (inputguard.go)
}

// Wheel unit contract. The viewer and the relay send `wheel.dy` in PIXELS,
// positive = scroll DOWN (a DOM deltaY converted at 40 px per line). Win32
// MOUSEINPUT.mouseData is in WHEEL_DELTA units (120 per notch) and positive
// means scroll UP, so the helper is the one place that converts: 40 px ->
// 120 units, sign flipped, clamped to the int16 range SendInput callers use.
const (
	wheelDeltaPerNotch = 120
	wheelPixelsPerLine = 40
)

// WheelDeltaFromPixels converts the §A wheel dy (pixels, positive = down) to
// the signed WHEEL_DELTA value for MOUSEEVENTF_WHEEL (negative = down).
func WheelDeltaFromPixels(dy int) int16 {
	// Clamp the input first so the multiplication below cannot overflow int.
	const maxDy = 1 << 20
	if dy > maxDy {
		dy = maxDy
	} else if dy < -maxDy {
		dy = -maxDy
	}
	v := -dy * wheelDeltaPerNotch / wheelPixelsPerLine
	if v > 32767 {
		return 32767
	}
	if v < -32768 {
		return -32768
	}
	return int16(v)
}

// ResolveInputEvents turns a §A/§E `input.ev` batch into backend-ready
// events. currentMonitor is the monitor index the session last selected via
// `screen_config`/`stream_start` (§A's input events carry no monitor field
// of their own — move coordinates are "physical pixels of the monitor",
// i.e. of whichever monitor is currently selected; a design choice).
//
// An unmapped key code, or an unrecognized event kind, is skipped rather
// than failing the whole batch — one bad event must not drop the rest of a
// keystroke/mouse-move burst.
//
// A move on an unknown monitor is left out and the rest is resolved all the same; the first such error comes back
// with the events. The caller sends none of them but releases of what remote input holds down.
func ResolveInputEvents(monitors []Monitor, currentMonitor int, evs []InputEvent) ([]ResolvedInputEvent, error) {
	out := make([]ResolvedInputEvent, 0, len(evs))
	var firstErr error
	for _, ev := range evs {
		switch ev.K {
		case "move":
			nx, ny, err := NormalizeToVirtualDesktop(monitors, currentMonitor, ev.X, ev.Y)
			if err != nil {
				if firstErr == nil {
					firstErr = err
				}
				continue
			}
			out = append(out, ResolvedInputEvent{Kind: "move", AbsX: nx, AbsY: ny})
		case "down", "up":
			out = append(out, ResolvedInputEvent{Kind: ev.K, Button: ev.B})
		case "wheel":
			out = append(out, ResolvedInputEvent{Kind: "wheel", Wheel: WheelDeltaFromPixels(ev.Dy)})
		case "key":
			vk, ok := CodeToVK(ev.Code)
			if !ok {
				continue
			}
			out = append(out, ResolvedInputEvent{Kind: "key", VK: vk, KeyDown: ev.Down})
		case "text":
			out = append(out, ResolvedInputEvent{Kind: "text", Text: ev.S})
		case "sas":
			// Ctrl+Alt+Del cannot be injected by SendInput (Winlogon filters it). The service strips it from the
			// batch and calls SendSAS itself; one that still arrives (an old service) is ignored, not an error.
			continue
		default:
			continue
		}
	}
	return out, firstErr
}
