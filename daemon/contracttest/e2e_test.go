// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build !windows

package contracttest

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"strings"
	"sync"
	"sync/atomic"
	"syscall"
	"testing"
	"time"

	"github.com/abt-nz/it-support/daemon/brand"
)

// End to end: the real relay (python, uvicorn, server/) and the real linux daemon
// build (headless: helper stub with auto-consent). The relay is driven the way the agent drives it, through
// its MCP endpoint, exactly as the relay's own tests do. Skipped when python3, the relay's packages or the go
// toolchain are absent, or the relay does not give the stub installer; with IT_SUPPORT_TEST_REQUIRE_RELAY=1 (CI)
// each of these is a failure.
//
// ffmpeg and wixl are replaced by tiny shell scripts (the host has neither), like the relay's own harness does.

const (
	op1 = "11111111-1111-4111-8111-111111111111"
	op2 = "22222222-2222-4222-8222-222222222222"
)

const relayLauncher = `
import sys, socket, threading, time, stat, json, hashlib, base64, struct
from pathlib import Path
tmp, port = Path(sys.argv[1]), int(sys.argv[2])
public_port = int(sys.argv[3])  # the port in public_url: the relay's own, or that of a proxy in front of it
from it_support import app as srv
from it_support.auth import AuthStore
from it_support.cli import relay_server, server_config
from it_support.config import Settings

NAMES = {"11111111-1111-4111-8111-111111111111": "Ivan Operator", "22222222-2222-4222-8222-222222222222": "Petr Second"}

def script(p, body):
    p.write_text("#!/bin/sh\n" + body); p.chmod(p.stat().st_mode | stat.S_IEXEC); return str(p)

storage = tmp / "storage"; storage.mkdir()
data = tmp / "data"; data.mkdir(); dist = tmp / "dist"; dist.mkdir(); viewer = tmp / "viewer"; viewer.mkdir()
(viewer / "index.html").write_text("<html>viewer</html>")
wxs = tmp / "support.wxs"; wxs.write_text("<Wix/>")
exe = dist / "it-support.exe"; exe.write_bytes(b"MZfake-binary" + "VS_VERSION_INFO\0".encode("utf-16-le") + b"\0\0" + struct.pack("<4I", 0xFEEF04BD, 0x10000, 26 << 16 | 11, 10 << 16 | 1718))  # VERSIONINFO: the MSI builder needs a file version
(dist / "manifest.json").write_text(json.dumps({"version": "261101-20261110-e2e", "artifacts": [{"os": "windows", "arch": "amd64",
    "file": "it-support.exe", "sha256": hashlib.sha256(exe.read_bytes()).hexdigest(), "size": exe.stat().st_size}]}))
(dist / "manifest.sig").write_text(base64.b64encode(b"\0" * 64).decode())
ffmpeg = script(tmp / "ffmpeg", 'for a; do last="$a"; done\ncat > "$last"\n')
wixl = script(tmp / "wixl", 'for a; do last="$a"; done\ncp "$last" ' + str(tmp / "wixl.source") + '\nwhile [ $# -gt 0 ]; do case "$1" in -o|--output) o="$2";; esac; shift; done\n[ -n "$o" ] && echo MSI > "$o"\nexit 0\n')
cfg = Settings(instance_id="1901", storage_dir=storage, data_dir=data, dist_dir=dist, viewer_dir=viewer, wxs_path=wxs,
               public_url="http://127.0.0.1:%d" % public_port, ffmpeg=ffmpeg, wixl=wixl,
               consent_timeout_s=5.0, open_wait_s=20.0, recorder_interval_s=0.1, recorder_keepalive_s=0.3, stream_start_s=10.0,
               op_timeout_s=10.0, hello_timeout_s=5.0, proof_timeout_s=3.0, watchdog_s=0.3)

auth = AuthStore(data / "auth.sqlite3")
tokens = {}
for uid, name in NAMES.items():
    auth.create_operator(name, operator_id=uid)
    tokens[uid] = auth.create_token(uid, "e2e")[1]
auth.close()
(tmp / "tokens.json").write_text(json.dumps(tokens))
app = srv.create_app(settings=cfg)
sock = socket.socket(fileno=3)  # the listening socket the test bound and handed over
relay_server(server_config(app, host="127.0.0.1", port=port, log_level="warning")).run(sockets=[sock])
`

// relayListener is the relay's listening socket, as a file to hand to its process, and its port. The port stays
// bound from here on, so nothing else can take it before the relay serves it.
func relayListener(t *testing.T) (*os.File, int) {
	t.Helper()
	l, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	defer l.Close() // the file is a duplicate: the socket lives until that is closed too
	f, err := l.(*net.TCPListener).File()
	if err != nil {
		t.Fatal(err)
	}
	return f, l.Addr().(*net.TCPAddr).Port
}

type relayEnv struct {
	t      *testing.T
	dir    string
	port   int
	base   string
	cmd    *exec.Cmd
	out    *bytes.Buffer
	client *http.Client
	rpc    int
	key    string
	tokens map[string]string // operator id -> bearer token
}

