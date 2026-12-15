// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package quick

import (
	"encoding/base64"
	"errors"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"testing"
	"time"

	"github.com/abt-nz/it-support/daemon/core"
	"github.com/abt-nz/it-support/daemon/helper"

	"github.com/abt-nz/it-support/daemon/brand"
)

const sid = "s_0123456789abcdef0123"

// activeSession runs a quick relay + exe up to an active no_prompt session (stub helper backend).
func activeSession(t *testing.T, r *fakeRelay, mut func(*Options)) (*runHandle, *rconn) {
	t.Helper()
	h := r.startRun(t, mut)
	rc := r.nextConn()
	res := rc.startSession(t, "r1", sid, "no_prompt")
	if res["ok"] != true || res["consent"] != "not_required" {
		t.Fatalf("session_start res = %v\nlog:\n%s", res, strings.Join(h.log.Lines(), "\n"))
	}
	return h, rc
}

func TestQuickEnrollBodyShape(t *testing.T) {
	r := newFakeRelay(t)
	h := r.startRun(t, nil)
	rc := r.nextConn()
	bodies := r.enrollBodies()
	if len(bodies) != 1 {
		t.Fatalf("want exactly 1 enroll, got %d", len(bodies))
	}
	b := bodies[0]
	keys := make([]string, 0, len(b))
	for k := range b {
		keys = append(keys, k)
	}
	sort.Strings(keys)
	if got := strings.Join(keys, ","); got != "daemon_pubkey,daemon_version,hostname,os,quick_ticket" {
		t.Fatalf("enroll body keys = %s (no install_key, no machine_id allowed)", got)
	}
	if b["quick_ticket"] != r.ticket {
		t.Fatalf("quick_ticket = %v", b["quick_ticket"])
	}
	if b["daemon_version"] != core.Version {
		t.Fatalf("daemon_version = %v, want %s", b["daemon_version"], core.Version)
	}
	if hn, _ := b["hostname"].(string); hn == "" {
		t.Fatal("empty hostname")
	}
	if o, _ := b["os"].(map[string]any); o == nil || o["name"] == "" {
		t.Fatalf("os = %v", b["os"])
	}
	pk, err := base64.StdEncoding.DecodeString(b["daemon_pubkey"].(string))
	if err != nil || len(pk) != 32 {
		t.Fatalf("daemon_pubkey is not a base64 ed25519 key: %v", b["daemon_pubkey"])
	}
	// hello carries the elevated flag (quick only) and the PC identity of this process
	if _, ok := rc.hello["elevated"].(bool); !ok {
		t.Fatalf("hello.elevated missing or not a bool: %v", rc.hello)
	}
	if rc.hello["pc_id"] != r.pcID {
		t.Fatalf("hello.pc_id = %v", rc.hello["pc_id"])
	}
	_ = h
}

func TestEphemeralKeyPerRun(t *testing.T) {
	// two runs (two relays) must not share a device key: nothing is persisted between runs
	var keys []string
	for i := 0; i < 2; i++ {
		r := newFakeRelay(t)
		r.startRun(t, nil)
		r.nextConn()
		keys = append(keys, r.enrollBodies()[0]["daemon_pubkey"].(string))
	}
	if keys[0] == keys[1] {
		t.Fatal("two quick runs enrolled with the same device key")
	}
}

func TestWindowNamesOperatorBeforeAnyNetworkCall(t *testing.T) {
	r := newFakeRelay(t)
	var textAtOpen string
	var pathsAtOpen []string
	r.startRunTrailer(t, r.trailer("Мария Оператор"), func(o *Options) {
		o.NewWindow = func(text string) (helper.QuickWindow, error) {
			textAtOpen, pathsAtOpen = text, r.seenPaths()
			return newTestWindow(text), nil
		}
	})
	r.nextConn()
	if !strings.Contains(textAtOpen, "Мария Оператор") {
		t.Fatalf("first window text %q does not name the operator", textAtOpen)
	}
	if len(pathsAtOpen) != 0 {
		t.Fatalf("network contacted before the window was up: %v", pathsAtOpen)
	}
}

