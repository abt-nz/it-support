// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build !windows

package contracttest

import (
	"fmt"
	"path/filepath"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/gorilla/websocket"
)

// refusedRows is support_session_status input_refused as "window by count", newest first.
func refusedRows(t *testing.T, e *relayEnv, sid any) []string {
	t.Helper()
	status := e.mcpOK("support_session_status", jm{"session_id": sid})
	list, _ := status["input_refused"].([]any)
	var out []string
	for _, x := range list {
		row, _ := x.(map[string]any)
		if at, _ := row["at"].(string); at == "" {
			t.Errorf("a row of input_refused without a time: %v", row)
		}
		out = append(out, fmt.Sprintf("%v %v %v", row["window"], row["by"], row["count"]))
	}
	return out
}

// attachViewer opens the viewer link of the caller's place as the web page does, and reads until the connection ends.
func attachViewer(t *testing.T, e *relayEnv, sid any) *websocket.Conn {
	t.Helper()
	link := e.mcpOK("support_session_link", jm{"session_id": sid})
	url, _ := link["viewer_url"].(string)
	_, ticket, ok := strings.Cut(url, "#k=")
	if !ok {
		t.Fatalf("viewer_url without a ticket: %v", link)
	}
	dialer := &websocket.Dialer{HandshakeTimeout: 10 * time.Second}
	ws, _, err := dialer.Dial(fmt.Sprintf("ws://127.0.0.1:%d/viewer/ws", e.port), nil)
	if err != nil {
		t.Fatalf("viewer websocket: %v", err)
	}
	t.Cleanup(func() { _ = ws.Close() })
	if err := ws.WriteJSON(jm{"t": "attach", "ticket": ticket}); err != nil {
		t.Fatalf("viewer attach: %v", err)
	}
	_ = ws.SetReadDeadline(time.Now().Add(20 * time.Second))
	for {
		var m jm
		if err := ws.ReadJSON(&m); err != nil {
			t.Fatalf("viewer attach: %v", err)
		}
		if m["t"] == "error" {
			t.Fatalf("viewer attach: %v", m)
		}
		if m["t"] == "attached" {
			break
		}
	}
	_ = ws.SetReadDeadline(time.Time{})
	go func() { // the pictures must be taken, or the relay cuts the viewer off
		for {
			if _, _, err := ws.ReadMessage(); err != nil {
				return
			}
		}
	}()
	return ws
}

// The feature "input_guard" end to end: the real relay reads it in the real agent's hello, so the input of the web
// viewer reaches the helper with `viewer` and an agent's click without it, and what the helper reports as dropped is in
// support_session_status and in the journal.
func TestE2EInputGuard(t *testing.T) {
	e := startRelay(t)
	log := filepath.Join(t.TempDir(), "helper.log")
	d := startDaemon(t, e, e.installKey(), "CONFHELPER_LOG="+log, "CONFHELPER_REFUSE=indicator")
	pc := e.waitOnline(d)
	open := e.mcpOK("support_session_open", jm{"pc": pc["pc_id"], "purpose": "input guard", "mode": "no_prompt", "kind": "ai"})
	sid := open["session_id"]
	waitFor(t, 10*time.Second, "indicator_show", func() bool { return len(helperLog(t, log, "indicator_show")) > 0 })
	if rows := refusedRows(t, e, sid); len(rows) != 0 {
		t.Fatalf("input_refused before any input: %v", rows)
	}

	e.mcpOK("support_click", jm{"session_id": sid, "x": 10, "y": 20})
	waitFor(t, 10*time.Second, "the refusal of the agent's click in the status", func() bool {
		return slices.Equal(refusedRows(t, e, sid), []string{"indicator agent 1"})
	})
	sent := helperLog(t, log, "input")
	if len(sent) != 1 {
		t.Fatalf("input to the helper after the agent's click: %v", sent)
	}
	if mark, ok := sent[0]["viewer"]; ok {
		t.Errorf("the agent's click has viewer=%v: %v", mark, sent[0])
	}

	ws := attachViewer(t, e, sid)
	if err := ws.WriteJSON(jm{"t": "input", "ev": []jm{{"k": "move", "x": 5, "y": 6}, {"k": "down", "b": "left"}, {"k": "up", "b": "left"}}}); err != nil {
		t.Fatalf("viewer input: %v", err)
	}
	waitFor(t, 10*time.Second, "the refusal of the viewer's click in the status", func() bool {
		return slices.Equal(refusedRows(t, e, sid), []string{"indicator viewer 1", "indicator agent 1"})
	})
	sent = helperLog(t, log, "input")
	if len(sent) != 2 || sent[1]["viewer"] != true {
		t.Errorf("input to the helper after the viewer's click: %v", sent)
	}

	var lines []string
	for _, p := range journalEvents(t, e.journal()) {
		if p[3] == "INPUT_REFUSED" {
			lines = append(lines, p[4])
		}
	}
	want := []string{"window=indicator by=agent count=1", "window=indicator by=viewer count=1"}
	if !slices.Equal(lines, want) {
		t.Errorf("journal: %q, want %q", lines, want)
	}
}
