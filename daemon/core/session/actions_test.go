// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package session

import (
	"context"
	"encoding/json"
	"fmt"
	"math"
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/abt-nz/it-support/daemon/core/link"
	"github.com/abt-nz/it-support/daemon/core/winusers"
	"github.com/google/uuid"
)

// What the indicator says the AI does (feature "ai_actions"; PROTOCOL.md "AI actions"): the relay's field
// `ai_action` on a request, and the service's `indicator_actions` to the helper, always the whole state.
// "p_human" / "p_ai" are the manual and the AI place, as in the shared vectors.

type actionVectors struct {
	Codes map[string]struct {
		File bool `json:"file"`
		Note bool `json:"note"`
	} `json:"codes"`
	Requests []struct {
		T        string         `json:"t"`
		AIAction map[string]any `json:"ai_action"`
	} `json:"requests"`
	Bad []any `json:"bad"`
}

func loadActionVectors(t *testing.T) actionVectors {
	t.Helper()
	b, err := os.ReadFile("../../../server/tests/vectors/ai_actions_v1.json")
	if err != nil {
		t.Fatal(err)
	}
	var v actionVectors
	if err := json.Unmarshal(b, &v); err != nil {
		t.Fatal(err)
	}
	if len(v.Requests) == 0 || len(v.Bad) == 0 {
		t.Fatal("vectors missing")
	}
	return v
}

func agreed(m *Manager) {
	m.OnConnected(link.Welcome{Features: []string{link.FeatureAIActions}})
}

func startAs(t *testing.T, m *Manager, up *fakeUp, sid, pid, name, kind string) {
	t.Helper()
	m.OnMessage(msg(t, map[string]any{"t": "session_start", "id": "start_" + sid, "session_id": sid, "kind": kind, "mode": "ask",
		"participant_id": pid, "operator": map[string]any{"name": name}, "purpose": "printer", "consent_timeout_s": 1}))
	if res := up.waitRes(t, "start_"+sid); res["ok"] != true {
		t.Fatalf("start res = %v", res)
	}
}

var reqSeq atomic.Int64

func nextID() string { return fmt.Sprintf("q%d", reqSeq.Add(1)) }

func join(t *testing.T, m *Manager, up *fakeUp, pid, name, kind string) {
	t.Helper()
	id := nextID()
	sendJoin(t, m, id, "s_1", "no_prompt", pid, name, kind)
	if res := up.waitRes(t, id); res["ok"] != true {
		t.Fatalf("join %s: %v", pid, res)
	}
}

func leave(t *testing.T, m *Manager, up *fakeUp, pid string) {
	t.Helper()
	id := nextID()
	sendLeave(t, m, id, "s_1", pid)
	if res := up.waitRes(t, id); res["ok"] != true {
		t.Fatalf("leave %s: %v", pid, res)
	}
}

// aiAlone is an active session s_1 whose only operator is the AI "Boris", on a PC whose relay agreed the feature.
func aiAlone(t *testing.T) (*Manager, *fakeUp, *fakeLauncher, *fakeHelper) {
	t.Helper()
	m, up, l := newTest(t, granted)
	agreed(m)
	startAs(t, m, up, "s_1", "p_ai", "Boris", "ai")
	return m, up, l, l.helper(0)
}

// manualAndAI is an active session of the person "Ivan Petrov" with the AI "Boris" joined.
func manualAndAI(t *testing.T) (*Manager, *fakeUp, *fakeLauncher, *fakeHelper) {
	t.Helper()
	m, up, l := newTest(t, granted)
	agreed(m)
	startAs(t, m, up, "s_1", "p_human", "Ivan Petrov", "manual")
	join(t, m, up, "p_ai", "Boris", "ai")
	return m, up, l, l.helper(0)
}

func aiAct(code, by string) map[string]any { return map[string]any{"code": code, "by": by} }

func with(a map[string]any, k string, v any) map[string]any {
	out := map[string]any{k: v}
	for key, val := range a {
		if key != k {
			out[key] = val
		}
	}
	return out
}

func click(t *testing.T, m *Manager, sid string, a any) {
	t.Helper()
	m.OnMessage(msg(t, map[string]any{"t": "input", "session_id": sid, "ev": []any{map[string]any{"k": "move", "x": 1, "y": 1}},
		"ai_action": a}))
}

func clipSet(t *testing.T, m *Manager, up *fakeUp, a any) map[string]any {
	t.Helper()
	id := nextID()
	m.OnMessage(msg(t, map[string]any{"t": "clip_set", "id": id, "session_id": "s_1", "text": "x", "ai_action": a}))
	return up.waitRes(t, id)
}