func TestNoWindowNoRun(t *testing.T) {
	r := newFakeRelay(t)
	h := r.startRun(t, func(o *Options) {
		o.NewWindow = func(string) (helper.QuickWindow, error) { return nil, errors.New("no desktop") }
	})
	if code := h.result(t, 5*time.Second); code != 1 {
		t.Fatalf("exit %d, want 1", code)
	}
	if p := r.seenPaths(); len(p) != 0 {
		t.Fatalf("a run without a window contacted the relay: %v", p)
	}
}

func TestInsecureEnrollURLRefusedWithoutContact(t *testing.T) {
	for _, u := range []string{"http://203.0.113.7/support", "ftp://203.0.113.7/support", "ws://203.0.113.7/support"} {
		t.Run(u, func(t *testing.T) {
			r := newFakeRelay(t)
			tr := r.trailer("Anna")
			tr.EnrollURL = u
			h := r.startRunTrailer(t, tr, func(o *Options) { o.AllowInsecure = false })
			if code := h.result(t, 5*time.Second); code != 1 {
				t.Fatalf("exit %d, want 1", code)
			}
			if got := h.win(t).last(); got != helper.Current().QuickNoRelay {
				t.Fatalf("last window text = %q", got)
			}
			if len(r.enrollBodies()) != 0 {
				t.Fatal("enrolled against a refused URL")
			}
		})
	}
}

func TestBadTicketExitsAtOnceNoRetry(t *testing.T) {
	r := newFakeRelay(t)
	tr := r.trailer("Anna")
	tr.Ticket = "qk_wrong"
	h := r.startRunTrailer(t, tr, nil)
	if code := h.result(t, 5*time.Second); code != 1 {
		t.Fatalf("exit %d, want 1\n%s", code, strings.Join(h.log.Lines(), "\n"))
	}
	if got := h.win(t).last(); got != helper.Current().QuickBadTicket {
		t.Fatalf("last window text = %q, want %q", got, helper.Current().QuickBadTicket)
	}
	if !r.noConn(100 * time.Millisecond) {
		t.Fatal("a tunnel was opened with a bad ticket")
	}
	if n := len(r.enrollBodies()); n != 1 {
		t.Fatalf("%d enroll attempts, want exactly 1 (no 30-minute wait, no retry)", n)
	}
}

func TestSpentTicketExits(t *testing.T) {
	r := newFakeRelay(t)
	h1 := r.startRun(t, nil)
	rc := r.nextConn()
	rc.revoke() // first run is over
	if code := h1.result(t, 10*time.Second); code != 0 {
		t.Fatalf("first run exit %d", code)
	}
	// the same exe file launched again: the ticket is spent
	h2 := r.startRun(t, nil)
	if code := h2.result(t, 5*time.Second); code != 1 {
		t.Fatalf("second run exit %d, want 1", code)
	}
	if got := h2.win(t).last(); got != helper.Current().QuickBadTicket {
		t.Fatalf("second run window = %q", got)
	}
	if !r.noConn(100 * time.Millisecond) {
		t.Fatal("second run opened a tunnel")
	}
}

func TestRelayWithoutQuickSupportIsRefused(t *testing.T) {
	r := newFakeRelay(t)
	r.omitQuick = true // an old relay: 200 but no quick:true
	h := r.startRun(t, nil)
	if code := h.result(t, 5*time.Second); code != 1 {
		t.Fatalf("exit %d, want 1", code)
	}
	if got := h.win(t).last(); got != helper.Current().QuickNoRelay {
		t.Fatalf("window = %q", got)
	}
	if !r.noConn(100 * time.Millisecond) {
		t.Fatal("tunnel opened although the relay did not confirm quick enrollment")
	}
}