// skipOrFail skips the test, or fails it when IT_SUPPORT_TEST_REQUIRE_RELAY=1.
func skipOrFail(t *testing.T, format string, args ...any) {
	t.Helper()
	if os.Getenv("IT_SUPPORT_TEST_REQUIRE_RELAY") == "1" {
		t.Fatalf(format, args...)
	}
	t.Skipf(format, args...)
}

func startRelay(t *testing.T) *relayEnv { return startRelayBehind(t, 0) }

// startRelayBehind is startRelay with a public_url that names publicPort (0: the relay's own port).
func startRelayBehind(t *testing.T, publicPort int) *relayEnv {
	py := os.Getenv("IT_SUPPORT_TEST_PYTHON")
	if py == "" {
		p, err := exec.LookPath("python3")
		if err != nil {
			skipOrFail(t, "python3 not found (set IT_SUPPORT_TEST_PYTHON)")
		}
		py = p
	}
	if err := exec.Command(py, "-c", "import fastapi, uvicorn, PIL, cryptography, httpx, websockets").Run(); err != nil {
		skipOrFail(t, "relay python dependencies missing: %v", err)
	}
	relaySrc := repoPath(t, "server/src")
	dir := t.TempDir()
	script := filepath.Join(dir, "launch_relay.py")
	if err := os.WriteFile(script, []byte(relayLauncher), 0o600); err != nil {
		t.Fatal(err)
	}
	sock, port := relayListener(t)
	e := &relayEnv{t: t, dir: dir, port: port, out: &bytes.Buffer{}, client: &http.Client{Timeout: 60 * time.Second}}
	e.base = fmt.Sprintf("http://127.0.0.1:%d", e.port)
	if publicPort == 0 {
		publicPort = e.port
	}
	cmd := exec.Command(py, script, dir, fmt.Sprint(e.port), fmt.Sprint(publicPort))
	cmd.Stdout, cmd.Stderr = e.out, e.out
	cmd.Env = append(os.Environ(), "PYTHONDONTWRITEBYTECODE=1", "PYTHONPATH="+relaySrc)
	cmd.SysProcAttr = &syscall.SysProcAttr{Setpgid: true}
	cmd.ExtraFiles = []*os.File{sock} // fd 3 in the launcher
	err := cmd.Start()
	// only the relay holds the socket now: when it dies, a waiting connection fails and does not hang
	_ = sock.Close()
	if err != nil {
		t.Fatal(err)
	}
	e.cmd = cmd
	// registered first, so it runs after stopProc (cleanups are last-in, first-out): the output is complete then
	t.Cleanup(func() {
		if t.Failed() {
			t.Logf("relay output:\n%s", e.out.String())
		}
	})
	t.Cleanup(func() { stopProc(cmd) })
	// a connection is accepted by the kernel before the relay serves it: a short timeout keeps a hung start within the wait
	probe := &http.Client{Timeout: 2 * time.Second}
	waitFor(t, 30*time.Second, "relay /healthz", func() bool {
		r, err := probe.Get(e.base + "/healthz")
		if err != nil {
			return false
		}
		r.Body.Close()
		return r.StatusCode == 200
	})
	raw, err := os.ReadFile(filepath.Join(dir, "tokens.json"))
	if err != nil {
		t.Fatalf("operator tokens: %v", err)
	}
	if err := json.Unmarshal(raw, &e.tokens); err != nil {
		t.Fatalf("operator tokens: %v", err)
	}
	return e
}

func stopProc(cmd *exec.Cmd) {
	if cmd == nil || cmd.Process == nil {
		return
	}
	_ = syscall.Kill(-cmd.Process.Pid, syscall.SIGTERM)
	done := make(chan struct{})
	go func() { _ = cmd.Wait(); close(done) }()
	select {
	case <-done:
	case <-time.After(5 * time.Second):
		_ = syscall.Kill(-cmd.Process.Pid, syscall.SIGKILL)
		<-done
	}
}

// mcp calls a tool; returns (isError, decoded-json-or-text).
func (e *relayEnv) mcp(name string, args jm, user string) (bool, any) {
	e.rpc++
	body, _ := json.Marshal(jm{"jsonrpc": "2.0", "id": e.rpc, "method": "tools/call", "params": jm{"name": name, "arguments": args}})
	req, _ := http.NewRequest("POST", e.base+"/mcp", bytes.NewReader(body))
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Accept", "application/json, text/event-stream")
	if user != "" {
		req.Header.Set("Authorization", "Bearer "+e.tokens[user])
	}
	resp, err := e.client.Do(req)
	if err != nil {
		e.t.Fatalf("mcp %s: %v", name, err)
	}
	defer resp.Body.Close()
	raw, _ := io.ReadAll(resp.Body)
	var j struct {
		Result struct {
			IsError bool `json:"isError"`
			Content []struct {
				Text string `json:"text"`
			} `json:"content"`
		} `json:"result"`
		Error any `json:"error"`
	}
	if err := json.Unmarshal(raw, &j); err != nil {
		e.t.Fatalf("mcp %s: bad response %q", name, raw)
	}
	if j.Error != nil {
		return true, j.Error
	}
	var text strings.Builder
	for _, c := range j.Result.Content {
		text.WriteString(c.Text)
	}
	var data any
	if err := json.Unmarshal([]byte(text.String()), &data); err != nil {
		data = text.String()
	}
	return j.Result.IsError, data
}

