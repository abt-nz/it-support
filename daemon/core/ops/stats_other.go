// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build !windows

package ops

// ProcessTree has no process inspection off Windows: the pids only.
func ProcessTree(pids []int) []ProcInfo {
	out := make([]ProcInfo, 0, len(pids))
	for _, p := range pids {
		out = append(out, ProcInfo{PID: p, SessionID: -1, Alive: true})
	}
	return out
}
