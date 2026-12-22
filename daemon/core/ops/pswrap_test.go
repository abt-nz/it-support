// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package ops

import (
	"encoding/base64"
	"strings"
	"testing"
	"unicode/utf16"
)

func decodePS(t *testing.T, b64 string) string {
	t.Helper()
	raw, err := base64.StdEncoding.DecodeString(b64)
	if err != nil || len(raw)%2 != 0 {
		t.Fatalf("payload is not base64 UTF-16LE: %v", err)
	}
	u := make([]uint16, len(raw)/2)
	for i := range u {
		u[i] = uint16(raw[2*i]) | uint16(raw[2*i+1])<<8
	}
	return string(utf16.Decode(u))
}

const (
	litOpen  = "[scriptblock]::Create('"
	litClose = "\n;$global:supLastOk=$?');"
)

// splitWrap cuts a wrapper into the text before the user's literal, the
// literal's content (still escaped) and the text after it.
func splitWrap(t *testing.T, w string) (before, lit, after string) {
	t.Helper()
	i := strings.Index(w, litOpen)
	j := strings.LastIndex(w, litClose)
	if i < 0 || j < i {
		t.Fatalf("no command literal in %q", w)
	}
	return w[:i+len(litOpen)], w[i+len(litOpen) : j], w[j:]
}

func isPSQuote(r rune) bool {
	return r == '\'' || r == '\u2018' || r == '\u2019' || r == '\u201A' || r == '\u201B'
}

// psUnquote reads the content of a PowerShell single-quoted string the way
// the tokenizer does: a doubled quote character is one character, a lone one
// would end the string (which must not happen inside the literal).
func psUnquote(t *testing.T, lit string) string {
	t.Helper()
	var sb strings.Builder
	r := []rune(lit)
	for i := 0; i < len(r); i++ {
		if isPSQuote(r[i]) {
			if i+1 < len(r) && isPSQuote(r[i+1]) {
				sb.WriteRune(r[i])
				i++
				continue
			}
			t.Fatalf("lone quote %q at %d ends the literal early: %q", r[i], i, lit)
		}
		sb.WriteRune(r[i])
	}
	return sb.String()
}

// userCommandOf pulls the user's command back out of a wrapper.
func userCommandOf(t *testing.T, wrapped string) string {
	t.Helper()
	_, lit, _ := splitWrap(t, wrapped)
	return psUnquote(t, lit)
}

func TestPSWrapCarriesCommandVerbatim(t *testing.T) {
	cmds := []string{
		"X",
		`$u='https://x'; Write-Output "v=$u"`,
		"Get-Date\r\nWrite-Output 'a'\n'@\n\"@", // multi-line, here-string terminators
		"Write-Output ‘smart’ „quotes‛ ü 日本語 😀",     // smart quotes (U+2018/19/1B), BMP and astral text
		"Write-Output ‚x‚ '' ''' ‘‘",                // U+201A and runs of quotes
		"try { Get-Item nope } catch { 'handled' }", // own try/catch
		"return 5",
		"Start-Process -FilePath setup.exe -ArgumentList '/S'",
		"'",
		"x '",
	}
	for _, c := range cmds {
		w := psWrap(c)
		if got := userCommandOf(t, w); got != c {
			t.Errorf("embedded command = %q, want %q", got, c)
		}
		if strings.Count(w, litOpen) != 1 {
			t.Errorf("wrapper embeds more than one literal: %q", w)
		}
	}
}