func (e *relayEnv) mcpOK(name string, args jm) jm {
	e.t.Helper()
	isErr, data := e.mcp(name, args, op1)
	if isErr {
		e.t.Fatalf("%s failed: %v", name, data)
	}
	m, _ := data.(map[string]any)
	if m == nil {
		e.t.Fatalf("%s: not an object: %v", name, data)
	}
	return m
}

// installKey reads the install key the way the relay's own harness does: from the stub wixl's copy of its last argument,
// the source that defines the key.
func (e *relayEnv) installKey() string {
	if e.key != "" {
		return e.key
	}
	link := e.mcpOK("support_installer_link", jm{})
	url, _ := link["msi_url"].(string)
	if i := strings.Index(url, "/dist/installer"); i >= 0 {
		url = e.base + url[i:]
	}
	resp, err := e.client.Get(url)
	if err != nil {
		e.t.Fatal(err)
	}
	io.Copy(io.Discard, resp.Body)
	resp.Body.Close()
	if resp.StatusCode != 200 {
		skipOrFail(e.t, "the relay cannot build the (stub) installer here (HTTP %d): no install key to enroll with", resp.StatusCode)
	}
	source, err := os.ReadFile(filepath.Join(e.dir, "wixl.source"))
	if err != nil {
		e.t.Fatalf("stub wixl was not called: %v", err)
	}
	found := regexp.MustCompile(`<\?define InstallKey = "([A-Za-z0-9_-]+)"\?>`).FindSubmatch(source)
	if found == nil {
		e.t.Fatalf("no InstallKey definition in the wixl source %q", source)
	}
	e.key = string(found[1])
	return e.key
}

var (
	builtBin  string
	buildErr  error
	confBin   string
	confErr   error
	binTmpDir string
)

// buildConfHelper compiles contracttest/confhelper (a contract-conforming helper, see its doc) once.
func buildConfHelper(t *testing.T) string {
	if confBin == "" && confErr == nil {
		buildDaemon(t)
		moduleRoot, _ := filepath.Abs("..")
		bin := filepath.Join(binTmpDir, "confhelper")
		cmd := exec.Command("go", "build", "-o", bin, "./contracttest/confhelper")
		cmd.Dir = moduleRoot
		cmd.Env = append(os.Environ(), "CGO_ENABLED=0")
		if out, err := cmd.CombinedOutput(); err != nil {
			confErr = fmt.Errorf("%v\n%s", err, out)
		} else {
			confBin = bin
		}
	}
	if confErr != nil {
		t.Fatalf("go build confhelper: %v", confErr)
	}
	return confBin
}

// buildDaemon compiles the linux daemon once per test run.
func buildDaemon(t *testing.T) string {
	if builtBin != "" || buildErr != nil {
		if buildErr != nil {
			t.Fatalf("go build: %v", buildErr)
		}
		return builtBin
	}
	if _, err := exec.LookPath("go"); err != nil {
		skipOrFail(t, "no go toolchain on PATH")
	}
	dir, err := os.MkdirTemp("", "it-support-bin")
	if err != nil {
		t.Fatal(err)
	}
	moduleRoot, _ := filepath.Abs("..")
	bin := filepath.Join(dir, "it-support")
	cmd := exec.Command("go", "build", "-o", bin, ".")
	cmd.Dir = moduleRoot
	cmd.Env = append(os.Environ(), "CGO_ENABLED=0", "GOOS=linux")
	if out, err := cmd.CombinedOutput(); err != nil {
		buildErr = fmt.Errorf("%v\n%s", err, out)
		t.Fatalf("go build: %v", buildErr)
	}
	builtBin, binTmpDir = bin, dir
	return bin
}

func TestMain(m *testing.M) {
	code := m.Run()
	if binTmpDir != "" {
		os.RemoveAll(binTmpDir)
	}
	os.Exit(code)
}

type daemonProc struct {
	cmd   *exec.Cmd
	out   *bytes.Buffer
	state string
}

// startDaemon starts the linux daemon build. It uses the contract-conforming confhelper (IT_SUPPORT_HELPER_CMD,
// README) unless extra contains "REAL_HELPER", which keeps the built-in helper stub.
func startDaemon(t *testing.T, e *relayEnv, key string, extra ...string) *daemonProc {
	bin := buildDaemon(t)
	d := &daemonProc{out: &bytes.Buffer{}, state: t.TempDir()}
	cmd := exec.Command(bin, "--state-dir", d.state)
	cmd.Env = append(os.Environ(), brand.EnvName("ENROLL_URL")+"="+e.base, brand.EnvName("INSTALL_KEY")+"="+key, brand.EnvName("STATE_DIR")+"="+d.state)
	real := false
	for _, x := range extra {
		if x == "REAL_HELPER" {
			real = true
			continue
		}
		cmd.Env = append(cmd.Env, x)
	}
	if !real {
		cmd.Env = append(cmd.Env, brand.EnvName("HELPER_CMD")+"="+buildConfHelper(t))
	}
	cmd.Stdout, cmd.Stderr = d.out, d.out
	cmd.SysProcAttr = &syscall.SysProcAttr{Setpgid: true}
	if err := cmd.Start(); err != nil {
		t.Fatal(err)
	}
	d.cmd = cmd
	t.Cleanup(func() {
		stopProc(cmd)
		if t.Failed() {
			t.Logf("daemon output:\n%s", d.out.String())
			if b, err := os.ReadFile(filepath.Join(d.state, "daemon.log")); err == nil {
				t.Logf("daemon.log:\n%s", b)
			}
		}
	})
	return d
}

