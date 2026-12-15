// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package helper

import "fmt"

// Monitor mirrors the §A hello.monitors entry: physical-pixel virtual-screen
// coordinates (DPI already baked in).
type Monitor struct {
	I       int  `json:"i"`
	X       int  `json:"x"`
	Y       int  `json:"y"`
	W       int  `json:"w"`
	H       int  `json:"h"`
	Primary bool `json:"primary"`
}

// MarkPrimary returns a copy of list with exactly one monitor flagged
// `primary:true` (the relay picks the monitor to stream by that field,
// tunnel.py primary_monitor, falling back to list order when none is set).
// A list that already has primary flags keeps the first one flagged; one
// with none gets the monitor whose rect contains the virtual-desktop origin
// (Windows' primary is always at 0,0), else the first monitor. An empty list
// stays empty. The input slice is never modified.
func MarkPrimary(list []Monitor) []Monitor {
	if len(list) == 0 {
		return list
	}
	out := make([]Monitor, len(list))
	copy(out, list)
	pick := -1
	for i := range out {
		if out[i].Primary {
			pick = i
			break
		}
	}
	if pick < 0 {
		pick = 0
		for i := range out {
			m := out[i]
			if m.X <= 0 && m.Y <= 0 && m.X+m.W > 0 && m.Y+m.H > 0 {
				pick = i
				break
			}
		}
	}
	for i := range out {
		out[i].Primary = i == pick
	}
	return out
}

// NormalizeToVirtualDesktop maps a point given as (monitor index, physical
// pixel offset within that monitor) to the 0..65535 absolute coordinate pair
// SendInput expects with MOUSEEVENTF_ABSOLUTE|MOUSEEVENTF_VIRTUALDESK, i.e.
// normalized against the bounding box of every monitor, not just the
// primary one. This is pure arithmetic so it is unit-tested without a
// Windows host for both the single-monitor and the multi-monitor /
// negative-offset-secondary-monitor cases.
func NormalizeToVirtualDesktop(monitors []Monitor, monitorIndex, localX, localY int) (nx, ny uint16, err error) {
	var mon *Monitor
	for i := range monitors {
		if monitors[i].I == monitorIndex {
			mon = &monitors[i]
			break
		}
	}
	if mon == nil {
		return 0, 0, fmt.Errorf("helper: unknown monitor index %d", monitorIndex)
	}
	if len(monitors) == 0 {
		return 0, 0, fmt.Errorf("helper: no monitors")
	}

	// Bounding box of the virtual desktop = union of every monitor rect.
	left, top := monitors[0].X, monitors[0].Y
	right, bottom := monitors[0].X+monitors[0].W, monitors[0].Y+monitors[0].H
	for _, m := range monitors[1:] {
		if m.X < left {
			left = m.X
		}
		if m.Y < top {
			top = m.Y
		}
		if m.X+m.W > right {
			right = m.X + m.W
		}
		if m.Y+m.H > bottom {
			bottom = m.Y + m.H
		}
	}
	vsW := right - left
	vsH := bottom - top
	if vsW <= 0 || vsH <= 0 {
		return 0, 0, fmt.Errorf("helper: degenerate virtual desktop %dx%d", vsW, vsH)
	}

	absX := mon.X + localX
	absY := mon.Y + localY

	// Microsoft's normalization for MOUSEEVENTF_VIRTUALDESK:
	//   nx = (absX - left) * 65536 / vsW   (clamped to [0, 65535])
	nxv := ((absX - left) * 65536) / vsW
	nyv := ((absY - top) * 65536) / vsH
	nx = clampU16(nxv)
	ny = clampU16(nyv)
	return nx, ny, nil
}

func clampU16(v int) uint16 {
	if v < 0 {
		return 0
	}
	if v > 65535 {
		return 65535
	}
	return uint16(v)
}

// CursorToMonitorLocal converts a virtual-desktop pointer position to
// monitor-local physical pixels of the given monitor. ok is false when the
// monitor is unknown or the pointer is on another monitor (nothing to draw
// on this monitor's overlay).
func CursorToMonitorLocal(monitors []Monitor, monitorIndex, x, y int) (lx, ly int, ok bool) {
	for _, m := range monitors {
		if m.I != monitorIndex {
			continue
		}
		lx, ly = x-m.X, y-m.Y
		if lx < 0 || ly < 0 || lx >= m.W || ly >= m.H {
			return 0, 0, false
		}
		return lx, ly, true
	}
	return 0, 0, false
}
