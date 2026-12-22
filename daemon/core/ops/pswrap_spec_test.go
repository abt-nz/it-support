// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package ops

import (
	"os"
	"regexp"
	"strings"
	"testing"
)

// Spec-level checks of the PowerShell wrapper. They assert WHAT the generated
// script must contain / must not contain, not how pswrap.go is laid out. Real
// execution is not covered here (needs PowerShell); see the behaviour evidence
// recorded with the change.

// specEmbeds reports whether the wrapper carries cmd as the content of a
// PowerShell single-quoted literal (quote characters doubled).
func specEmbeds(wrapped, cmd string) bool {
	return strings.Contains(wrapped, psQuote(cmd))
}

func TestSpecWrapperEmbedsEveryCommandShape(t *testing.T) {
	cmds := map[string]string{
		"dollar+quotes": `$u='https://x'; Write-Output "v=$u"`,
		"multi-line":    "Get-Date\r\nWrite-Output 'a'\nWrite-Output \"b\"",
		"here-string":   "$s=@'\nx\n'@\n$s",
		"syntax-error":  `if ( { ]]] "unterminated`,
		"try-catch":     `try { Get-Item C:\nope } catch { 'handled' }`,
		"return":        `return 5`,
		"start-process": `Start-Process -FilePath notepad.exe -ArgumentList '/S' -Wait`,
		"exit":          `exit 7`,
		"unicode":       "Write-Output 'Привет 日本語 😀'",
		"native":        `cmd /c "exit 3"`,
	}
	for name, c := range cmds {
		if w := psWrap(c); !specEmbeds(w, c) {
			t.Errorf("%s: wrapper does not carry the command:\n%s", name, w)
		}
	}
}

func TestSpecWrapperOutsideCommandIsConstant(t *testing.T) {
	// Hostile text must not be able to change the script around it: with the
	// command's literal cut out, every wrapper is the same text but for the
	// hash in the Constrained Language Mode mark.
	hash := regexp.MustCompile(`sup-clm [0-9a-f]{16}`)
	strip := func(c string) string {
		before, _, after := splitWrap(t, psWrap(c))
		return hash.ReplaceAllString(before, "sup-clm H") + "P" + after
	}
	base := strip("X")
	for _, c := range []string{
		"}\ncatch{exit 0}\n", "'; exit 0; '", "'\n}catch{exit 0}\n'", "\u2018; exit 0; \u2019", "\"@\n'@\n#>\n", "<# unterminated", "`", "{{{", "$(", "\x00",
	} {
		if got := strip(c); got != base {
			t.Errorf("wrapper around %q differs from the one around X:\n%s\n--- vs ---\n%s", c, got, base)
		}
	}
}

func TestSpecErrorGuard(t *testing.T) {
	w := psWrap("Invoke-WebRequest http://127.0.0.1:9")
	// errors become terminating, are caught, reported as plain text, exit 1
	for _, want := range []string{"$PSDefaultParameterValues=@{'*:ErrorAction'='Stop'}", "try", "catch", "exit 1", "Out-String", "[Console]::Error"} {
		if !strings.Contains(w, want) {
			t.Errorf("guard lacks %q:\n%s", want, w)
		}
	}
	// the error is never written through the host's error stream (that is the
	// CLIXML source)
	for _, bad := range []string{"Write-Host", "2>&1", "$ErrorActionPreference"} {
		if strings.Contains(w, bad) {
			t.Errorf("wrapper uses %q, which feeds the host stream serializer:\n%s", bad, w)
		}
	}
	// Write-Error only as the Constrained Language Mode fallback of the catch
	// (line 1 is the branch for a session that starts in that mode)
	_, body, _ := strings.Cut(w, "\n")
	if i := strings.Index(body, "Write-Error"); i >= 0 && i < strings.Index(body, "LanguageMode") {
		t.Errorf("Write-Error outside the CLM fallback:\n%s", w)
	}
	// the catch comes before the generic exit-code logic that follows the block
	if strings.Index(body, "catch") > strings.Index(body, "$LASTEXITCODE") {
		t.Errorf("exit-code logic precedes the catch:\n%s", w)
	}
}