func (e *relayEnv) onlinePCs() []jm {
	isErr, data := e.mcp("support_list_pcs", jm{"online": true}, op1)
	if isErr {
		return nil
	}
	m, _ := data.(map[string]any)
	var out []jm
	for _, p := range m["pcs"].([]any) {
		out = append(out, p.(map[string]any))
	}
	return out
}

func (e *relayEnv) waitOnline(d *daemonProc) jm {
	var pc jm
	waitFor(e.t, 30*time.Second, "the daemon to enroll and come online", func() bool {
		if ps := e.onlinePCs(); len(ps) == 1 {
			pc = ps[0]
			return true
		}
		return false
	})
	return pc
}

func (e *relayEnv) journal() []string {
	files, _ := filepath.Glob(filepath.Join(e.dir, "storage", "support", "journal", "*.log"))
	var lines []string
	for _, f := range files {
		b, _ := os.ReadFile(f)
		for _, ln := range strings.Split(strings.TrimSpace(string(b)), "\n") {
			if ln != "" {
				lines = append(lines, ln)
			}
		}
	}
	return lines
}

func journalEvents(t *testing.T, lines []string) [][]string {
	var out [][]string
	for _, ln := range lines {
		p := strings.SplitN(ln, " | ", 5)
		if len(p) != 5 {
			t.Fatalf("journal line is not '<ts> | <session> | <operator> | <EVENT> | <detail>': %q", ln)
		}
		for i := range p {
			p[i] = strings.TrimSpace(p[i])
		}
		out = append(out, p)
	}
	return out
}

func hasEvent(ev [][]string, kind, detailContains string) bool {
	for _, p := range ev {
		if p[3] == kind && strings.Contains(p[4], detailContains) {
			return true
		}
	}
	return false
}

var isoTS = regexp.MustCompile(`^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d+)?(Z|\+00:00)$`)

func TestE2EEnrollAskSessionJournalAndClose(t *testing.T) {
	e := startRelay(t)
	d := startDaemon(t, e, e.installKey())
	pc := e.waitOnline(d)
	name, _ := pc["name"].(string)
	if name == "" || pc["pc_id"] == nil {
		t.Fatalf("listed PC: %v", pc)
	}
	if v, _ := pc["daemon_version"].(string); v == "" {
		t.Errorf("hello.daemon_version did not reach the registry: %v", pc)
	}

	// ask session: the headless helper stub auto-consents
	ctx, cancel := context.WithTimeout(context.Background(), 60*time.Second)
	defer cancel()
	_ = ctx
	open := e.mcpOK("support_session_open", jm{"pc": pc["pc_id"], "purpose": "e2e contract check", "mode": "ask", "kind": "ai"})
	sid, _ := open["session_id"].(string)
	if sid == "" || open["consent"] != "granted" {
		t.Fatalf("an ask session on a consenting PC must open with consent=granted: %v", open)
	}
	if u, _ := open["viewer_url"].(string); !strings.Contains(u, "/view#k=") {
		t.Errorf("viewer_url: %v", open["viewer_url"])
	}

	// a second operator JOINS the running session (the daemon advertises multi_operator) and leaves again; the
	// session goes on for the first one
	isErr, jd := e.mcp("support_session_open", jm{"pc": pc["pc_id"], "purpose": "second", "mode": "ask"}, op2)
	join, _ := jd.(map[string]any)
	if isErr || join["joined"] != true || join["session_id"] != sid {
		t.Fatalf("second open on a PC with a free place must join the running session: err=%v %v", isErr, jd)
	}
	isErr, ld := e.mcp("support_session_close", jm{"session_id": sid}, op2)
	left, _ := ld.(map[string]any)
	if isErr || left["ended"] != false {
		t.Fatalf("a participant leaving must not end the session while another is connected: err=%v %v", isErr, ld)
	}

	// clipboard round trip through the helper
	if set := e.mcpOK("support_clipboard_set", jm{"session_id": sid, "text": "hello clip"}); set["confirmed"] != true {
		t.Errorf("support_clipboard_set: %v, want confirmed", set)
	}
	got := e.mcpOK("support_clipboard_get", jm{"session_id": sid})
	if b, _ := json.Marshal(got); !strings.Contains(string(b), "hello clip") {
		t.Errorf("clipboard round trip: %s", b)
	}

	// files: the relay takes a local path with a drive letter only, whatever the PC's system is
	refusedAsNotLocal(e, sid, t.TempDir())

	// tiles flow daemon -> relay -> recorder while the session is up
	time.Sleep(2 * time.Second)
	st := e.mcpOK("support_session_status", jm{"session_id": sid})
	if b, _ := json.Marshal(st); !strings.Contains(string(b), "active") {
		t.Errorf("session status should be active: %s", b)
	}

	closed := e.mcpOK("support_session_close", jm{"session_id": sid})
	jp, _ := closed["journal_path"].(string)
	rp, _ := closed["recording_path"].(string)
	if !strings.Contains(jp, "support/journal/") || !strings.Contains(rp, "support/recordings/") || !strings.HasSuffix(rp, sid+".mkv") {
		t.Fatalf("close paths: %v", closed)
	}
	rec := filepath.Join(e.dir, "storage", strings.TrimPrefix(rp[strings.Index(rp, "support/"):], ""))
	waitFor(t, 10*time.Second, "recording file", func() bool { fi, err := os.Stat(rec); return err == nil && fi.Size() > 0 })

	// the forced server-side journal
	var ev [][]string
	waitFor(t, 10*time.Second, "SESSION_END in the journal", func() bool {
		ev = journalEvents(t, e.journal())
		return hasEvent(ev, "SESSION_END", "")
	})
	for _, p := range ev {
		if !isoTS.MatchString(p[0]) {
			t.Errorf("journal timestamp is not UTC ISO8601: %q", p[0])
		}
	}
	idx := func(kind string) int {
		for i, p := range ev {
			if p[3] == kind {
				return i
			}
		}
		return -1
	}
	if !(idx("SESSION_OPEN") >= 0 && idx("SESSION_OPEN") < idx("SESSION_END")) {
		t.Fatalf("SESSION_OPEN must precede SESSION_END: %v", ev)
	}
	if !hasEvent(ev, "SESSION_OPEN", "e2e contract check") || !hasEvent(ev, "SESSION_OPEN", "ask") {
		t.Errorf("SESSION_OPEN must carry mode and the operator's purpose: %v", ev)
	}
	if !hasEvent(ev, "CONSENT", "granted") {
		t.Errorf("CONSENT result=granted must be journaled: %v", ev)
	}
	if !hasEvent(ev, "SESSION_END", "operator_close") {
		t.Errorf("SESSION_END reason operator_close: %v", ev)
	}
	if !hasEvent(ev, "CLIP_SET", "") || !hasEvent(ev, "CLIP_GET", "") || !hasEvent(ev, "FILE_LIST", "") {
		t.Errorf("clipboard and file actions must be journaled: %v", ev)
	}
	for _, p := range ev {
		if p[1] != sid {
			t.Errorf("journal line for another session id: %v", p)
		}
		if strings.Contains(p[4], "hello clip") {
			t.Errorf("clipboard text must never be journaled (length only): %v", p)
		}
	}

	// the daemon freed the PC: a new session opens again after the close
	e.mcpOK("support_session_open", jm{"pc": pc["pc_id"], "purpose": "second round", "mode": "no_prompt"})
}

