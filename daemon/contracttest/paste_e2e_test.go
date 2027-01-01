// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build !windows

package contracttest

import (
	"bytes"
	"context"
	"fmt"
	"path/filepath"
	"runtime"
	"slices"
	"strings"
	"sync"
	"testing"
	"time"
	"unicode/utf8"

	"github.com/abt-nz/it-support/daemon/brand"
	"github.com/abt-nz/it-support/daemon/core/link"
	"github.com/abt-nz/it-support/daemon/core/session"
	"github.com/abt-nz/it-support/daemon/core/svchost"
)

// The feature "paste_text" end to end: the real relay, the real link and session manager of the agent and the helper
// that speaks the pipe's protocol. Only the Windows build lists the feature and the Linux daemon is what runs here, so
// the agent is put together in this process with the feature added to its hello by hand.

type pasteAgentLog struct {
	mu sync.Mutex
	b  bytes.Buffer
}

func (l *pasteAgentLog) add(format string, args ...any) {
	l.mu.Lock()
	defer l.mu.Unlock()
	fmt.Fprintf(&l.b, format+"\n", args...)
}

func (l *pasteAgentLog) String() string {
	l.mu.Lock()
	defer l.mu.Unlock()
	return l.b.String()
}

// startPastingAgent runs an agent whose hello lists paste_text, with confhelper as its helper.
func startPastingAgent(t *testing.T, e *relayEnv) *pasteAgentLog {
	t.Helper()
	t.Setenv(brand.EnvName("HELPER_CMD"), buildConfHelper(t))
	key := e.installKey()
	log := &pasteAgentLog{}
	l, err := link.New(link.Config{
		StateDir:   t.TempDir(),
		EnrollURL:  e.base,
		InstallKey: func() string { return key },
		Version:    "261101-test",
		Hello: func() link.HelloInfo {
			return link.HelloInfo{Hostname: "PC-PASTE", OS: link.OSInfo{Name: runtime.GOOS, Build: "1"},
				Features: append(slices.Clone(link.DefaultFeatures), link.FeaturePasteText)}
		},
		Logf: log.add,
	})
	if err != nil {
		t.Fatal(err)
	}
	m := session.New(l, svchost.NewLauncherIn(log.add, ""), session.DefaultTimeouts, log.add)
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan error, 1)
	go func() { done <- l.Run(ctx, m) }()
	t.Cleanup(func() {
		m.Close()
		cancel()
		select {
		case <-done:
		case <-time.After(5 * time.Second):
			t.Error("Run did not stop")
		}
		if t.Failed() {
			t.Logf("agent log:\n%s", log)
		}
	})
	return log
}

func openPasteSession(e *relayEnv) any {
	pc := e.waitOnline(nil)
	open := e.mcpOK("support_session_open", jm{"pc": pc["pc_id"], "purpose": "paste", "mode": "no_prompt", "kind": "ai"})
	return open["session_id"]
}

// typed are the texts of the key typing the helper got.
func typed(t *testing.T, log string) (out []string) {
	t.Helper()
	for _, m := range helperLog(t, log, "input") {
		evs, _ := m["ev"].([]any)
		for _, x := range evs {
			if ev, _ := x.(map[string]any); ev["k"] == "text" {
				s, _ := ev["s"].(string)
				out = append(out, s)
			}
		}
	}
	return out
}

// aiTypeLines are the AI_TYPE details of the journal.
func aiTypeLines(t *testing.T, e *relayEnv) (out []string) {
	t.Helper()
	for _, p := range journalEvents(t, e.journal()) {
		if p[3] == "AI_TYPE" {
			out = append(out, p[4])
		}
	}
	return out
}

