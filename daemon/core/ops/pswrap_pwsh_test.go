// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build !windows

package ops

import (
	"bytes"
	"context"
	"encoding/base64"
	"encoding/json"
	"errors"
	"os"
	"os/exec"
	"regexp"
	"slices"
	"strings"
	"testing"
	"time"
)

// These run the real wrapper in pwsh. They show PowerShell 7 behaviour, not
// Windows PowerShell 5.1.

const pwshLimit = 90 * time.Second // per process

func pwshPath(t *testing.T) string {
	t.Helper()
	p, err := exec.LookPath("pwsh")
	if err != nil {
		if os.Getenv("IT_SUPPORT_TEST_REQUIRE_PWSH") == "1" {
			t.Fatalf("pwsh is required: %v", err)
		}
		t.Skip("pwsh is not installed")
	}
	return p
}

type psRun struct {
	stdout, stderr string
	code           int
}

var ansiSeq = regexp.MustCompile("\x1b\\[[0-9;?]*[A-Za-z]")

// runScript runs a script the way the daemon runs psWrap's.
func runScript(t *testing.T, pwsh, script string) psRun {
	t.Helper()
	args := psArgs("")
	args[len(args)-1] = encodePS(script)
	ctx, cancel := context.WithTimeout(context.Background(), pwshLimit)
	defer cancel()
	c := exec.CommandContext(ctx, pwsh, args...)
	c.WaitDelay = 5 * time.Second
	c.Env = append(os.Environ(), "LANG=C.UTF-8", "LC_ALL=C.UTF-8", "TERM=dumb", "NO_COLOR=1",
		"POWERSHELL_TELEMETRY_OPTOUT=1", "POWERSHELL_UPDATECHECK=Off",
		// pwsh processes that start at once can crash on a shared cache (PowerShell/PowerShell#26528)
		"XDG_CACHE_HOME="+t.TempDir())
	var out, errb bytes.Buffer
	c.Stdout, c.Stderr = &out, &errb
	err := c.Run()
	var ee *exec.ExitError
	if ctx.Err() != nil || (err != nil && !errors.As(err, &ee)) {
		t.Fatalf("pwsh: %v (%v)", err, ctx.Err())
	}
	if strings.Contains(out.String(), "The PowerShell process will exit") { // it can still exit with code 0
		t.Fatalf("pwsh itself crashed at start, the script did not run (exit code %d): stdout %q stderr %q",
			c.ProcessState.ExitCode(), out.String(), errb.String())
	}
	return psRun{stdout: out.String(), stderr: errb.String(), code: c.ProcessState.ExitCode()}
}

type psCase struct {
	name, cmd string
	out       string   // CLM stdout after the mark line
	code      int      // CLM exit code
	errHas    []string // in CLM stderr
	quiet     bool     // CLM stderr is empty
}

var psCases = []psCase{
	{name: "plain", cmd: "'a'; 'b'", out: "a\nb\n", quiet: true},
	{name: "exit N", cmd: "exit 7", code: 7, quiet: true},
	{name: "exit after output", cmd: "'a'; exit 7; 'b'", out: "a\n", code: 7},
	{name: "return", cmd: "'a';return;'b'", out: "a\n", quiet: true},
	{name: "native last", cmd: "sh -c 'exit 3'", code: 3},
	{name: "native last with comment", cmd: "sh -c 'exit 3' # trailing comment", code: 3},
	{name: "native not last", cmd: "sh -c 'exit 3'; 'ok'", out: "ok\n"},
	{name: "native stderr", cmd: "sh -c 'echo nat >&2'; 'ok'", out: "ok\n", errHas: []string{"nat"}},
	{name: "syntax error", cmd: "'before'; if ( {", code: 1, errHas: []string{""}}, // any error text
	{name: "cmdlet error stops", cmd: "Get-Item /nope;'after'", code: 1, errHas: []string{"nope"}},
	{name: "missing command stops", cmd: "nosuchcommand;'after'", code: 1, errHas: []string{"nosuchcommand"}},
	{name: "throw", cmd: "'a'; throw 'boom'; 'after'", out: "a\n", code: 1, errHas: []string{"boom"}},
	{name: "SilentlyContinue", cmd: "Get-Item /nope -ErrorAction SilentlyContinue; 'after'", out: "after\n", quiet: true},
	{name: "Continue", cmd: "Get-Item /nope -ErrorAction Continue; 'after'", out: "after\n", errHas: []string{"nope"}},
	{name: "own try/catch", cmd: "try { Get-Item /nope } catch { 'handled' }", out: "handled\n", quiet: true},
	{name: "trailing comment", cmd: "'x' # comment", out: "x\n", quiet: true},
	{name: "quotes and Cyrillic", cmd: "'it''s \"q\"'; \"it's \u2018smart\u2019 $(1+1) Привет\"",
		out: "it's \"q\"\nit's \u2018smart\u2019 2 Привет\n", quiet: true},
	{name: "multi-line", cmd: "$a = 'л'\r\n\r\nif($a){\r\n  \"v=$a\"\r\n}\r\n", out: "v=л\n", quiet: true},
}

