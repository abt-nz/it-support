// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package ops

import (
	"crypto/sha256"
	"encoding/base64"
	"encoding/hex"
	"regexp"
	"strconv"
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

// frozenPrelude, frozenPSWrap and frozenPSQuote are the wrapper as it was
// before the Constrained Language Mode branch. Full mode must stay what it was:
// never edit them to follow pswrap.go.
const frozenPrelude = "[Console]::OutputEncoding=[System.Text.Encoding]::UTF8;$ProgressPreference='SilentlyContinue';$PSDefaultParameterValues=@{'*:ErrorAction'='Stop'};$global:LASTEXITCODE=$null;$global:supLastOk=$true;"

func frozenPSWrap(command string) string {
	return frozenPrelude + "\n" +
		"try{\n" +
		"$supBlock=[scriptblock]::Create('" + frozenPSQuote(command) + "\n;$global:supLastOk=$?');\n" +
		"& $supBlock\n" +
		"}catch{\n" +
		"$supMsg=($_|Out-String -Width 4096).TrimEnd();\n" +
		"if($ExecutionContext.SessionState.LanguageMode -eq 'FullLanguage'){[Console]::Error.WriteLine($supMsg)}else{Write-Error $supMsg -ErrorAction Continue};\n" +
		"exit 1\n" +
		"}\n" +
		"if(-not $global:supLastOk -and $LASTEXITCODE){exit $LASTEXITCODE}\n" +
		"exit 0"
}

func frozenPSQuote(s string) string {
	return strings.NewReplacer("'", "''", "\u2018", "\u2018\u2018", "\u2019", "\u2019\u2019", "\u201A", "\u201A\u201A", "\u201B", "\u201B\u201B").Replace(s)
}

var wrapShapes = []string{
	"",
	"X",
	`$u='https://x'; Write-Output "v=$u"`,
	"Get-Date\r\nWrite-Output 'a'\n'@\n\"@",
	"Write-Output \u2018smart\u2019 \u201Equotes\u201B ü 日本語 😀",
	"Write-Output \u201Ax\u201A '' ''' \u2018\u2018",
	"try { Get-Item nope } catch { 'handled' }",
	"return 5",
	"'",
	"x '",
	"\n\n\n",
	"a\n\n\nb\n\n",
	"日本語のコマンド",
	"😀😀😀",
	"x # trailing comment",
	"[scriptblock]::Create(1);\n& $supBlock",
	strings.Repeat("'ж😀\n", 700),
	strings.Repeat("a", 8000),
}

// clmPre is how the tests put a session into Constrained Language Mode.
const clmPre = "$ExecutionContext.SessionState.LanguageMode='ConstrainedLanguage';"

// The Constrained Language Mode parts of line 1, as specified.
const (
	specCLMDetect = `$supClm="$($ExecutionContext.SessionState.LanguageMode)" -eq 'ConstrainedLanguage';`
	specUTF8      = "[Console]::OutputEncoding=[System.Text.Encoding]::UTF8"
	specStop      = "$PSDefaultParameterValues=@{'*:ErrorAction'='Stop'}"
	// Constrained Language Mode refuses the assignment, not the index
	specGuardedStop = "if(-not $supClm){" + specStop + "}else{$PSDefaultParameterValues['*:ErrorAction']='Stop'};"
)

var specCLMBranch = regexp.MustCompile("^" +
	regexp.QuoteMeta("if($supClm){'") + "(\x1esup-clm [0-9a-f]{16})" +
	regexp.QuoteMeta("';Start-Sleep -Milliseconds 100;$supSrc=$MyInvocation.MyCommand.Definition;try{&{Invoke-Expression (Invoke-Expression $supSrc.Substring(") +
	`(\d{4})` + regexp.QuoteMeta(",$supSrc.Length-") + `(\d{4})` +
	regexp.QuoteMeta(")) -ErrorAction Continue}}catch{throw};if(-not $global:supLastOk -and $LASTEXITCODE){exit $LASTEXITCODE};exit 0}") +
	"$")

// clmParts splits line 1 into the prelude and the CLM branch that ends it and
// returns the branch's mark and two offsets.
func clmParts(t *testing.T, script string) (prelude, mark string, first, second int) {
	t.Helper()
	line, _, ok := strings.Cut(script, "\n")
	i := strings.Index(line, "if($supClm){")
	if !ok || i < 0 {
		t.Fatalf("no CLM branch on line 1: %q", line)
	}
	m := specCLMBranch.FindStringSubmatch(line[i:])
	if m == nil {
		t.Fatalf("CLM branch differs from the specified one: %q", line[i:])
	}
	first, _ = strconv.Atoi(m[2])
	second, _ = strconv.Atoi(m[3])
	return line[:i], m[1], first, second
}

func TestPSWrapFullModeIsUnchangedFromLine2(t *testing.T) {
	for _, c := range wrapShapes {
		_, was, _ := strings.Cut(frozenPSWrap(c), "\n")
		// line 1 has no newline, so the first one ends it in both
		for _, w := range []string{psWrap(c), psWrapScript(clmPre, c)} {
			if _, got, _ := strings.Cut(w, "\n"); got != was {
				t.Errorf("command %.60q: text from line 2 on changed:\n%.2000q\n--- was ---\n%.2000q", c, got, was)
			}
		}
	}
}

func TestPSWrapLine1WithoutCLMPartsIsTheOldPrelude(t *testing.T) {
	for _, c := range wrapShapes {
		prelude, _, _, _ := clmParts(t, psWrap(c))
		rest, ok := strings.CutPrefix(prelude, specCLMDetect)
		if !ok {
			t.Fatalf("line 1 does not start with the mode check: %q", prelude)
		}
		guarded := "if(-not $supClm){" + specUTF8 + "};"
		if !strings.HasPrefix(rest, guarded) {
			t.Fatalf("the UTF-8 setting is not guarded by the mode check: %q", rest)
		}
		if !strings.Contains(rest, specGuardedStop) {
			t.Fatalf("the Stop default is not set the specified way: %q", rest)
		}
		got := specUTF8 + ";" + strings.TrimPrefix(rest, guarded)
		if got = strings.Replace(got, specGuardedStop, specStop+";", 1); got != frozenPrelude {
			t.Errorf("line 1 without the CLM parts = %q, want %q", got, frozenPrelude)
		}
	}
}

func TestPSWrapCLMMark(t *testing.T) {
	seen := map[string]string{}
	for _, c := range wrapShapes {
		sum := sha256.Sum256([]byte(c))
		want := "\x1esup-clm " + hex.EncodeToString(sum[:])[:16]
		if got := clmMark(c); got != want {
			t.Errorf("clmMark(%.40q) = %q, want %q", c, got, want)
		}
		w := psWrap(c)
		if _, mark, _, _ := clmParts(t, w); mark != want {
			t.Errorf("mark in the wrapper of %.40q = %q, want %q", c, mark, want)
		}
		if n := strings.Count(w, "sup-clm "); n != 1 {
			t.Errorf("the mark occurs %d times in the wrapper of %.40q", n, c)
		}
		if other, dup := seen[want]; dup && other != c {
			t.Errorf("%.40q and %.40q share a mark", c, other)
		}
		seen[want] = c
	}
}

// The CLM branch cuts the quoted literal out of its own script; PowerShell
// counts UTF-16 units.
func TestPSWrapCLMOffsetsCutTheLiteral(t *testing.T) {
	for _, pre := range []string{"", clmPre, strings.Repeat("$null=1;", 40)} {
		for _, c := range wrapShapes {
			w := psWrapScript(pre, c)
			if !strings.HasPrefix(w, pre) {
				t.Fatalf("the wrapper does not start with pre %q", pre)
			}
			if pre == "" && w != psWrap(c) {
				t.Fatalf("psWrap differs from psWrapScript with no pre")
			}
			_, _, first, second := clmParts(t, w)
			u := utf16.Encode([]rune(w))
			length := len(u) - second
			if first < 0 || length < 2 || first+length > len(u) {
				t.Fatalf("%.40q: Substring(%d, %d) is outside the script of %d", c, first, length, len(u))
			}
			want := "'" + frozenPSQuote(c) + "\n;$global:supLastOk=$?'"
			if got := string(utf16.Decode(u[first : first+length])); got != want {
				t.Errorf("pre %q, %.40q: the offsets cut %.200q, want %.200q", pre, c, got, want)
			}
			// the command is carried once: the branch does not repeat it
			if n := strings.Count(w, want); n != 1 {
				t.Errorf("%.40q: the literal occurs %d times", c, n)
			}
		}
	}
	const once = "Write-Output 'zq-marker-zq'"
	if n := strings.Count(psWrap(once), "zq-marker-zq"); n != 1 {
		t.Errorf("the command occurs %d times", n)
	}
}

// The relay's size estimate leaves room for a wrapper of this size.
func TestPSWrapSizeWithoutCommand(t *testing.T) {
	for _, c := range wrapShapes {
		n := len(utf16.Encode([]rune(psWrap(c)))) - len(utf16.Encode([]rune(frozenPSQuote(c))))
		if n > 1700 {
			t.Errorf("%.40q: the wrapper without the command is %d characters (limit 1700)", c, n)
		}
	}
	for i, r := range psWrap("X") {
		if r > 0x7f {
			t.Fatalf("non-ASCII wrapper text at %d: the offsets would not be UTF-16 units", i)
		}
	}
}