// execReq sends an exec and returns its request id.
func execReq(t *testing.T, m *Manager, cmd string, timeoutS int, shell, runAs string, a any) string {
	t.Helper()
	id := nextID()
	m.OnMessage(msg(t, map[string]any{"t": "exec", "id": id, "session_id": "s_1", "shell": shell, "command": cmd, "run_as": runAs,
		"timeout_s": timeoutS, "max_output": 4096, "ai_action": a}))
	return id
}

func jobAI(t *testing.T, m *Manager, up *fakeUp, jid, pid, cmd string, timeoutS int, a any) {
	t.Helper()
	id := nextID()
	m.OnMessage(msg(t, map[string]any{"t": "job_start", "id": id, "session_id": "s_1", "job_id": jid, "participant_id": pid,
		"shell": "powershell", "command": cmd, "run_as": "system", "timeout_s": timeoutS, "max_output": 4096, "ai_action": a}))
	if res := up.waitRes(t, id); res["ok"] != true {
		t.Fatalf("job_start: %v", res)
	}
}

func killJob(t *testing.T, m *Manager, up *fakeUp, jid string, a any) {
	t.Helper()
	id := nextID()
	m.OnMessage(msg(t, map[string]any{"t": "job_kill", "id": id, "session_id": "s_1", "job_id": jid, "reason": "operator",
		"ai_action": a}))
	if res := up.waitRes(t, id); res["ok"] != true {
		t.Fatalf("job_kill: %v", res)
	}
}

// ---- reading the helper's messages ----

func running(snap map[string]any) map[string]any {
	r, _ := snap["running"].(map[string]any)
	return r
}

func past(snap map[string]any) []map[string]any {
	raw, _ := snap["past"].([]any)
	out := make([]map[string]any, 0, len(raw))
	for _, e := range raw {
		out = append(out, e.(map[string]any))
	}
	return out
}

func codes(snap map[string]any) []string {
	out := []string{}
	for _, e := range past(snap) {
		out = append(out, e["code"].(string))
	}
	return out
}

func waitSnap(t *testing.T, h *fakeHelper, what string, pred func(map[string]any) bool) map[string]any {
	t.Helper()
	var got map[string]any
	waitFor(t, 5*time.Second, "indicator_actions "+what, func() bool {
		all := h.sentOf("indicator_actions")
		if len(all) == 0 {
			return false
		}
		got = all[len(all)-1]
		return pred(got)
	})
	return got
}

func waitCodes(t *testing.T, h *fakeHelper, want ...string) map[string]any {
	t.Helper()
	if want == nil {
		want = []string{}
	}
	return waitSnap(t, h, fmt.Sprintf("with past %v and nothing running", want), func(s map[string]any) bool {
		return running(s) == nil && reflect.DeepEqual(codes(s), want)
	})
}

func waitRunning(t *testing.T, h *fakeHelper, count int) map[string]any {
	t.Helper()
	return waitSnap(t, h, fmt.Sprintf("with %d running", count), func(s map[string]any) bool {
		return running(s) != nil && running(s)["count"] == float64(count)
	})
}

func lastShow(t *testing.T, h *fakeHelper) map[string]any {
	t.Helper()
	all := h.sentOf("indicator_show")
	if len(all) == 0 {
		t.Fatal("no indicator_show sent")
	}
	return all[len(all)-1]
}

func who(v any) []string {
	raw, _ := v.([]any)
	var out []string
	for _, n := range raw {
		out = append(out, n.(string))
	}
	return out
}

// ---- the feature ----

func TestActionsNeedTheAgreedFeature(t *testing.T) {
	for name, features := range map[string][]string{"old relay": nil, "other features": {"support_requests"}} {
		t.Run(name, func(t *testing.T) {
			m, up, l := newTest(t, granted)
			m.OnConnected(link.Welcome{Features: features})
			startAs(t, m, up, "s_1", "p_ai", "Boris", "ai")
			h := l.helper(0)
			click(t, m, "s_1", aiAct("click", "p_ai"))
			up.waitRes(t, execReq(t, m, "true", 10, "powershell", "user", with(aiAct("run_command", "p_ai"), "note", "x")))
			join(t, m, up, "p_human", "Ivan Petrov", "manual")
			time.Sleep(300 * time.Millisecond)
			if got := h.sentOf("indicator_actions"); len(got) != 0 {
				t.Fatalf("indicator_actions without the feature: %v", got)
			}
			for _, show := range h.sentOf("indicator_show") {
				if _, ok := show["ai_actions"]; ok {
					t.Fatalf("indicator_show = %v", show)
				}
			}
		})
	}
}