func TestE2ENoPromptSessionIsJournaledAndNotRequiredConsent(t *testing.T) {
	e := startRelay(t)
	d := startDaemon(t, e, e.installKey())
	pc := e.waitOnline(d)
	open := e.mcpOK("support_session_open", jm{"pc": pc["pc_id"], "purpose": "no prompt run", "mode": "no_prompt", "kind": "ai"})
	if open["consent"] != "not_required" {
		t.Fatalf("no_prompt: %v", open)
	}
	e.mcpOK("support_session_close", jm{"session_id": open["session_id"]})
	var ev [][]string
	waitFor(t, 10*time.Second, "journal", func() bool { ev = journalEvents(t, e.journal()); return hasEvent(ev, "SESSION_END", "") })
	if !hasEvent(ev, "SESSION_OPEN", "no_prompt") || !hasEvent(ev, "SESSION_OPEN", "ai") {
		t.Errorf("mode/kind must be journaled: %v", ev)
	}
}

func TestE2EExecIsJournaledBeforeItsResult(t *testing.T) {
	e := startRelay(t)
	d := startDaemon(t, e, e.installKey())
	pc := e.waitOnline(d)
	open := e.mcpOK("support_session_open", jm{"pc": pc["pc_id"], "purpose": "exec check", "mode": "no_prompt", "kind": "ai"})
	sid := open["session_id"]
	// on the linux build the shell may not exist; what is contractual is that the attempt is journaled
	// (start line before the action) whatever the outcome.
	_, data := e.mcp("support_exec", jm{"session_id": sid, "command": "echo contract-e2e", "shell": "cmd", "run_as": "system", "timeout_s": 10}, op1)
	t.Logf("support_exec on the linux build: %v", data)
	var ev [][]string
	waitFor(t, 10*time.Second, "AI_EXEC in the journal", func() bool { ev = journalEvents(t, e.journal()); return hasEvent(ev, "AI_EXEC", "") })
	if !hasEvent(ev, "AI_EXEC", "start") {
		t.Errorf("AI_EXEC phase=start must be journaled before the action: %v", ev)
	}
}

func TestE2EWrongInstallKeyNeverEnrolls(t *testing.T) {
	e := startRelay(t)
	_ = e.installKey() // the relay now has a real key; the daemon is given a different one
	d := startDaemon(t, e, "A-WRONG-INSTALL-KEY-0000000000000000000000000000")
	time.Sleep(4 * time.Second)
	if ps := e.onlinePCs(); len(ps) != 0 {
		t.Fatalf("a daemon with the wrong install key came online: %v", ps)
	}
	if d.cmd.ProcessState != nil && d.cmd.ProcessState.Success() {
		t.Log("daemon exited cleanly")
	}
	if b, _ := os.ReadFile(filepath.Join(d.state, "daemon.log")); bytes.Contains(b, []byte("A-WRONG-INSTALL-KEY")) {
		t.Errorf("the install key must never be written to daemon.log")
	}
}

