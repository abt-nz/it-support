// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package helper

// cursorDrawPos maps the cursor hotspot's screen position to the capture
// bitmap's coordinates for the monitor at (monX,monY) size monW x monH. The
// returned x,y is where the cursor icon's top-left goes (screen position minus
// hotspot minus monitor origin). ok is false when the hotspot point lies
// outside the monitor, so nothing is drawn.
func cursorDrawPos(screenX, screenY, hotX, hotY, monX, monY, monW, monH int) (x, y int, ok bool) {
	if screenX < monX || screenX >= monX+monW || screenY < monY || screenY >= monY+monH {
		return 0, 0, false
	}
	return screenX - hotX - monX, screenY - hotY - monY, true
}
