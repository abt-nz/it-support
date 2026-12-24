// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build !windows

package contracttest

import (
	"encoding/json"
	"math"
	"os"
	"os/exec"
	"path/filepath"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/abt-nz/it-support/daemon/core/link"
	"github.com/abt-nz/it-support/daemon/core/requests"
	"github.com/abt-nz/it-support/daemon/core/session"
	"github.com/abt-nz/it-support/daemon/core/winusers"
	"github.com/abt-nz/it-support/daemon/helper"
)

// The agent's messages at their caps pass the relay's input step (it_support/pcjson.py) unchanged while no request
// is waiting for an answer. The samples are made here from the agent's types and caps and read by the relay's own
// code. The step needs the standard library only, so a missing interpreter fails the test instead of skipping it.

const inputStepChecker = `
import json, sys
from pathlib import Path
from it_support import pcjson

failed = []
for path in map(Path, sys.argv[1:]):
    text = path.read_bytes().decode("utf-8")
    if len(text) > pcjson.MAX_MESSAGE:
        failed.append("%s: %d characters, over %d" % (path.name, len(text), pcjson.MAX_MESSAGE))
        continue
    try:
        got = pcjson.read(text, pcjson.MAX_MESSAGE)
    except pcjson.Refused as e:
        failed.append("%s: refused: %s" % (path.name, e.reason))
        continue
    if got != json.loads(text):
        failed.append("%s: changed by the input step" % path.name)
if failed:
    sys.exit("\n".join(failed))
print("checked %d" % len(sys.argv[1:]))
`

// Windows limits of an account name (NetBIOS domain, SAM account name).
const (
	windowsDomainRunes = 15
	windowsUserRunes   = 20
)

// inputSampleMonitors is the longest monitor list the relay keeps; the agent itself has no cap on it.
const inputSampleMonitors = 64

// escapedRune is a character that Go writes as six (\u0026) and that a name or a text may hold.
const escapedRune = "&"

type inputUplink struct{ sent []any }

func (u *inputUplink) Send(v any) error                   { u.sent = append(u.sent, v); return nil }
func (u *inputUplink) Reply(string, map[string]any) error { return nil }
func (u *inputUplink) ReplyError(string, string) error    { return nil }

type inputHost struct{}

func (inputHost) Send(any) error { return nil }

// longestSID is the longest SID the agent accepts.
func longestSID(t *testing.T) string {
	sid := "S-1-" + strings.Repeat("9", 180)
	if !winusers.ValidSID(sid) || winusers.ValidSID(sid+"9") {
		t.Fatal("the sample SID is no longer the longest one")
	}
	return sid
}

// reportedUsers is the win_users message that the agent's reporter sends for more users than its cap.
func reportedUsers(t *testing.T, sid, login string) map[string]any {
	var users []winusers.User
	for i := 0; i <= winusers.MaxUsers; i++ {
		users = append(users, winusers.User{WinSession: math.MaxUint32 - uint32(i), SID: sid, Login: login,
			State: winusers.StateDisconnected, Locked: true})
	}
	up := &inputUplink{}
	r := &winusers.Reporter{
		List:  func() []winusers.User { return users },
		Send:  up.Send,
		After: func(_ time.Duration, f func()) { f() },
	}
	r.Kick()
	if len(up.sent) != 1 {
		t.Fatalf("win_users: %d messages", len(up.sent))
	}
	msg := up.sent[0].(map[string]any)
	if n := len(msg["users"].([]winusers.User)); n != winusers.MaxUsers {
		t.Fatalf("win_users: %d users", n)
	}
	return msg
}

// sentRequestMsg is the request_msg that the agent's router sends for a message at its caps.
func sentRequestMsg(t *testing.T, sid string) any {
	up := &inputUplink{}
	rt := requests.New(requests.Config{Up: up, PCName: "DESK-7"})
	ref := rt.Attach(requests.Identity{SID: sid, Login: strings.Repeat(escapedRune, requests.MaxLoginRunes), WTS: 2},
		inputHost{}, strings.Repeat(escapedRune, requests.MaxNameRunes), strings.Repeat(escapedRune, requests.MaxCompanyRunes))
	rt.OnConnected(link.Welcome{Features: []string{link.FeatureSupportRequests}})
	defer rt.OnDisconnected() // stops the resend timer
	// the tray frame holds the text unescaped, the agent escapes it on the way to the relay
	rt.FromTray(ref, []byte(`{"t":"chat_send","cmid":"`+ctOK+`","text":"`+strings.Repeat(escapedRune, requests.MaxTextRunes)+`"}`))
	for _, v := range up.sent {
		if m, ok := v.(map[string]any); ok && m["t"] == "request_msg" {
			if n := len(m["text"].(string)); n != requests.MaxTextRunes {
				t.Fatalf("request_msg: text of %d characters", n)
			}
			return m
		}
	}
	t.Fatal("no request_msg")
	return nil
}