func TestQuickNeverShowsActions(t *testing.T) {
	m, up, l, _ := newQuick(t, granted) // startAs asks: the quick user allows
	agreed(m)
	startAs(t, m, up, "s_1", "p_ai", "Boris", "ai")
	click(t, m, "s_1", aiAct("click", "p_ai"))
	time.Sleep(300 * time.Millisecond)
	h := l.helper(0)
	if _, ok := lastShow(t, h)["ai_actions"]; ok || len(h.sentOf("indicator_actions")) != 0 {
		t.Fatalf("a quick PC shows actions: %v", h.sentTypes())
	}
}

func TestRowsAreReservedOnlyWithAnAIOperator(t *testing.T) {
	m, up, l := newTest(t, granted)
	agreed(m)
	startAs(t, m, up, "s_1", "p_human", "Ivan Petrov", "manual")
	h := l.helper(0)
	if _, ok := lastShow(t, h)["ai_actions"]; ok {
		t.Fatalf("rows reserved for a person: %v", lastShow(t, h))
	}
	click(t, m, "s_1", aiAct("click", "p_human")) // not an AI place: ignored
	time.Sleep(200 * time.Millisecond)
	for _, snap := range h.sentOf("indicator_actions") {
		if running(snap) != nil || len(past(snap)) != 0 {
			t.Fatalf("a line without an AI: %v", snap)
		}
	}
	join(t, m, up, "p_ai", "Boris", "ai")
	waitFor(t, 2*time.Second, "rows reserved", func() bool { return lastShow(t, h)["ai_actions"] == true })
	click(t, m, "s_1", aiAct("click", "p_ai"))
	waitCodes(t, h, "click")
}

// ---- one line per request ----

func TestEachRequestGivesItsLine(t *testing.T) {
	v := loadActionVectors(t)
	moves := granted
	moves.place = map[string]any{"result": "moved"}
	m, up, l := newTest(t, moves)
	agreed(m)
	startAs(t, m, up, "s_1", "p_ai", "Boris", "ai")
	h := l.helper(0)
	dir := t.TempDir()
	file := filepath.Join(dir, "report.docx")
	if err := os.WriteFile(file, []byte("abc"), 0o600); err != nil {
		t.Fatal(err)
	}
	jobAI(t, m, up, j5, "p_ai", "sleep 30", 60, nil) // for job_kill
	seen := map[string]bool{}
	for _, r := range v.Requests {
		a := r.AIAction
		code := a["code"].(string)
		f := map[string]any{"t": r.T, "id": nextID(), "session_id": "s_1", "ai_action": a}
		switch r.T {
		case "exec":
			f["shell"], f["command"], f["run_as"], f["timeout_s"] = "powershell", "true", "user", 10
		case "job_start":
			f["job_id"], f["participant_id"], f["shell"], f["command"], f["run_as"], f["timeout_s"] = j1, "p_ai", "powershell", "true", "user", 10
		case "job_kill":
			f["job_id"] = j5
		case "screenshot":
			f["monitor"], f["transfer_id"] = 0, uuid.NewString()
		case "file_list":
			f["path"] = dir
		case "file_get":
			f["path"], f["transfer_id"], f["max_bytes"] = file, uuid.NewString(), 1000
		case "file_put":
			f["path"], f["transfer_id"], f["size"], f["sha256"] = filepath.Join(dir, "new.bin"), uuid.NewString(), 3, sha256Hex([]byte("abc"))
		case "indicator_place":
			f["corner"] = "top_left"
		case "clip_get":
		case "clip_set":
			f["text"] = "x"
		case "input":
			f["ev"] = []any{map[string]any{"k": "move", "x": 1, "y": 1}}
		default:
			t.Fatalf("no request for %q", r.T)
		}
		m.OnMessage(msg(t, f))
		seen[r.T] = true
		// wait for the answer first, so that the lines come in the order sent (input has none, a picture and an upload wait
		// for data that does not come)
		if r.T != "input" && r.T != "screenshot" && r.T != "file_put" {
			if res := up.waitRes(t, f["id"].(string)); res["ok"] != true {
				t.Fatalf("%s: %v", r.T, res)
			}
		}
		if r.T == "job_start" {
			waitFor(t, 5*time.Second, "the job's end", func() bool { return up.jobEvent(j1) != nil })
		}
		snap := waitSnap(t, h, "for "+r.T, func(s map[string]any) bool {
			p := past(s)
			// job_kill: the killed job (no action) leaves no line of its own
			return running(s) == nil && len(p) > 0 && p[0]["code"] == code
		})
		top := past(snap)[0]
		if top["count"] != float64(1) && r.T != "job_start" { // job_start repeats the exec's command line
			t.Errorf("%s: count = %v", r.T, top["count"])
		}
		if want, _ := a["file"].(string); want != "" && top["file"] != want {
			t.Errorf("%s: file = %v, want %q", r.T, top["file"], want)
		}
		if _, ok := top["note"]; ok {
			t.Errorf("%s: a past line keeps a note: %v", r.T, top)
		}
		if _, ok := top["who"]; ok {
			t.Errorf("%s: a name with one operator: %v", r.T, top)
		}
	}
	if len(seen) != 11 {
		t.Fatalf("request types covered: %v", seen)
	}
}