func TestTransientEnrollErrorIsRetriedNotTerminal(t *testing.T) {
	r := newFakeRelay(t)
	r.enrollStatus, r.enrollError = 503, "capacity"
	h := r.startRun(t, nil)
	deadline := time.After(6 * time.Second)
	for len(r.enrollBodies()) < 2 {
		select {
		case <-deadline:
			t.Fatalf("a 503 was not retried (attempts: %d)", len(r.enrollBodies()))
		case <-time.After(50 * time.Millisecond):
		}
	}
	select {
	case code := <-h.done:
		t.Fatalf("the run exited (%d) on a transient error", code)
	default:
	}
}

func TestSessionOpensNoPromptWithoutConsentDialog(t *testing.T) {
	r := newFakeRelay(t)
	h, _ := activeSession(t, r, nil)
	w := h.win(t)
	waitUntil(t, 5*time.Second, "window names the operator", func() bool {
		return w.sawText(helper.IndicatorBody([]helper.IndicatorOperator{{Name: "Anna Operator"}}))
	})
	if !w.sawText(helper.QuickConnectingText("Anna Operator")) {
		t.Fatalf("history %v", w.history())
	}
}

func TestSecondSessionStartIsBusy(t *testing.T) {
	r := newFakeRelay(t)
	_, rc := activeSession(t, r, nil)
	res := rc.startSession(t, "r2", "s_other0123456789abcd", "no_prompt")
	if res["ok"] != false || res["error"] != "busy" {
		t.Fatalf("second session_start res = %v, want busy", res)
	}
	// the first session is untouched
	ex := execRes(t, rc, "e1", map[string]any{"command": "echo still-here", "run_as": "user"})
	if ex["ok"] != true {
		t.Fatalf("session broken by the refused second start: %v", ex)
	}
}

func execRes(t *testing.T, rc *rconn, id string, f map[string]any) map[string]any {
	t.Helper()
	m := map[string]any{"t": "exec", "id": id, "session_id": sid, "shell": "powershell", "timeout_s": 20}
	for k, v := range f {
		m[k] = v
	}
	rc.send(m)
	return rc.waitRes(t, id)
}

func TestExecRunsAsUserAndRefusesSystem(t *testing.T) {
	r := newFakeRelay(t)
	_, rc := activeSession(t, r, nil)

	sys := execRes(t, rc, "e1", map[string]any{"command": "echo SHOULD-NOT-RUN", "run_as": "system"})
	if sys["ok"] != false {
		t.Fatalf("run_as=system was accepted: %v", sys)
	}
	if e, _ := sys["error"].(string); !strings.HasPrefix(e, "bad_request") || !strings.Contains(e, "run_as=system") {
		t.Fatalf("refusal text = %q", e)
	}
	if _, has := sys["stdout"]; has {
		t.Fatalf("a refused exec produced output: %v", sys)
	}

	for name, f := range map[string]map[string]any{
		"user":    {"command": "echo hello-quick", "run_as": "user"},
		"default": {"command": "echo hello-quick"},
	} {
		res := execRes(t, rc, "e_"+name, f)
		if res["ok"] != true || res["exit_code"] != float64(0) || !strings.Contains(res["stdout"].(string), "hello-quick") {
			t.Fatalf("exec %s = %v", name, res)
		}
	}
}

func TestWindowCloseDuringSessionIsClientAbort(t *testing.T) {
	r := newFakeRelay(t)
	h, rc := activeSession(t, r, nil)
	h.win(t).Close()
	ended := rc.wait(t, 10*time.Second, "session_ended", func(m map[string]any) bool { return m["t"] == "session_ended" })
	if ended["by"] != "client_abort" || ended["session_id"] != sid {
		t.Fatalf("session_ended = %v", ended)
	}
	if code := h.result(t, 10*time.Second); code != 0 {
		t.Fatalf("exit %d", code)
	}
	if !rc.closedWithin(5 * time.Second) {
		t.Fatal("tunnel left open after the exe exited")
	}
	if !r.noConn(1500 * time.Millisecond) {
		t.Fatal("the exe reconnected after an abort")
	}
}