// uiaPart is the source without the parts of other ops, by the rules of _part in server/src/it_support/uia.py: a line starting "#["
// opens a part that is kept only when it names op, "#]" ends it.
func uiaPart(src, op string) string {
	var out []string
	skip := false
	for _, l := range strings.Split(src, "\n") {
		l = strings.TrimSuffix(l, "\r")
		switch t := strings.TrimSpace(l); {
		case strings.HasPrefix(t, "#["):
			skip = !slices.Contains(strings.Fields(t[2:]), op)
		case t == "#]":
			skip = false
		case !skip:
			out = append(out, l)
		}
	}
	return strings.Join(out, "\n")
}

// uiaCase is the real UIA helper's find part with its arguments, with the comments and layout that the relay removes.
func uiaCase(t *testing.T) string {
	t.Helper()
	src, err := os.ReadFile("../../../server/src/it_support/uia/uia.ps1")
	if err != nil {
		t.Fatal(err)
	}
	args := base64.StdEncoding.EncodeToString([]byte(`{"op":"find","name":"OK","timeout_s":30}`))
	return "$uiaArgs='" + args + "'\n" + uiaPart(string(src), "find")
}

// runCLM runs cmd in Constrained Language Mode, checks that the mark is the
// first line and that the daemon's writer takes it off, and returns the output
// after it.
func runCLM(t *testing.T, pwsh, cmd string) psRun {
	t.Helper()
	r := runScript(t, pwsh, psWrapScript(clmPre, cmd))
	mark := clmMark(cmd)
	body, ok := strings.CutPrefix(r.stdout, mark+"\n")
	if !ok {
		t.Fatalf("stdout does not begin with the mark: code %d stdout %q stderr %q", r.code, r.stdout, r.stderr)
	}
	if strings.Contains(body, mark) || strings.Contains(r.stderr, mark+"\n") {
		t.Errorf("the mark appears again: stdout %q stderr %q", r.stdout, r.stderr)
	}
	var out, errb bytes.Buffer
	o, _ := newCLMWriters(cmd, &out, &errb)
	_, _ = o.Write([]byte(r.stdout))
	o.flush()
	if out.String() != body {
		t.Errorf("the daemon's writer gives %q, want %q", out.String(), body)
	}
	r.stdout, r.stderr = body, ansiSeq.ReplaceAllString(r.stderr, "")
	return r
}