func TestAnUnknownCodeStillGivesALine(t *testing.T) {
	m, _, _, h := aiAlone(t)
	click(t, m, "s_1", aiAct("made_up_later", "p_ai"))
	waitCodes(t, h, "made_up_later")
}

func TestAMalformedActionIsServedAndShowsNothing(t *testing.T) {
	v := loadActionVectors(t)
	m, up, _, h := manualAndAI(t)
	for _, bad := range v.Bad {
		if res := clipSet(t, m, up, bad); res["ok"] != true {
			t.Fatalf("%v: the request was not served: %v", bad, res)
		}
	}
	clipSet(t, m, up, aiAct("write_clipboard", "p_ai"))
	snap := waitCodes(t, h, "write_clipboard")
	if past(snap)[0]["count"] != float64(1) {
		t.Fatalf("a malformed field was counted: %v", snap)
	}
}

func TestARefusedRequestShowsNothing(t *testing.T) {
	m, up, _, h := aiAlone(t)
	click(t, m, "s_other", aiAct("click", "p_ai")) // no such session
	m.OnMessage(msg(t, map[string]any{"t": "clip_set", "id": "bad1", "session_id": "s_1", "ai_action": aiAct("write_clipboard", "p_ai")}))
	if res := up.waitRes(t, "bad1"); res["ok"] != false {
		t.Fatalf("clip_set without text: %v", res)
	}
	m.OnMessage(msg(t, map[string]any{"t": "job_start", "id": "bad2", "session_id": "s_1", "job_id": "nope", "participant_id": "p_ai",
		"command": "true", "timeout_s": 5, "ai_action": aiAct("run_command", "p_ai")}))
	if res := up.waitRes(t, "bad2"); res["ok"] != false {
		t.Fatalf("job_start with a bad id: %v", res)
	}
	click(t, m, "s_1", aiAct("scroll", "p_ai"))
	waitCodes(t, h, "scroll")
}

// ---- commands ----

func TestExecRowBeginsAndEnds(t *testing.T) {
	m, up, l := newTest(t, granted)
	var ahead atomic.Int64
	m.now = func() time.Time { return time.Now().Add(time.Duration(ahead.Load())) }
	agreed(m)
	startAs(t, m, up, "s_1", "p_ai", "Boris", "ai")
	h := l.helper(0)
	began := time.Now().Unix()
	id := execReq(t, m, "sleep 1", 10, "cmd", "system", with(aiAct("run_command", "p_ai"), "note", "Installs the driver"))
	r := running(waitRunning(t, h, 1))
	if r["shell"] != "cmd" || r["run_as"] != "system" || r["note"] != "Installs the driver" || r["who"] != nil {
		t.Fatalf("running = %v", r)
	}
	ahead.Store(int64(time.Hour)) // the past line has the time of the start, not of the end
	if res := up.waitRes(t, id); res["ok"] != true {
		t.Fatalf("exec: %v", res)
	}
	click(t, m, "s_1", aiAct("click", "p_ai")) // the command's row ended before its answer
	snap := waitCodes(t, h, "click", "run_command")
	p := past(snap)[1]
	if p["shell"] != "cmd" || p["run_as"] != "system" || p["note"] != nil || math.Abs(p["at"].(float64)-float64(began)) > 5 {
		t.Fatalf("past = %v (began %d)", p, began)
	}
}

func TestExecTimeoutEndsTheRow(t *testing.T) {
	m, up, _, h := aiAlone(t)
	id := execReq(t, m, "sleep 20", 1, "powershell", "user", aiAct("run_command", "p_ai"))
	waitRunning(t, h, 1)
	up.waitRes(t, id)
	waitCodes(t, h, "run_command")
}

func TestJobRowEndsWithTheJob(t *testing.T) {
	for name, c := range map[string]struct {
		cmd     string
		timeout int
		kill    bool
	}{"exit": {"sleep 0.4", 30, false}, "timeout": {"sleep 30", 1, false}, "kill": {"sleep 30", 30, true}} {
		t.Run(name, func(t *testing.T) {
			m, up, _, h := aiAlone(t)
			jobAI(t, m, up, j1, "p_ai", c.cmd, c.timeout, aiAct("run_command", "p_ai"))
			if r := running(waitRunning(t, h, 1)); r["shell"] != "powershell" || r["run_as"] != "system" {
				t.Fatalf("running = %v", r)
			}
			if c.kill {
				killJob(t, m, up, j1, nil)
			}
			waitCodes(t, h, "run_command")
		})
	}
}