func TestCtrlCDuringSessionIsClientAbort(t *testing.T) {
	r := newFakeRelay(t)
	h, rc := activeSession(t, r, nil)
	h.cancel()
	ended := rc.wait(t, 10*time.Second, "session_ended", func(m map[string]any) bool { return m["t"] == "session_ended" })
	if ended["by"] != "client_abort" {
		t.Fatalf("session_ended = %v", ended)
	}
	if code := h.result(t, 10*time.Second); code != 0 {
		t.Fatalf("exit %d", code)
	}
}

func TestWindowCloseBeforeSessionExitsCleanly(t *testing.T) {
	r := newFakeRelay(t)
	h := r.startRun(t, nil)
	rc := r.nextConn()
	h.win(t).Close()
	if code := h.result(t, 10*time.Second); code != 0 {
		t.Fatalf("exit %d", code)
	}
	if !rc.closedWithin(5 * time.Second) {
		t.Fatal("tunnel left open")
	}
}

func TestRevokedByRelayEndsTheRun(t *testing.T) {
	r := newFakeRelay(t)
	h, rc := activeSession(t, r, nil)
	rc.revoke() // what the relay does after ANY end of the session
	if code := h.result(t, 10*time.Second); code != 0 {
		t.Fatalf("exit %d\n%s", code, strings.Join(h.log.Lines(), "\n"))
	}
	if got := h.win(t).last(); got != helper.Current().QuickEndedText {
		t.Fatalf("final window text = %q", got)
	}
	if !r.noConn(1500 * time.Millisecond) {
		t.Fatal("the exe reconnected after reject{revoked}")
	}
}

func TestRevokedAtHandshakeEndsTheRun(t *testing.T) {
	r := newFakeRelay(t)
	r.revokeNow = true
	h := r.startRun(t, nil)
	if code := h.result(t, 10*time.Second); code != 0 {
		t.Fatalf("exit %d", code)
	}
	if !r.noConn(1200 * time.Millisecond) {
		t.Fatal("reconnected after revoked")
	}
}

func TestRelayStopThenRevokeEndsQuickly(t *testing.T) {
	r := newFakeRelay(t)
	h, rc := activeSession(t, r, func(o *Options) { o.EndGrace = 30 * time.Second })
	rc.send(map[string]any{"t": "session_stop", "session_id": sid, "reason": "close"})
	rc.revoke()
	if code := h.result(t, 10*time.Second); code != 0 {
		t.Fatalf("exit %d", code)
	}
}

// If the relay stops the session but the revoke never arrives, the exe closes the tunnel itself after
// the grace period instead of idling forever.
func TestSessionEndWithoutRevokeStillExits(t *testing.T) {
	r := newFakeRelay(t)
	h, rc := activeSession(t, r, nil) // EndGrace 400ms
	rc.send(map[string]any{"t": "session_stop", "session_id": sid, "reason": "close"})
	if code := h.result(t, 10*time.Second); code != 0 {
		t.Fatalf("exit %d", code)
	}
	if !rc.closedWithin(5 * time.Second) {
		t.Fatal("tunnel left open")
	}
	if got := h.win(t).last(); got != helper.Current().QuickEndedText {
		t.Fatalf("window = %q", got)
	}
}

func TestTunnelLossEndsTheRun(t *testing.T) {
	r := newFakeRelay(t)
	h, rc := activeSession(t, r, nil)
	r.mu.Lock()
	r.revokeNow = true // the relay revokes at once (its tunnel_lost end), so a reconnect gets reject{revoked}
	r.mu.Unlock()
	_ = rc.c.Close() // abrupt drop, no close frame
	if code := h.result(t, 15*time.Second); code != 0 {
		t.Fatalf("exit %d\n%s", code, strings.Join(h.log.Lines(), "\n"))
	}
}