func TestE2EPasteText(t *testing.T) {
	const (
		secret = "invented-Secret \u043f\u0430\u0440\u043e\u043b\u044c"
		keyed  = "invented-keyed"
		step   = "invented-step text"
	)
	log := filepath.Join(t.TempDir(), "helper.log")
	t.Setenv("CONFHELPER_LOG", log)
	// one answer per paste below, in order
	t.Setenv("CONFHELPER_PASTE", "restored,changed_by_other,not_restored,unverified,clipboard_not_text,not_read:restored,silent")
	e := startRelay(t)
	agent := startPastingAgent(t, e)
	sid := openPasteSession(e)
	args := func(text string) jm { return jm{"session_id": sid, "text": text, "method": "paste"} }

	res := e.mcpOK("support_type", args(secret))
	if res["ok"] != true || res["clipboard"] != "restored" || res["length"] != float64(utf8.RuneCountInString(secret)) {
		t.Fatalf("paste: %v", res)
	}
	asked := helperLog(t, log, "paste")
	if len(asked) != 1 || asked[0]["text"] != secret || asked[0]["req"] == "" || asked[0]["expires"] == nil {
		t.Fatalf("to the helper: %v", asked)
	}
	if got := typed(t, log); len(got) != 0 {
		t.Errorf("a paste was typed too: %q", got)
	}
	for _, field := range []string{"reader", "reader_note"} {
		if v, ok := res[field]; ok {
			t.Errorf("%s = %v on a paste with a known reader", field, v)
		}
	}

	res = e.mcpOK("support_type", jm{"session_id": sid, "text": keyed})
	if _, ok := res["clipboard"]; ok || res["ok"] != true {
		t.Errorf("keys: %v", res)
	}
	waitFor(t, 5*time.Second, "the typed text at the helper", func() bool { return slices.Equal(typed(t, log), []string{keyed}) })
	if n := len(helperLog(t, log, "paste")); n != 1 {
		t.Errorf("typing by keys went as a paste: %d pastes", n)
	}

	res = e.mcpOK("support_steps", jm{"session_id": sid, "steps": []jm{{"do": "type", "text": step, "method": "paste", "check": false}}})
	steps, _ := res["steps"].([]any)
	if res["ok"] != true || len(steps) != 1 {
		t.Fatalf("steps: %v", res)
	}
	if s, _ := steps[0].(map[string]any); s["clipboard"] != "changed_by_other" || s["result"] != "sent" {
		t.Errorf("the step: %v", steps[0])
	}

	res = e.mcpOK("support_type", args(secret))
	if note, _ := res["clipboard_note"].(string); res["clipboard"] != "not_restored" || !strings.Contains(note, "support_clipboard_set") {
		t.Errorf("not restored: %v", res)
	}

	// the PC could not tell who read the text: the word and the relay's note reach the agent, the line the PC's log
	res = e.mcpOK("support_type", args(secret))
	note, _ := res["reader_note"].(string)
	if res["ok"] != true || res["clipboard"] != "restored" || res["reader"] != "unverified" {
		t.Errorf("unverified: %v", res)
	}
	if !strings.Contains(note, "handed over") || !strings.Contains(note, "may be empty") {
		t.Errorf("reader_note = %q, want one that says the text was handed over and the field may be empty", note)
	}
	logged := fmt.Sprintf("session %v: paste: ok clipboard=restored asked=- reader=unverified\n", sid)
	if n := strings.Count(agent.String(), logged); n != 1 {
		t.Errorf("the agent's log has %d lines %q, want 1", n, logged)
	}
	if n := strings.Count(agent.String(), "reader="); n != 1 {
		t.Errorf("the agent's log names a reader %d times, want once", n)
	}

	var texts []string // every error, for the check of the text below
	refused := func(a jm, wants ...string) {
		t.Helper()
		isErr, data := e.mcp("support_type", a, op1)
		text := fmt.Sprint(data)
		texts = append(texts, text)
		if !isErr {
			t.Errorf("not refused: %s", text)
		}
		for _, w := range wants {
			if !strings.Contains(text, w) {
				t.Errorf("%q lacks %q", text, w)
			}
		}
	}
	refused(args(secret), "clipboard_not_text: ", "support_clipboard_set", "nothing was entered")
	refused(args(secret), "not_read: ", "The user's clipboard is as before")
	// the helper says nothing: the service gives up first, then the relay says it cannot know
	refused(args(secret), "paste_unknown: ")
	n := len(helperLog(t, log, "paste"))
	refused(args(secret+"\nsecond line"), "line_break: ")
	if got := len(helperLog(t, log, "paste")); got != n {
		t.Errorf("a text with a line break reached the PC")
	}
	if got := typed(t, log); !slices.Equal(got, []string{keyed}) {
		t.Errorf("a paste fell back to keys: %q", got)
	}

	// length and method, one line before each paste, and the text nowhere
	line := func(text, method string) string {
		return fmt.Sprintf("length=%d%s", utf8.RuneCountInString(text), method)
	}
	paste := " method=paste"
	want := []string{line(secret, paste), line(keyed, ""), line(step, paste), line(secret, paste), line(secret, paste),
		line(secret, paste), line(secret, paste), line(secret, paste)}
	got := aiTypeLines(t, e)
	if len(got) != len(want) {
		t.Fatalf("AI_TYPE lines: %q, want %d", got, len(want))
	}
	for i := range want {
		// a step's line also names the step
		if !strings.HasPrefix(got[i], want[i]) || (want[i] == line(keyed, "") && got[i] != want[i]) {
			t.Errorf("AI_TYPE %d: %q, want %q", i, got[i], want[i])
		}
	}
	all := strings.Join(append(append(texts, e.journal()...), agent.String()), "\n")
	for _, secretPart := range []string{"invented-Secret", "\u043f\u0430\u0440\u043e\u043b\u044c", "invented-step", "invented-keyed"} {
		if strings.Contains(all, secretPart) {
			t.Errorf("%q is in the journal, an error or the agent's log", secretPart)
		}
	}
}