func TestOwnerLeavingEndsItsRowAndKeepsItsName(t *testing.T) {
	m, up, _, h := aiAlone(t)
	join(t, m, up, "p_ai2", "Vera", "ai")
	jobAI(t, m, up, j1, "p_ai2", "sleep 30", 60, aiAct("run_command", "p_ai2"))
	waitRunning(t, h, 1)
	leave(t, m, up, "p_ai2")
	snap := waitCodes(t, h, "run_command")
	// Vera's line must not be read as the one AI that is left
	if past(snap)[0]["who"] != "Vera" {
		t.Fatalf("past = %v", past(snap))
	}
}

func TestAPlaceThatLeftKeepsItsRunningExec(t *testing.T) {
	m, up, _, h := aiAlone(t)
	join(t, m, up, "p_ai2", "Vera", "ai")
	id := execReq(t, m, "sleep 1", 10, "powershell", "user", aiAct("run_command", "p_ai2"))
	waitRunning(t, h, 1)
	leave(t, m, up, "p_ai2")
	waitSnap(t, h, "naming Vera while her command runs", func(s map[string]any) bool {
		return running(s) != nil && reflect.DeepEqual(who(running(s)["who"]), []string{"Vera"})
	})
	up.waitRes(t, id)
	waitCodes(t, h, "run_command")
}

func TestSeveralCommandsAndTheNewestNote(t *testing.T) {
	m, up, _, h := aiAlone(t)
	join(t, m, up, "p_ai2", "Vera", "ai")
	jobAI(t, m, up, j1, "p_ai", "sleep 30", 60, with(aiAct("run_command", "p_ai"), "note", "first note"))
	jobAI(t, m, up, j2, "p_ai2", "sleep 30", 60, with(aiAct("run_command", "p_ai2"), "note", "second note"))
	r := running(waitRunning(t, h, 2))
	names := who(r["who"])
	if len(names) != 2 || r["note"] != "second note" || r["note_who"] != "Vera" || r["shell"] != nil || r["run_as"] != nil {
		t.Fatalf("running = %v", r)
	}
	jobAI(t, m, up, j3, "p_ai", "sleep 30", 60, aiAct("run_command", "p_ai")) // the newest has no note: none is shown
	r = running(waitRunning(t, h, 3))
	if r["note"] != nil || r["note_who"] != nil || len(who(r["who"])) != 2 {
		t.Fatalf("running = %v", r)
	}
	killJob(t, m, up, j3, nil)
	killJob(t, m, up, j2, nil)
	r = running(waitSnap(t, h, "back to the first", func(s map[string]any) bool {
		return running(s) != nil && running(s)["count"] == float64(1)
	}))
	if r["note"] != "first note" || r["shell"] != "powershell" || r["run_as"] != "system" {
		t.Fatalf("running = %v", r)
	}
}

func TestTwoPastLinesWhileACommandRunsAndThreeAfter(t *testing.T) {
	m, up, _, h := aiAlone(t)
	jobAI(t, m, up, j1, "p_ai", "sleep 30", 60, aiAct("run_command", "p_ai"))
	for _, c := range []string{"click", "type_text", "press_keys"} {
		click(t, m, "s_1", aiAct(c, "p_ai"))
	}
	waitSnap(t, h, "with two past lines", func(s map[string]any) bool {
		return running(s) != nil && reflect.DeepEqual(codes(s), []string{"press_keys", "type_text"})
	})
	killJob(t, m, up, j1, aiAct("stop_command", "p_ai"))
	snap := waitSnap(t, h, "after the end", func(s map[string]any) bool { return running(s) == nil })
	if len(past(snap)) != 3 {
		t.Fatalf("past = %v", past(snap))
	}
}

// ---- merging, cleaning, names ----