// helloSample has the keys of the agent's hello (core/link), with every feature and optional key.
func helloSample(users any) map[string]any {
	features := slices.Clone(link.DefaultFeatures)
	if !slices.Contains(features, "job_stall") { // listed by Windows builds only
		features = append(features, "job_stall")
	}
	features = append(features, link.FeatureSupportRequests, link.FeatureTargetUser, link.FeatureMultiSession,
		link.FeatureLogonScreen, link.FeatureConsentRequired)
	var monitors []link.Monitor
	for i := 0; i < inputSampleMonitors; i++ {
		monitors = append(monitors, link.Monitor{I: i, X: -1_000_000, Y: -1_000_000, W: 65535, H: 65535})
	}
	name := strings.Repeat(escapedRune, windowsDomainRunes) + `\` + strings.Repeat(escapedRune, windowsUserRunes)
	return map[string]any{
		"t": "hello", "proto": link.ProtoVersion, "pc_id": strings.Repeat("f", 64), "daemon_version": "261231-20261231-0000000",
		"hostname": strings.Repeat("h", 63), "os": link.OSInfo{Name: "windows", Build: "10.0.4294967295"},
		"user": &link.User{Name: name}, "monitors": monitors, "features": features, "elevated": false,
		"win_users": users,
	}
}

func TestAgentMessagesPassTheRelayInputStep(t *testing.T) {
	sid := longestSID(t)
	sessionID := strings.Repeat("s", 64)
	// win_users and hello: names at the Windows limits with every character escaped, and logins at the agent's
	// own cap without escaping
	windowsNames := reportedUsers(t, sid, strings.Repeat(escapedRune, windowsDomainRunes)+`\`+
		strings.Repeat(escapedRune, windowsUserRunes))
	agentCaps := reportedUsers(t, sid, strings.Repeat("a", winusers.MaxLoginRunes))

	var monitors []helper.Monitor
	for i := 0; i < inputSampleMonitors; i++ {
		monitors = append(monitors, helper.Monitor{I: i, X: -1_000_000, Y: -1_000_000, W: 65535, H: 65535})
	}
	detail := session.DetailTargetTaken
	if len(session.DetailConsentRequired) > len(detail) {
		detail = session.DetailConsentRequired
	}

	samples := map[string]any{
		"win_users_windows_names": windowsNames,
		"win_users_agent_caps":    agentCaps,
		"hello_windows_names":     helloSample(windowsNames["users"]),
		"hello_agent_caps":        helloSample(agentCaps["users"]),
		"request_msg":             sentRequestMsg(t, sid),
		"monitors":                map[string]any{"t": "monitors", "session_id": sessionID, "list": monitors},
		"job_event_exited": map[string]any{"t": "job_event", "session_id": sessionID, "job_id": sessionID,
			"seq": math.MaxInt64, "event": "timed_out", "duration_ms": int64(math.MaxInt64),
			"stdout_total": int64(math.MaxInt64), "stderr_total": int64(math.MaxInt64), "truncated": true,
			"at": int64(math.MaxInt64), "exit_code": math.MinInt64, "reason": "session_ended"},
		"job_event_stalled": map[string]any{"t": "job_event", "session_id": sessionID, "job_id": sessionID,
			"seq": math.MaxInt64, "stall_seq": math.MaxInt64, "at": int64(math.MaxInt64), "event": "stalled",
			"windows": math.MaxInt64, "idle_s": math.MaxInt64},
		"session_target": map[string]any{"t": "session_target", "session_id": sessionID,
			"target": map[string]any{"win_session": uint32(math.MaxUint32), "sid": sid,
				"login": strings.Repeat(escapedRune, winusers.MaxLoginRunes)},
			"screen": session.ScreenDesktop},
		"session_ended": map[string]any{"t": "session_ended", "session_id": sessionID, "by": "client_abort",
			"at": int64(math.MaxInt64), "detail": detail},
	}

	dir := t.TempDir()
	script := filepath.Join(dir, "check_input_step.py")
	if err := os.WriteFile(script, []byte(inputStepChecker), 0o600); err != nil {
		t.Fatal(err)
	}
	args := []string{script}
	for name, msg := range samples {
		b, err := json.Marshal(msg) // as link.Send writes it
		if err != nil {
			t.Fatalf("%s: %v", name, err)
		}
		path := filepath.Join(dir, name+".json")
		if err := os.WriteFile(path, b, 0o600); err != nil {
			t.Fatal(err)
		}
		t.Logf("%s: %d bytes", name, len(b))
		args = append(args, path)
	}

	py := os.Getenv("IT_SUPPORT_TEST_PYTHON")
	if py == "" {
		py = "python3"
	}
	cmd := exec.Command(py, args...)
	cmd.Env = append(os.Environ(), "PYTHONDONTWRITEBYTECODE=1", "PYTHONPATH="+repoPath(t, "server/src"))
	out, err := cmd.CombinedOutput()
	if err != nil {
		t.Fatalf("the relay input step (%s): %v\n%s", py, err, out)
	}
}