func TestNoUpdateNeverContactsDist(t *testing.T) {
	r := newFakeRelay(t)
	r.welcomeHint = true // welcome.update names a newer version: a service daemon would fetch the manifest
	h, rc := activeSession(t, r, nil)
	execRes(t, rc, "e1", map[string]any{"command": "true"})
	time.Sleep(1500 * time.Millisecond) // an updater would have polled by now
	rc.revoke()
	h.result(t, 10*time.Second)
	for _, p := range r.seenPaths() {
		if p != "/support/enroll" && p != "/support/tunnel" {
			t.Fatalf("the quick exe contacted %q; all paths: %v", p, r.seenPaths())
		}
	}
}

// Quick mode writes NOTHING: no state dir, no log file, no key, no sealed install key, no temp files.
func TestQuickWritesNoFiles(t *testing.T) {
	root := t.TempDir()
	dirs := map[string]string{}
	for _, n := range []string{"home", "cfg", "cache", "data", "state", "tmp", "cwd", "programdata", "appdata", "localappdata"} {
		d := filepath.Join(root, n)
		if err := os.Mkdir(d, 0o700); err != nil {
			t.Fatal(err)
		}
		dirs[n] = d
	}
	t.Setenv("HOME", dirs["home"])
	t.Setenv("USERPROFILE", dirs["home"])
	t.Setenv("XDG_CONFIG_HOME", dirs["cfg"])
	t.Setenv("XDG_CACHE_HOME", dirs["cache"])
	t.Setenv("XDG_DATA_HOME", dirs["data"])
	t.Setenv("XDG_STATE_HOME", dirs["state"])
	t.Setenv("TMPDIR", dirs["tmp"])
	t.Setenv("ProgramData", dirs["programdata"])
	t.Setenv("APPDATA", dirs["appdata"])
	t.Setenv("LOCALAPPDATA", dirs["localappdata"])
	t.Setenv(brand.EnvName("STATE_DIR"), filepath.Join(root, "custom-state"))
	t.Chdir(dirs["cwd"])

	r := newFakeRelay(t)
	h, rc := activeSession(t, r, nil)
	execRes(t, rc, "e1", map[string]any{"command": "echo hi", "run_as": "user"})
	rc.revoke()
	h.result(t, 10*time.Second)

	var found []string
	_ = filepath.WalkDir(root, func(p string, d os.DirEntry, err error) error {
		if err == nil && p != root {
			if rel, _ := filepath.Rel(root, p); !isTopDir(rel) {
				found = append(found, rel)
			}
		}
		return nil
	})
	if len(found) != 0 {
		t.Fatalf("quick mode wrote to disk: %v", found)
	}
	if _, err := os.Stat(filepath.Join(root, "custom-state")); err == nil {
		t.Fatal("the state dir was created")
	}
}

func isTopDir(rel string) bool {
	return !strings.Contains(rel, string(filepath.Separator)) && rel != "custom-state"
}

func TestLogsStayInMemory(t *testing.T) {
	r := newFakeRelay(t)
	h, rc := activeSession(t, r, nil)
	rc.revoke()
	h.result(t, 10*time.Second)
	lines := h.log.Lines()
	if len(lines) == 0 {
		t.Fatal("no log lines kept in the ring")
	}
	// the ticket is a secret: it must not be logged
	for _, l := range lines {
		if strings.Contains(l, r.ticket) {
			t.Fatalf("ticket leaked into the log: %s", l)
		}
	}
}

func TestRingLog(t *testing.T) {
	l := NewRingLog(3)
	for _, s := range []string{"a", "b", "c", "d", "e"} {
		l.Logf("%s", s)
	}
	got := l.Lines()
	if len(got) != 3 || !strings.HasSuffix(got[0], " c") || !strings.HasSuffix(got[2], " e") {
		t.Fatalf("ring = %v", got)
	}
	if n := len(NewRingLog(0).lines); n != 1 {
		t.Fatalf("ring of 0 has %d slots", n)
	}
}

func waitUntil(t *testing.T, d time.Duration, what string, pred func() bool) {
	t.Helper()
	end := time.Now().Add(d)
	for time.Now().Before(end) {
		if pred() {
			return
		}
		time.Sleep(10 * time.Millisecond)
	}
	t.Fatalf("timed out waiting for %s", what)
}