func TestRepeatsMergeAndThreeAreKept(t *testing.T) {
	m, _, _, h := aiAlone(t)
	steps := func(want []string, counts []float64) {
		t.Helper()
		waitSnap(t, h, fmt.Sprintf("%v %v", want, counts), func(s map[string]any) bool {
			got := []float64{}
			for _, e := range past(s) {
				got = append(got, e["count"].(float64))
			}
			return reflect.DeepEqual(codes(s), want) && reflect.DeepEqual(got, counts)
		})
	}
	for i := 0; i < 3; i++ {
		click(t, m, "s_1", aiAct("click", "p_ai"))
	}
	steps([]string{"click"}, []float64{3})
	click(t, m, "s_1", aiAct("type_text", "p_ai"))
	click(t, m, "s_1", aiAct("click", "p_ai"))
	steps([]string{"click", "type_text", "click"}, []float64{1, 1, 3})
	click(t, m, "s_1", aiAct("press_keys", "p_ai"))
	steps([]string{"press_keys", "click", "type_text"}, []float64{1, 1, 1})
	// another file is another line
	click(t, m, "s_1", with(aiAct("get_file", "p_ai"), "file", "a.txt"))
	click(t, m, "s_1", with(aiAct("get_file", "p_ai"), "file", "b.txt"))
	steps([]string{"get_file", "get_file", "press_keys"}, []float64{1, 1, 1})
	for i := 0; i < 1005; i++ {
		click(t, m, "s_1", aiAct("scroll", "p_ai"))
	}
	waitSnap(t, h, "count capped", func(s map[string]any) bool {
		return len(past(s)) > 0 && past(s)[0]["code"] == "scroll" && past(s)[0]["count"] == float64(999)
	})
}

func TestThePCCleansTheTextAgain(t *testing.T) {
	m, up, _, h := aiAlone(t)
	click(t, m, "s_1", with(aiAct("get_file", "p_ai"), "file", "x\u202e\u201cy\u201d.txt"))
	snap := waitCodes(t, h, "get_file")
	if got := past(snap)[0]["file"]; got != "x'y'.txt" {
		t.Fatalf("file = %+q", got)
	}
	click(t, m, "s_1", with(aiAct("send_file", "p_ai"), "file", "quarterly-report-for-the-accounting-department-2026.xlsx"))
	snap = waitCodes(t, h, "send_file", "get_file")
	if got := past(snap)[0]["file"]; got != "quarterly-report-for-th\u2026rtment-2026.xlsx" {
		t.Fatalf("file = %+q", got)
	}
	for note, want := range map[string]any{
		"  hi \u202e there ":      "hi there",
		"see https://example.com": nil,
		strings.Repeat("x", 81):   nil,
		"call 1234567":            nil,
	} {
		id := execReq(t, m, "sleep 0.7", 10, "powershell", "user", with(aiAct("run_command", "p_ai"), "note", note))
		r := running(waitSnap(t, h, "running "+note, func(s map[string]any) bool { return running(s) != nil }))
		if r["note"] != want {
			t.Errorf("note %+q shown as %v", note, r["note"])
		}
		up.waitRes(t, id)
		waitSnap(t, h, "ended", func(s map[string]any) bool { return running(s) == nil })
	}
}

func TestNamesOnlyWhenNeeded(t *testing.T) {
	m, up, _, h := aiAlone(t)
	click(t, m, "s_1", aiAct("click", "p_ai"))
	if p := past(waitCodes(t, h, "click")); p[0]["who"] != nil {
		t.Fatalf("one operator: %v", p)
	}
	join(t, m, up, "p_human", "Ivan Petrov", "manual")
	waitSnap(t, h, "named with two operators", func(s map[string]any) bool {
		return len(past(s)) == 1 && past(s)[0]["who"] == "Boris"
	})
	leave(t, m, up, "p_human")
	waitSnap(t, h, "unnamed again", func(s map[string]any) bool { return len(past(s)) == 1 && past(s)[0]["who"] == nil })
}

func TestTheLastAILeavingClearsTheLog(t *testing.T) {
	m, up, _, h := manualAndAI(t)
	jobAI(t, m, up, j1, "p_ai", "sleep 30", 60, aiAct("run_command", "p_ai"))
	click(t, m, "s_1", aiAct("click", "p_ai"))
	waitRunning(t, h, 1)
	leave(t, m, up, "p_ai")
	waitFor(t, 2*time.Second, "rows gone", func() bool { _, ok := lastShow(t, h)["ai_actions"]; return !ok })
	waitFor(t, 5*time.Second, "the job's end", func() bool { return up.jobEvent(j1) != nil })
	join(t, m, up, "p_ai2", "Vera", "ai")
	waitFor(t, 2*time.Second, "rows again", func() bool { return lastShow(t, h)["ai_actions"] == true })
	waitCodes(t, h) // an empty log
	click(t, m, "s_1", aiAct("click", "p_ai2"))
	waitCodes(t, h, "click") // and the late end of the cleared command added nothing
}

// ---- a new helper, another user ----

func TestANewHelperGetsTheState(t *testing.T) {
	m, _, l, h := aiAlone(t)
	click(t, m, "s_1", aiAct("click", "p_ai"))
	waitCodes(t, h, "click")
	h.Close()
	waitFor(t, 3*time.Second, "respawned helper", func() bool { h2 := l.helper(1); return h2 != nil && h2.hasSent("indicator_actions") })
	h2 := l.helper(1)
	waitCodes(t, h2, "click")
	types := h2.sentTypes()
	if indexOf(types, "indicator_show") > indexOf(types, "indicator_actions") {
		t.Fatalf("the state came before the rows: %v", types)
	}
	if lastShow(t, h2)["ai_actions"] != true {
		t.Fatalf("show = %v", lastShow(t, h2))
	}
}