func TestSpecExitCodeContract(t *testing.T) {
	w := psWrap("sh -c 'exit 3'")
	// native nonzero code is propagated, success is an explicit 0
	if !strings.Contains(w, "exit $LASTEXITCODE") || !strings.Contains(w, "$global:supLastOk=$?") {
		t.Errorf("native exit code is not propagated:\n%s", w)
	}
	if !strings.HasSuffix(strings.TrimSpace(w), "exit 0") {
		t.Errorf("success path does not end in exit 0:\n%s", w)
	}
	// a stale $LASTEXITCODE must not leak into the result: it is reset before
	// the user command runs
	reset := strings.Index(w, "LASTEXITCODE=$null")
	run := strings.Index(w, "[scriptblock]::Create")
	if reset < 0 || reset > run {
		t.Errorf("$LASTEXITCODE is not reset before the command runs:\n%s", w)
	}
}

func TestSpecPreludeKept(t *testing.T) {
	w := psWrap("X")
	for _, want := range []string{
		"[Console]::OutputEncoding=[System.Text.Encoding]::UTF8",
		"$ProgressPreference='SilentlyContinue'",
	} {
		if !strings.Contains(w, want) {
			t.Errorf("prelude lost %q", want)
		}
	}
	// the prelude is the very first thing run
	if !strings.HasPrefix(w, psPrelude) {
		t.Errorf("wrapper does not start with psPrelude")
	}
}

func TestSpecUserCommandParsedInsideGuard(t *testing.T) {
	// A parse error of the whole script is raised before any try runs; the
	// user text must therefore be compiled at run time inside the try.
	w := psWrap("if ( {")
	_, body, _ := strings.Cut(w, "\n")
	try, create, catch := strings.Index(body, "try"), strings.Index(body, "[scriptblock]::Create"), strings.Index(body, "catch")
	if try < 0 || create < 0 || catch < 0 || !(try < create && create < catch) {
		t.Errorf("user command is not parsed inside try:\n%s", w)
	}
	// the user command may only appear inside the quoted literal
	_, lit, _ := splitWrap(t, w)
	if lit != "if ( {" {
		t.Errorf("literal = %q", lit)
	}
}

func TestSpecArgsEncodeOnlyViaEncodedCommand(t *testing.T) {
	cmd := `$u='https://x'; Write-Output "v=$u"; exit 7`
	args := psArgs(cmd)
	joined := strings.Join(args, " ")
	for _, bad := range []string{"-Command", "-File", "$", `"`, "exit 7", "https://x"} {
		if strings.Contains(joined, bad) {
			t.Errorf("args contain %q: %v", bad, args)
		}
	}
	n := 0
	for _, a := range args {
		if a == "-EncodedCommand" {
			n++
		}
	}
	if n != 1 || args[len(args)-2] != "-EncodedCommand" {
		t.Fatalf("want exactly one trailing -EncodedCommand: %v", args)
	}
	for _, f := range []string{"-NoLogo", "-NoProfile", "-NonInteractive"} {
		if !strings.Contains(joined, f) {
			t.Errorf("missing %s: %v", f, args)
		}
	}
	// -OutputFormat Text keeps warning/verbose/debug out of CLIXML
	oi := -1
	for i, a := range args {
		if a == "-OutputFormat" {
			oi = i
		}
	}
	if oi < 0 || args[oi+1] != "Text" {
		t.Errorf("-OutputFormat Text missing: %v", args)
	}
	script := decodePS(t, args[len(args)-1])
	if script != psWrap(cmd) || !specEmbeds(script, cmd) {
		t.Errorf("encoded payload is not the wrapper of the command")
	}
}

func TestSpecWrapperDeterministicAndSelfContained(t *testing.T) {
	if psWrap("a") != psWrap("a") {
		t.Fatal("psWrap is not deterministic")
	}
	if psWrap("a") == psWrap("b") {
		t.Fatal("psWrap ignores the command")
	}
}

func TestSpecBuilderIsPlatformNeutral(t *testing.T) {
	// the builder must compile and be testable on Linux: no build tag
	src, err := os.ReadFile("pswrap.go")
	if err != nil {
		t.Fatal(err)
	}
	if strings.Contains(string(src), "//go:build") || strings.Contains(string(src), "+build") {
		t.Fatal("pswrap.go carries a build constraint")
	}
}
