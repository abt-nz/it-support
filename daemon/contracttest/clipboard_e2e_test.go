// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build !windows

package contracttest

import (
	"fmt"
	"strings"
	"testing"
)

// The clipboard end to end: the real relay, the agent and a helper that refuses the first requests (CONFHELPER_CLIP).
// A refusal is a tool error with the relay's own text, and the session goes on.
func TestE2EClipboardRefusalKeepsTheSession(t *testing.T) {
	const (
		secret = "invented-Clip-secret \u043f\u0430\u0440\u043e\u043b\u044c"
		other  = "invented-replacement"
	)
	t.Setenv("CONFHELPER_CLIP", "clipboard_busy,clipboard_busy,clipboard_failed,ok")
	e := startRelay(t)
	agent := startPastingAgent(t, e)
	sid := openPasteSession(e)

	var texts []string // every error, for the check of the text below
	refused := func(tool string, args jm, wants ...string) {
		t.Helper()
		isErr, data := e.mcp(tool, args, op1)
		text := fmt.Sprint(data)
		texts = append(texts, text)
		if !isErr {
			t.Errorf("%s not refused: %s", tool, text)
		}
		for _, w := range wants {
			if !strings.Contains(text, w) {
				t.Errorf("%q lacks %q", text, w)
			}
		}
	}
	refused("support_clipboard_set", jm{"session_id": sid, "text": secret},
		"clipboard_busy: the PC's clipboard could not be opened", "the old content is still there")
	refused("support_clipboard_get", jm{"session_id": sid},
		"clipboard_busy: the PC's clipboard could not be opened", "This does not say that it is empty")
	refused("support_clipboard_set", jm{"session_id": sid, "text": secret},
		"clipboard_failed: Windows refused the new text", "the old text may be gone")

	if res := e.mcpOK("support_clipboard_set", jm{"session_id": sid, "text": other}); res["ok"] != true || res["confirmed"] != true {
		t.Errorf("support_clipboard_set: %v, want confirmed", res)
	}
	if res := e.mcpOK("support_clipboard_get", jm{"session_id": sid}); !strings.Contains(fmt.Sprint(res), other) {
		t.Errorf("support_clipboard_get: %v, want the new text", res)
	}

	all := strings.Join(append(append(texts, e.journal()...), agent.String()), "\n")
	for _, secretPart := range []string{"invented-Clip-secret", "\u043f\u0430\u0440\u043e\u043b\u044c", other} {
		if strings.Contains(all, secretPart) {
			t.Errorf("%q is in the journal, an error or the agent's log", secretPart)
		}
	}
}