func TestE2ERemovedPCIsRefused(t *testing.T) {
	e := startRelay(t)
	d := startDaemon(t, e, e.installKey())
	pc := e.waitOnline(d)
	e.mcpOK("support_pc_remove", jm{"pc": pc["pc_id"]})
	waitFor(t, 15*time.Second, "the removed PC to drop off", func() bool { return len(e.onlinePCs()) == 0 })
	isErr, data := e.mcp("support_session_open", jm{"pc": pc["pc_id"], "purpose": "should not open", "mode": "no_prompt"}, op1)
	b, _ := json.Marshal(data)
	if !isErr && strings.Contains(string(b), "session_id") && !strings.Contains(string(b), "offline") && !strings.Contains(string(b), "error") {
		t.Fatalf("a removed PC must not open a session: %s", b)
	}
	time.Sleep(3 * time.Second)
	if len(e.onlinePCs()) != 0 {
		t.Fatal("a revoked PC must stay offline")
	}
}

// The built-in helper stub must be able to complete a session against the service: if it cannot
// confirm the indicator (README: `indicator_state {shown:true}`), no session ever opens, on Windows either.
func TestE2EBuiltInHelperStubOpensAnAskSession(t *testing.T) {
	e := startRelay(t)
	d := startDaemon(t, e, e.installKey(), "REAL_HELPER")
	pc := e.waitOnline(d)
	open := e.mcpOK("support_session_open", jm{"pc": pc["pc_id"], "purpose": "built-in helper", "mode": "ask"})
	if open["consent"] != "granted" || open["session_id"] == "" {
		t.Fatalf("%v", open)
	}
}

// A helper that cannot give a picture says why: the relay journals it, shows it in the session status, and the end of
// the session (no picture for stream_start_s) names it.
func TestE2ENoPictureTellsTheCause(t *testing.T) {
	e := startRelay(t)
	d := startDaemon(t, e, e.installKey(), "CONFHELPER_STREAM=fail")
	pc := e.waitOnline(d)
	open := e.mcpOK("support_session_open", jm{"pc": pc["pc_id"], "purpose": "no picture", "mode": "ask"})
	sid, _ := open["session_id"].(string)
	if sid == "" || open["consent"] != "granted" {
		t.Fatalf("open: %v", open)
	}

	// the field stays after the end, so a slow run finds it too
	var st jm
	var cause map[string]any
	waitFor(t, 30*time.Second, "screen_error in the session status", func() bool {
		st = e.mcpOK("support_session_status", jm{"session_id": sid})
		cause, _ = st["screen_error"].(map[string]any)
		return cause != nil
	})
	if cause["code"] != "capture" || cause["step"] != "bitblt" || cause["errno"] != float64(5) {
		t.Fatalf("status screen_error = %v", cause)
	}

	var ev [][]string
	waitFor(t, 60*time.Second, "SESSION_END in the journal", func() bool {
		ev = journalEvents(t, e.journal())
		return hasEvent(ev, "SESSION_END", "")
	})
	if !hasEvent(ev, "SCREEN_ERROR", "code=capture step=bitblt errno=5") {
		t.Errorf("no SCREEN_ERROR line: %v", ev)
	}
	if !hasEvent(ev, "SESSION_END", "reason=no_screen_stream cause=reported screen_error=capture/bitblt errno=5") {
		t.Errorf("SESSION_END does not name the cause: %v", ev)
	}
	st = e.mcpOK("support_session_status", jm{"session_id": sid})
	if st["end_reason"] != "no_screen_stream" || st["end_cause"] != "reported" {
		t.Errorf("status after the end: end_reason=%v end_cause=%v", st["end_reason"], st["end_cause"])
	}
}

func TestE2EConsentDeniedByTheUserRefusesAndIsJournaled(t *testing.T) {
	e := startRelay(t)
	d := startDaemon(t, e, e.installKey(), "CONFHELPER_CONSENT=denied")
	pc := e.waitOnline(d)
	isErr, data := e.mcp("support_session_open", jm{"pc": pc["pc_id"], "purpose": "will be denied", "mode": "ask"}, op1)
	b, _ := json.Marshal(data)
	if !isErr && !strings.Contains(string(b), "denied") || strings.Contains(string(b), "viewer_url") {
		t.Fatalf("a denied consent must not open a session: err=%v %s", isErr, b)
	}
	var ev [][]string
	waitFor(t, 10*time.Second, "journal", func() bool { ev = journalEvents(t, e.journal()); return hasEvent(ev, "SESSION_OPEN", "") })
	if !(hasEvent(ev, "CONSENT", "denied") || hasEvent(ev, "SESSION_END", "denied")) {
		t.Errorf("the refusal must be journaled: %v", ev)
	}
	// and the PC is free again
	if len(e.onlinePCs()) != 1 {
		t.Error("the PC must stay online after a refusal")
	}
}