func indexOf(list []string, s string) int {
	for i, x := range list {
		if x == s {
			return i
		}
	}
	return len(list)
}

func startLogonAI(t *testing.T, m *Manager, up *fakeUp) {
	t.Helper()
	m.OnMessage(msg(t, map[string]any{"t": "session_start", "id": "r1", "session_id": "s_1", "kind": "ai", "mode": "no_prompt",
		"logon": true, "participant_id": "p_ai", "operator": map[string]any{"name": "Boris"}, "purpose": "x", "consent_timeout_s": 1}))
	if res := up.waitRes(t, "r1"); res["ok"] != true {
		t.Fatalf("start: %v", res)
	}
}

func newest(l *fakeConsoleTL) *fakeHelper { return l.helper(l.launches() - 1) }

// logOff takes the console user of Windows session 2 away: the logon screen comes up as session 7.
func logOff(t *testing.T, m *Manager, up *fakeUp, l *fakeConsoleTL) {
	t.Helper()
	l.setUsers()
	l.setConsole(7, true)
	l.setGone(2)
	m.SessionEvent(EvLogoff, 2)
	waitTarget(t, up, 7, "logon")
}

func signIn(t *testing.T, m *Manager, up *fakeUp, l *fakeConsoleTL, win uint32, tail string) {
	t.Helper()
	l.setUsers(lw(win, tail, `EXAMPLE\u`+tail, winusers.StateActive, false))
	m.SessionEvent(EvLogon, win)
	waitFor(t, 3*time.Second, "the pin of the user who signed in", func() bool {
		m.mu.Lock()
		defer m.mu.Unlock()
		s := curSess(m)
		return s != nil && s.targetSID == tsid+tail
	})
}

func TestAnotherUserNeverReadsTheLines(t *testing.T) {
	aaron := func(t *testing.T) (*Manager, *fakeUp, *fakeConsoleTL) {
		m, up, l := newLogonTest(t, grantedNoPrompt)
		agreed(m)
		l.setConsole(2, true)
		// locked: a logon start refuses an unlocked user at the console (someone_present)
		l.setUsers(lw(2, "1001", `EXAMPLE\aaron`, winusers.StateActive, true))
		startLogonAI(t, m, up)
		click(t, m, "s_1", with(aiAct("get_file", "p_ai"), "file", "aaron.txt"))
		waitCodes(t, newest(l), "get_file")
		return m, up, l
	}
	t.Run("A to B", func(t *testing.T) {
		m, up, l := aaron(t)
		signIn(t, m, up, l, 2, "1002")
		waitCodes(t, newest(l))
	})
	t.Run("A to the logon screen to B", func(t *testing.T) {
		m, up, l := aaron(t)
		logOff(t, m, up, l)
		waitCodes(t, newest(l), "get_file") // nobody is there: the lines stay
		signIn(t, m, up, l, 7, "1002")
		waitCodes(t, newest(l))
	})
	t.Run("A to the logon screen to A", func(t *testing.T) {
		m, up, l := aaron(t)
		logOff(t, m, up, l)
		signIn(t, m, up, l, 7, "1001")
		click(t, m, "s_1", aiAct("click", "p_ai"))
		waitCodes(t, newest(l), "click", "get_file")
	})
	t.Run("the logon screen to the first user", func(t *testing.T) {
		m, up, l := newLogonTest(t, grantedNoPrompt)
		agreed(m)
		l.setUsers()
		startLogonAI(t, m, up)
		click(t, m, "s_1", aiAct("type_text", "p_ai"))
		waitCodes(t, newest(l), "type_text")
		signIn(t, m, up, l, 3, "1001")
		click(t, m, "s_1", aiAct("click", "p_ai"))
		waitCodes(t, newest(l), "click", "type_text")
	})
}

// ---- isolation ----

