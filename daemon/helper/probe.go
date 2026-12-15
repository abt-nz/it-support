// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package helper

import (
	"context"

	"github.com/abt-nz/it-support/daemon/core/winprobe"
)

// WindowProber is implemented by a Backend that can list windows itself (tests). The real answer is winprobe.Probe, which
// walks the desktops of this process's window station; off Windows it is ErrUnsupported.
type WindowProber interface {
	ProbeWindows(ctx context.Context, pids []int) (winprobe.Result, error)
}

// maxProbePIDs bounds the pid list a probe_windows may carry (a job has at most a few dozen processes).
const maxProbePIDs = 256

// handleProbeWindows answers probe_windows: the windows of the job's processes on the user's desktops and the monitors that
// hold them. It runs only while the indicator is up (dispatch), like screenshot.
func (r *runner) handleProbeWindows(ctx context.Context, msg ProbeWindowsMsg) {
	res := ProbeWindowsResultMsg{T: "probe_windows_result", Req: msg.Req, Windows: []winprobe.Window{}, Desktops: []winprobe.Desktop{}, Monitors: []int{}}
	pids := msg.PIDs
	if len(pids) > maxProbePIDs {
		pids = pids[:maxProbePIDs]
	}
	pctx, cancel := context.WithTimeout(ctx, winprobe.Budget)
	defer cancel()
	var out winprobe.Result
	var err error
	if wp, ok := r.backend.(WindowProber); ok {
		out, err = wp.ProbeWindows(pctx, pids)
	} else {
		out, err = winprobe.Probe(pctx, pids)
	}
	if out.Windows != nil {
		res.Windows = out.Windows
	}
	if out.Desktops != nil {
		res.Desktops = out.Desktops
	}
	res.Monitors = MonitorsHolding(r.monitorsSnapshot(), res.Windows)
	if err != nil {
		res.Error = winprobe.Clean(err.Error(), 200)
	}
	_ = r.conn.WriteJSON(res)
}

// MonitorsHolding returns the indexes of the monitors a visible window overlaps, in monitor order.
func MonitorsHolding(mons []Monitor, wins []winprobe.Window) []int {
	out := []int{}
	for _, m := range mons {
		for _, w := range wins {
			if !w.Visible || w.Rect[2] <= 0 || w.Rect[3] <= 0 {
				continue
			}
			if w.Rect[0] < m.X+m.W && w.Rect[0]+w.Rect[2] > m.X && w.Rect[1] < m.Y+m.H && w.Rect[1]+w.Rect[3] > m.Y {
				out = append(out, m.I)
				break
			}
		}
	}
	return out
}