func TestE2ESilentUserMeansRefusedNotGranted(t *testing.T) {
	e := startRelay(t)
	d := startDaemon(t, e, e.installKey(), "CONFHELPER_CONSENT=silent")
	pc := e.waitOnline(d)
	t0 := time.Now()
	isErr, data := e.mcp("support_session_open", jm{"pc": pc["pc_id"], "purpose": "nobody answers", "mode": "ask"}, op1)
	b, _ := json.Marshal(data)
	if strings.Contains(string(b), "viewer_url") || (!isErr && !strings.Contains(string(b), "timeout")) {
		t.Fatalf("no answer on the PC must refuse the session: err=%v %s", isErr, b)
	}
	if time.Since(t0) > 60*time.Second {
		t.Errorf("took %v", time.Since(t0))
	}
}

func TestE2EIndicatorThatCannotBeShownMeansNoSession(t *testing.T) {
	for _, mode := range []string{"ask", "no_prompt"} {
		t.Run(mode, func(t *testing.T) {
			e := startRelay(t)
			d := startDaemon(t, e, e.installKey(), "CONFHELPER_INDICATOR=hidden")
			pc := e.waitOnline(d)
			isErr, data := e.mcp("support_session_open", jm{"pc": pc["pc_id"], "purpose": "no indicator", "mode": mode}, op1)
			b, _ := json.Marshal(data)
			if strings.Contains(string(b), "viewer_url") || (!isErr && !strings.Contains(string(b), "helper_failed")) {
				t.Fatalf("%s: no session may run when the indicator cannot be shown: err=%v %s", mode, isErr, b)
			}
			// nothing streamed to the recorder either
			time.Sleep(500 * time.Millisecond)
			recs, _ := filepath.Glob(filepath.Join(e.dir, "storage", "support", "recordings", "*", "*", "*.mkv"))
			for _, r := range recs {
				if fi, err := os.Stat(r); err == nil && fi.Size() > 16 {
					t.Errorf("a refused session produced a recording with content: %s (%d bytes)", r, fi.Size())
				}
			}
		})
	}
}

func TestE2EAbortOnThePCEndsTheSessionAndIsJournaled(t *testing.T) {
	e := startRelay(t)
	abort := filepath.Join(t.TempDir(), "abort-now")
	d := startDaemon(t, e, e.installKey(), "CONFHELPER_ABORT_FILE="+abort)
	pc := e.waitOnline(d)
	open := e.mcpOK("support_session_open", jm{"pc": pc["pc_id"], "purpose": "abort me", "mode": "ask"})
	sid, _ := open["session_id"].(string)
	time.Sleep(1500 * time.Millisecond) // tiles are flowing
	if err := os.WriteFile(abort, nil, 0o600); err != nil {
		t.Fatal(err)
	}
	var ev [][]string
	waitFor(t, 15*time.Second, "SESSION_END client_abort", func() bool {
		ev = journalEvents(t, e.journal())
		return hasEvent(ev, "SESSION_END", "client_abort")
	})
	_ = os.Remove(abort) // the next helper must not abort at once
	st := e.mcpOK("support_session_status", jm{"session_id": sid})
	if b, _ := json.Marshal(st); !strings.Contains(string(b), "ended") {
		t.Errorf("relay must show the session ended after the user's Abort: %s", b)
	}
	// the PC accepts a new session again
	e.mcpOK("support_session_open", jm{"pc": pc["pc_id"], "purpose": "after abort", "mode": "no_prompt"})
}

func TestE2ETunnelLossEndsTheSessionOnThePC(t *testing.T) {
	e := startRelay(t)
	d := startDaemon(t, e, e.installKey())
	pc := e.waitOnline(d)
	e.mcpOK("support_session_open", jm{"pc": pc["pc_id"], "purpose": "relay will die", "mode": "no_prompt"})
	stopProc(e.cmd) // the relay (journal and recorder owner) goes away
	waitFor(t, 20*time.Second, "the daemon to notice the lost tunnel", func() bool {
		b, _ := os.ReadFile(filepath.Join(d.state, "daemon.log"))
		return strings.Contains(string(b), "ended")
	})
}

// refusedAsNotLocal lists a folder by its unix path: the relay refuses it and journals the refusal. (Listings and odd file names are
// tested in server/tests/test_local_paths.py and in core/ops.)
func refusedAsNotLocal(e *relayEnv, sid any, dir string) {
	e.t.Helper()
	isErr, data := e.mcp("support_file_list", jm{"session_id": sid, "path": dir}, op1)
	if text := fmt.Sprint(data); !isErr || !strings.Contains(text, "path_not_local") {
		e.t.Errorf("file_list of %q: err=%v %v", dir, isErr, data)
	}
	if !hasEvent(journalEvents(e.t, e.journal()), "FILE_LIST", "result=error") {
		e.t.Errorf("the refused listing is not journaled")
	}
}

func TestE2EListingOfAUnixPathIsRefusedByTheRelay(t *testing.T) {
	e := startRelay(t)
	d := startDaemon(t, e, e.installKey())
	pc := e.waitOnline(d)
	open := e.mcpOK("support_session_open", jm{"pc": pc["pc_id"], "purpose": "file names", "mode": "ask", "kind": "ai"})
	refusedAsNotLocal(e, open["session_id"], t.TempDir())
	e.mcpOK("support_session_close", jm{"session_id": open["session_id"]})
}