func TestTwoSessionsKeepTheirOwnLines(t *testing.T) {
	m, up, l := newParTest(t, 4)
	agreed(m)
	for i, sid := range []string{"s_1", "s_2"} {
		win := uint32(2 + i)
		m.OnMessage(msg(t, map[string]any{"t": "session_start", "id": "r_" + sid, "session_id": sid, "kind": "ai", "mode": "ask",
			"participant_id": "p_" + sid, "operator": map[string]any{"name": "Boris"}, "purpose": "x", "consent_timeout_s": 1,
			"target": parTarget(win), "stream": i + 1}))
		if res := up.waitRes(t, "r_"+sid); res["ok"] != true {
			t.Fatalf("start %s: %v", sid, res)
		}
	}
	click(t, m, "s_1", aiAct("click", "p_s_1"))
	click(t, m, "s_2", aiAct("scroll", "p_s_2"))
	click(t, m, "s_2", aiAct("click", "p_s_1")) // a place of the other session
	for sid, want := range map[string]string{"s_1": "click", "s_2": "scroll"} {
		h := l.h(sid)
		waitFor(t, 3*time.Second, sid+" line", func() bool {
			all := h.of("indicator_actions")
			return len(all) > 0 && reflect.DeepEqual(codes(all[len(all)-1]), []string{want})
		})
		time.Sleep(100 * time.Millisecond)
		for _, snap := range h.of("indicator_actions") {
			for _, c := range codes(snap) {
				if c != want {
					t.Fatalf("%s shows the other session's line: %v", sid, snap)
				}
			}
		}
	}
}

// stuckHelper never returns from a Send of indicator_actions until it is released.
type stuckHelper struct {
	*fakeHelper
	release chan struct{}
	stuck   *atomic.Int32
}

func (h stuckHelper) Send(v any) error {
	b, _ := json.Marshal(v)
	if strings.Contains(string(b), `"indicator_actions"`) {
		h.stuck.Add(1)
		<-h.release
	}
	return h.fakeHelper.Send(v)
}

type stuckLauncher struct {
	*fakeLauncher
	release chan struct{}
	stuck   atomic.Int32
}

func (l *stuckLauncher) Launch(ctx context.Context, sid string) (Helper, error) {
	h, err := l.fakeLauncher.Launch(ctx, sid)
	if err != nil {
		return nil, err
	}
	return stuckHelper{h.(*fakeHelper), l.release, &l.stuck}, nil
}

func TestAStuckActionsSendHoldsNothingElse(t *testing.T) {
	up := newFakeUp()
	l := &stuckLauncher{fakeLauncher: &fakeLauncher{scripts: []script{granted}}, release: make(chan struct{})}
	m := New(up, l, testTimeouts, t.Logf)
	t.Cleanup(m.Close)
	var once sync.Once
	t.Cleanup(func() { once.Do(func() { close(l.release) }) }) // before Close
	agreed(m)
	startAs(t, m, up, "s_1", "p_ai", "Boris", "ai")
	h := l.helper(0)
	click(t, m, "s_1", aiAct("click", "p_ai"))
	waitFor(t, 3*time.Second, "the send to stick", func() bool { return l.stuck.Load() > 0 })
	ev := msg(t, map[string]any{"t": "input", "session_id": "s_1", "ev": []any{map[string]any{"k": "move", "x": 2, "y": 2}},
		"ai_action": aiAct("scroll", "p_ai")})
	done := make(chan struct{})
	go func() { // the link's read goroutine
		for i := 0; i < 100; i++ {
			m.OnMessage(ev)
		}
		close(done)
	}()
	select {
	case <-done:
	case <-time.After(3 * time.Second):
		t.Fatal("input waits for the actions")
	}
	if n := len(h.sentOf("input")); n != 101 {
		t.Fatalf("input reached the helper %d times", n)
	}
	if res := up.waitRes(t, execReq(t, m, "true", 10, "powershell", "user", aiAct("run_command", "p_ai"))); res["ok"] != true {
		t.Fatalf("exec: %v", res)
	}
	if n := l.stuck.Load(); n != 1 {
		t.Fatalf("%d sends under way: one goroutine sends the actions", n)
	}
	once.Do(func() { close(l.release) })
	waitCodes(t, h, "run_command", "scroll", "click") // what was kicked meanwhile is one state, the newest
}

func TestActionsAndOperatorsAtOnce(t *testing.T) {
	m, up, _, h := manualAndAI(t)
	ev := msg(t, map[string]any{"t": "input", "session_id": "s_1", "ev": []any{map[string]any{"k": "move", "x": 1, "y": 1}},
		"ai_action": aiAct("click", "p_ai")})
	var wg sync.WaitGroup
	for i := 0; i < 4; i++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			for j := 0; j < 100; j++ {
				m.OnMessage(ev)
			}
		}()
	}
	for i := 0; i < 5; i++ {
		join(t, m, up, "p_ai2", "Vera", "ai")
		id := execReq(t, m, "true", 10, "powershell", "user", aiAct("run_command", "p_ai2"))
		leave(t, m, up, "p_ai2")
		up.waitRes(t, id)
	}
	wg.Wait()
	click(t, m, "s_1", aiAct("scroll", "p_ai"))
	waitSnap(t, h, "the newest state", func(s map[string]any) bool {
		return running(s) == nil && len(past(s)) > 0 && past(s)[0]["code"] == "scroll"
	})
}
