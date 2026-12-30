// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build !windows

package contracttest

import (
	"bufio"
	"bytes"
	"encoding/json"
	"os"
	"path/filepath"
	"testing"
	"time"
)

// helperLog is the messages of one type that the service has sent to confhelper so far (CONFHELPER_LOG).
func helperLog(t *testing.T, path, typ string) []map[string]any {
	t.Helper()
	b, err := os.ReadFile(path)
	if err != nil {
		return nil
	}
	var out []map[string]any
	sc := bufio.NewScanner(bytes.NewReader(b))
	sc.Buffer(make([]byte, 1<<16), 1<<22)
	for sc.Scan() {
		var m map[string]any
		if json.Unmarshal(sc.Bytes(), &m) == nil && m["t"] == typ {
			out = append(out, m)
		}
	}
	return out
}

// The feature "ai_actions" end to end: the real relay confirms what the real agent's hello lists, support_exec with a
// note reaches the helper as the indicator's rows, and the journal has the note.
func TestE2EAIActionsReachTheIndicator(t *testing.T) {
	e := startRelay(t)
	log := filepath.Join(t.TempDir(), "helper.log")
	d := startDaemon(t, e, e.installKey(), "CONFHELPER_LOG="+log)
	pc := e.waitOnline(d)
	open := e.mcpOK("support_session_open", jm{"pc": pc["pc_id"], "purpose": "ai actions", "mode": "no_prompt", "kind": "ai"})
	sid := open["session_id"]
	waitFor(t, 10*time.Second, "indicator_show with ai_actions", func() bool {
		for _, m := range helperLog(t, log, "indicator_show") {
			if m["ai_actions"] == true {
				return true
			}
		}
		return false
	})

	const note = "Checks the contract"
	res := e.mcpOK("support_exec", jm{"session_id": sid, "command": "sleep 1", "note": note, "timeout_s": 20})
	if why, ok := res["note_not_shown"]; ok {
		t.Fatalf("note_not_shown: %v", why)
	}
	var snaps []map[string]any
	waitFor(t, 10*time.Second, "the command's past row", func() bool {
		snaps = helperLog(t, log, "indicator_actions")
		if len(snaps) == 0 {
			return false
		}
		last := snaps[len(snaps)-1]
		past, _ := last["past"].([]any)
		if last["running"] != nil || len(past) == 0 {
			return false
		}
		top, _ := past[0].(map[string]any)
		return top["code"] == "run_command"
	})
	noted := false
	for _, s := range snaps {
		if r, _ := s["running"].(map[string]any); r != nil && r["note"] == note && r["count"] == float64(1) {
			noted = true
		}
	}
	if !noted {
		t.Errorf("no running row with the note: %v", snaps)
	}
	waitFor(t, 10*time.Second, "the note in the journal", func() bool {
		return hasEvent(journalEvents(t, e.journal()), "AI_EXEC", `note="`+note+`"`)
	})
}