func TestPwshConstrainedLanguageMode(t *testing.T) {
	pwsh := pwshPath(t)
	cases := append([]psCase{
		{name: "mode", cmd: "\"$($ExecutionContext.SessionState.LanguageMode)\"", out: "ConstrainedLanguage\n", quiet: true},
		// blocked calls fail: the command is not run around the restriction
		{name: "blocked .NET call", cmd: "[Console]::Beep(); 'after'", code: 1, errHas: []string{"language"}},
		{name: "blocked through Invoke-Expression", cmd: "Invoke-Expression '[Console]::Beep()'; 'after'", code: 1, errHas: []string{"language"}},
	}, psCases...)
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			t.Parallel()
			r := runCLM(t, pwsh, c.cmd)
			if r.code != c.code || r.stdout != c.out {
				t.Errorf("code %d stdout %q, want %d %q (stderr %q)", r.code, r.stdout, c.code, c.out, r.stderr)
			}
			if c.quiet && r.stderr != "" {
				t.Errorf("stderr %q", r.stderr)
			}
			if c.code != 0 && len(c.errHas) > 0 && r.stderr == "" {
				t.Errorf("no error text")
			}
			for _, want := range c.errHas {
				if !strings.Contains(r.stderr, want) {
					t.Errorf("stderr lacks %q: %q", want, r.stderr)
				}
			}
			if strings.Contains(r.stderr, "CLIXML") || strings.Contains(r.stderr, "$supClm") {
				t.Errorf("stderr shows CLIXML or wrapper text: %q", r.stderr)
			}
		})
	}
}

func TestPwshUIAHelperReportsUnavailableInCLM(t *testing.T) {
	pwsh := pwshPath(t)
	r := runCLM(t, pwsh, uiaCase(t))
	var line string
	for _, l := range strings.Split(r.stdout, "\n") {
		if s, ok := strings.CutPrefix(strings.TrimSpace(l), "@@UIA@@"); ok {
			line = s
		}
	}
	var got struct {
		OK            bool
		Error, Detail string
	}
	if err := json.Unmarshal([]byte(line), &got); err != nil {
		t.Fatalf("no @@UIA@@ line: %v (code %d stdout %q stderr %q)", err, r.code, r.stdout, r.stderr)
	}
	if r.code != 0 || got.OK || got.Error != "uia_unavailable" || !strings.Contains(got.Detail, "ConstrainedLanguage") {
		t.Fatalf("code %d, %+v, stderr %q", r.code, got, r.stderr)
	}
}

// canonUIA sorts the keys of the helper's JSON line: uia.ps1 builds plain
// hashtables, which pwsh serializes in an order that differs between processes.
func canonUIA(s string) string {
	lines := strings.Split(s, "\n")
	for i, l := range lines {
		if j, ok := strings.CutPrefix(l, "@@UIA@@"); ok {
			var v any
			if json.Unmarshal([]byte(j), &v) == nil {
				b, _ := json.Marshal(v)
				lines[i] = "@@UIA@@" + string(b)
			}
		}
	}
	return strings.Join(lines, "\n")
}

// Outside CLM the new wrapper does exactly what the old one did.
func TestPwshFullModeMatchesTheOldWrapper(t *testing.T) {
	pwsh := pwshPath(t)
	type full struct {
		name, cmd string
		code      int
	}
	cases := []full{
		{"mode", "\"$($ExecutionContext.SessionState.LanguageMode)\"", 0},
		{".NET call", "[Console]::Beep(); 'after'", 0},
		{"script block", "& ([scriptblock]::Create('1')); 'after'", 0},
		{"Invoke-Expression", "Invoke-Expression '[Console]::Beep()'; 'after'", 0},
		{"warning", "Write-Warning 'w'; 'after'", 0},
		{"Write-Error", "Write-Error 'e1'; 'after'", 1},
		{"Console error", "[Console]::Error.WriteLine('plain')", 0},
		{"switches itself to CLM", "$ExecutionContext.SessionState.LanguageMode='ConstrainedLanguage'; Get-Item /nope", 1},
		{"UIA helper", uiaCase(t), 0},
	}
	for _, c := range psCases {
		cases = append(cases, full{c.name, c.cmd, c.code})
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			t.Parallel()
			was := runScript(t, pwsh, frozenPSWrap(c.cmd))
			now := runScript(t, pwsh, psWrap(c.cmd))
			was.stdout, now.stdout = canonUIA(was.stdout), canonUIA(now.stdout)
			if now != was {
				t.Errorf("new %#v\nold %#v", now, was)
			}
			// and both really ran the command
			if now.code != c.code {
				t.Errorf("code %d, want %d (%#v)", now.code, c.code, now)
			}
			if strings.Contains(now.stdout, "sup-clm") {
				t.Errorf("mark in Full mode: %q", now.stdout)
			}
		})
	}
}