// The daemon of this build does not list the feature: the relay says so, and never types the text instead.
func TestE2EPasteOnAPCThatCannot(t *testing.T) {
	log := filepath.Join(t.TempDir(), "helper.log")
	e := startRelay(t)
	startDaemon(t, e, e.installKey(), "CONFHELPER_LOG="+log)
	sid := openPasteSession(e)
	isErr, data := e.mcp("support_type", jm{"session_id": sid, "text": "invented", "method": "paste"}, op1)
	if text := fmt.Sprint(data); !isErr || !strings.Contains(text, "pc_too_old: ") {
		t.Errorf("support_type: isError=%v %s", isErr, text)
	}
	// of the whole call, before its first step
	isErr, data = e.mcp("support_steps", jm{"session_id": sid, "steps": []jm{
		{"do": "keys", "keys": "tab"}, {"do": "type", "text": "invented", "method": "paste", "check": false}}}, op1)
	if text := fmt.Sprint(data); !isErr || !strings.Contains(text, "pc_too_old: ") {
		t.Errorf("support_steps: isError=%v %s", isErr, text)
	}
	e.mcpOK("support_clipboard_get", jm{"session_id": sid}) // the helper has read all that was sent before
	if in, p := helperLog(t, log, "input"), helperLog(t, log, "paste"); len(in) != 0 || len(p) != 0 {
		t.Errorf("sent to the PC: input %v, paste %v", in, p)
	}
}

// A PC whose clipboard stays closed says that it goes on trying: the relay passes that on, and what becomes of the
// restore is written to the PC's log only.
func TestE2EPasteRestoreThatWaits(t *testing.T) {
	const (
		secret = "invented-Secret \u043f\u0430\u0440\u043e\u043b\u044c"
		other  = "invented-replacement"
	)
	log := filepath.Join(t.TempDir(), "helper.log")
	t.Setenv("CONFHELPER_LOG", log)
	t.Setenv("CONFHELPER_PASTE", "pending,not_read:pending")
	e := startRelay(t)
	agent := startPastingAgent(t, e)
	sid := openPasteSession(e)
	logged := func(line string) int {
		return strings.Count(agent.String(), fmt.Sprintf("session %v: %s\n", sid, line))
	}
	args := jm{"session_id": sid, "text": secret, "method": "paste"}

	res := e.mcpOK("support_type", args)
	note, _ := res["clipboard_note"].(string)
	if res["ok"] != true || res["clipboard"] != "not_restored" || res["clipboard_retry"] != "pending" {
		t.Fatalf("paste: %v", res)
	}
	if !strings.Contains(note, "goes on trying") {
		t.Errorf("clipboard_note = %q, want one that says the PC goes on trying", note)
	}
	if v, ok := res["text_left"]; ok {
		t.Errorf("text_left = %v reached the agent", v)
	}
	if n := logged("paste: ok clipboard=not_restored asked=- clipboard_retry=pending"); n != 1 {
		t.Errorf("the line of the paste %d times in the agent's log, want once", n)
	}

	e.mcpOK("support_clipboard_set", jm{"session_id": sid, "text": other})
	waitFor(t, 5*time.Second, "the replaced restore in the agent's log", func() bool {
		return logged("paste: restore replaced entered_text=not_left") == 1
	})

	isErr, data := e.mcp("support_type", args, op1)
	refusal := fmt.Sprint(data)
	if !isErr || !strings.Contains(refusal, "not_read: ") || !strings.Contains(refusal, "goes on trying") {
		t.Errorf("support_type: isError=%v %s", isErr, refusal)
	}
	if n := logged("paste: not_read clipboard=not_restored asked=- clipboard_retry=pending"); n != 1 {
		t.Errorf("the line of the refused paste %d times in the agent's log, want once", n)
	}

	// the helper run ends with the session, while the second restore waits
	e.mcpOK("support_session_close", jm{"session_id": sid})
	waitFor(t, 5*time.Second, "the run that ended in the agent's log", func() bool {
		return logged("paste: restore run_ended entered_text=not_left") > 0
	})
	if a, b := logged("paste: restore run_ended entered_text=not_left"), logged("paste: restore replaced entered_text=not_left"); a != 1 || b != 1 {
		t.Errorf("run_ended %d times and replaced %d times, want once each", a, b)
	}
	if n := strings.Count(agent.String(), "paste: restore "); n != 2 {
		t.Errorf("%d lines about a restore, want one for each paste", n)
	}
	all := strings.Join(append(append(e.journal(), refusal, fmt.Sprint(res)), agent.String()), "\n")
	for _, secretPart := range []string{"invented-Secret", "\u043f\u0430\u0440\u043e\u043b\u044c", other} {
		if strings.Contains(all, secretPart) {
			t.Errorf("%q is in the journal, an answer, an error or the agent's log", secretPart)
		}
	}
}