// holdingProxy is a TCP proxy in front of the relay that can withhold everything the relay says.
type holdingProxy struct {
	l      net.Listener
	target string // set before the first connection
	held   atomic.Pointer[chan struct{}]
	closed chan struct{}

	mu    sync.Mutex
	conns []net.Conn
}

func newHoldingProxy(t *testing.T) *holdingProxy {
	l, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	p := &holdingProxy{l: l, closed: make(chan struct{})}
	t.Cleanup(p.close)
	return p
}

func (p *holdingProxy) port() int { return p.l.Addr().(*net.TCPAddr).Port }

func (p *holdingProxy) serve(target string) {
	p.target = target
	go func() {
		for {
			client, err := p.l.Accept()
			if err != nil {
				return
			}
			server, err := net.Dial("tcp", p.target)
			if err != nil {
				client.Close()
				continue
			}
			p.mu.Lock()
			p.conns = append(p.conns, client, server)
			p.mu.Unlock()
			go func() {
				_, _ = io.Copy(server, client)
				server.Close()
			}()
			go p.down(client, server)
		}
	}()
}

// down copies relay -> agent, waiting while the proxy holds.
func (p *holdingProxy) down(client, server net.Conn) {
	defer client.Close()
	buf := make([]byte, 32<<10)
	for {
		n, err := server.Read(buf)
		if held := p.held.Load(); held != nil {
			select {
			case <-*held:
			case <-p.closed:
				return
			}
		}
		if n > 0 {
			if _, werr := client.Write(buf[:n]); werr != nil {
				return
			}
		}
		if err != nil {
			return
		}
	}
}

func (p *holdingProxy) hold() {
	c := make(chan struct{})
	p.held.Store(&c)
}

func (p *holdingProxy) release() {
	if c := p.held.Swap(nil); c != nil {
		close(*c)
	}
}

func (p *holdingProxy) close() {
	close(p.closed)
	p.l.Close()
	p.mu.Lock()
	defer p.mu.Unlock()
	for _, c := range p.conns {
		c.Close()
	}
}

// tiles is how many screen tiles the relay has taken in the one session it has (/healthz).
func (e *relayEnv) tiles() int {
	r, err := e.client.Get(e.base + "/healthz")
	if err != nil {
		return 0
	}
	defer r.Body.Close()
	var h struct {
		Stream []struct {
			Tiles int `json:"tiles"`
		} `json:"stream"`
	}
	if json.NewDecoder(r.Body).Decode(&h) != nil || len(h.Stream) != 1 {
		return 0
	}
	return h.Stream[0].Tiles
}

// The acks of the relay stop arriving: the PC says that its picture is late, the relay shows it in the session status
// and journals the period, and its end once the picture flows again. confhelper is a helper that runs free, as one of
// an older version does. The agent's limits make this longer than other tests: late above 5 s, over 6 s after that.
func TestE2ELatePictureIsReported(t *testing.T) {
	proxy := newHoldingProxy(t)
	e := startRelayBehind(t, proxy.port())
	proxy.serve(fmt.Sprintf("127.0.0.1:%d", e.port))
	d := startDaemon(t, e, e.installKey(), brand.EnvName("ENROLL_URL")+"="+fmt.Sprintf("http://127.0.0.1:%d", proxy.port()))
	pc := e.waitOnline(d)
	open := e.mcpOK("support_session_open", jm{"pc": pc["pc_id"], "purpose": "late picture", "mode": "ask"})
	sid, _ := open["session_id"].(string)
	if sid == "" || open["consent"] != "granted" {
		t.Fatalf("open: %v", open)
	}
	waitFor(t, 15*time.Second, "screen tiles at the relay", func() bool { return e.tiles() >= 3 })
	status := func() (late map[string]any) {
		late, _ = e.mcpOK("support_session_status", jm{"session_id": sid})["picture_late"].(map[string]any)
		return late
	}
	if late := status(); late != nil {
		t.Fatalf("late before anything was withheld: %v", late)
	}

	// at most 9 s without a word of the relay: released as soon as the status shows it
	proxy.hold()
	var late map[string]any
	waitFor(t, 9*time.Second, "picture_late in the session status", func() bool {
		late = status()
		return late != nil
	})
	if age, _ := late["age_s"].(float64); age < 5 {
		t.Errorf("age_s of a late picture: %v", late)
	}
	for _, k := range []string{"since", "at", "dropped"} {
		if late[k] == nil {
			t.Errorf("picture_late without %s: %v", k, late)
		}
	}
	proxy.release()

	var ev [][]string
	waitFor(t, 15*time.Second, "the end of the late period in the journal", func() bool {
		ev = journalEvents(t, e.journal())
		return hasEvent(ev, "PICTURE_LATE", "phase=end")
	})
	if !hasEvent(ev, "PICTURE_LATE", "phase=start age_s=") || !hasEvent(ev, "PICTURE_LATE", "end=recovered") {
		t.Errorf("journal of the late period: %v", ev)
	}
	if late := status(); late != nil {
		t.Errorf("still late after the end line: %v", late)
	}
}