func TestPSWrapShape(t *testing.T) {
	w := psWrap("X")
	for _, want := range []string{
		"$PSDefaultParameterValues=@{'*:ErrorAction'='Stop'}",
		"[scriptblock]::Create(",
		"[Console]::Error.WriteLine(",
		"Out-String",
		"exit 1",
		"$LASTEXITCODE",
		"[System.Text.Encoding]::UTF8",
		"$ProgressPreference='SilentlyContinue'",
	} {
		if !strings.Contains(w, want) {
			t.Errorf("wrapper lacks %q:\n%s", want, w)
		}
	}
	// NOT the global preference: in 5.1 it makes a native program's redirected
	// stderr (git ... 2>&1) throw
	if strings.Contains(w, "$ErrorActionPreference") {
		t.Errorf("wrapper sets $ErrorActionPreference (breaks native 2>&1 in 5.1):\n%s", w)
	}
	// the script block is created inside the try, so a syntax error is caught
	// (line 1 has its own try/catch, for Constrained Language Mode)
	_, body, _ := strings.Cut(w, "\n")
	try, create, catch := strings.Index(body, "try{"), strings.Index(body, "[scriptblock]::Create("), strings.Index(body, "}catch{")
	if !(try >= 0 && try < create && create < catch) {
		t.Errorf("Create is not inside try:\n%s", w)
	}
	if !strings.HasSuffix(w, "exit 0") {
		t.Errorf("wrapper does not end with an explicit exit 0:\n%s", w)
	}
}

// The exit code of a command ending with a native program needs the success
// flag of the user's LAST statement: `$?` after `& $block` is not that. The
// capture is appended inside the block, after a newline.
func TestPSWrapCapturesLastStatementSuccess(t *testing.T) {
	for _, c := range []string{"cmd /c exit 3", "cmd /c exit 3 # trailing comment"} {
		w := psWrap(c)
		_, lit, after := splitWrap(t, w)
		if psUnquote(t, lit) != c {
			t.Fatalf("literal differs from the command")
		}
		if !strings.HasPrefix(after, "\n;$global:supLastOk=$?');") {
			t.Errorf("last-statement capture is not appended after a newline inside the block:\n%s", w)
		}
		if !strings.Contains(w, "if(-not $global:supLastOk -and $LASTEXITCODE){exit $LASTEXITCODE}") {
			t.Errorf("exit code is not taken from the captured flag:\n%s", w)
		}
		if strings.Contains(w, "$supOk") {
			t.Errorf("exit code uses $? of the block invocation:\n%s", w)
		}
	}
	// the flag starts true (a `return`/`exit` skips the capture) and
	// $LASTEXITCODE starts empty, both before the command runs
	w := psWrap("X")
	create := strings.Index(w, "[scriptblock]::Create(")
	for _, init := range []string{"$global:supLastOk=$true", "$global:LASTEXITCODE=$null"} {
		if i := strings.Index(w, init); i < 0 || i > create {
			t.Errorf("%s is not set before the command:\n%s", init, w)
		}
	}
}

func TestPSArgs(t *testing.T) {
	a := psArgs("X")
	if a[len(a)-2] != "-EncodedCommand" {
		t.Fatalf("-EncodedCommand is not the last flag: %v", a)
	}
	if strings.Join(a[:5], " ") != "-NoLogo -NoProfile -NonInteractive -OutputFormat Text" {
		t.Fatalf("flags = %v", a)
	}
	if decodePS(t, a[len(a)-1]) != psWrap("X") {
		t.Fatalf("payload is not psWrap(X)")
	}
}

// CreateProcess takes a command line of at most 32767 characters. The relay
// allows a command of 8000 characters; the wrapper must keep that within the
// limit for Cyrillic and CJK text too (UTF-16LE base64 is 2.67x per char).
func TestPSArgsFitCommandLineLimit(t *testing.T) {
	const app = `"C:\Windows\system32\WindowsPowerShell\v1.0\powershell.exe"`
	for name, ch := range map[string]string{"ascii": "a", "cyrillic": "ж", "cjk": "日"} {
		c := strings.Repeat(ch, 8000)
		line := len(app) + 1 + len(strings.Join(psArgs(c), " "))
		if line > 32767 {
			t.Errorf("%s: 8000-char command gives a %d-char command line (limit 32767)", name, line)
		}
	}
}
