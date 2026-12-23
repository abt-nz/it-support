// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package ops

import (
	"crypto/sha256"
	"encoding/base64"
	"fmt"
	"strings"
	"unicode/utf16"
)

// psPrelude makes PowerShell write UTF-8 (not in Constrained Language Mode,
// where the [Console] call is blocked; see psCLM), drops the progress stream (it would
// otherwise land in the output as noise), makes every CMDLET and advanced
// function error terminating, and resets the exit-code state the wrapper
// reads after the command.
//
//   - $PSDefaultParameterValues=@{'*:ErrorAction'='Stop'} is used instead of
//     $ErrorActionPreference='Stop' on purpose. In Windows PowerShell 5.1 the
//     preference also applies to a NATIVE program's redirected stderr: with
//     `git ... 2>&1` each stderr line becomes a NativeCommandError ErrorRecord
//     and Stop would throw on the first one although the program succeeded
//     (PowerShell 7.2+ stopped doing that, 5.1 still does). A default
//     -ErrorAction parameter only reaches cmdlets and advanced functions, so
//     Write-Error / Invoke-WebRequest / Get-Item failures stop the command
//     while native stderr stays under the default Continue. Statement-
//     terminating errors (missing command, .NET exception, `throw`) are caught
//     by psWrap's try without any preference. An explicit -ErrorAction on a
//     cmdlet still wins; a command's own $ErrorActionPreference no longer
//     changes what the guard sees for cmdlets.
//   - in Constrained Language Mode the default is set by index, into the
//     dictionary the session already has: assigning a hashtable to the
//     variable converts it to DefaultParameterDictionary, not a core type,
//     which that mode refuses (the script would go on without Stop).
//   - $global:LASTEXITCODE=$null / $global:supLastOk=$true: a value left from
//     before the command is never reported.
const psPrelude = "$supClm=\"$($ExecutionContext.SessionState.LanguageMode)\" -eq 'ConstrainedLanguage';if(-not $supClm){[Console]::OutputEncoding=[System.Text.Encoding]::UTF8};$ProgressPreference='SilentlyContinue';if(-not $supClm){$PSDefaultParameterValues=@{'*:ErrorAction'='Stop'}}else{$PSDefaultParameterValues['*:ErrorAction']='Stop'};$global:LASTEXITCODE=$null;$global:supLastOk=$true;"

// psCLM ends line 1 of the wrapper: the branch for Constrained Language Mode
// (AppLocker, App Control, __PSLockdownPolicy), which blocks
// [scriptblock]::Create. It runs the command inside that mode and ends the
// script, so line 2 on is only reached outside it.
//
//   - %s is clmMark, the first stdout line: it tells the daemon to decode the
//     output (clmout.go). Start-Sleep lets the daemon see it before any later
//     stderr.
//   - the command stands once in the script, in the quoted literal of line 3.
//     Substring cuts that literal (quotes included) out of the script's own
//     text (%04d: the offsets psWrapScript computes), the inner
//     Invoke-Expression evaluates it to the command and the outer one runs it,
//     which Invoke-Expression always does under the session's language mode.
//   - -ErrorAction Continue keeps the default 'Stop' off Invoke-Expression
//     itself (it would reach the command's preference variables); cmdlets in
//     the command still get it. catch{throw} makes a statement-terminating
//     error stop the command: the host prints it, exit code 1.
const psCLM = "if($supClm){'%s';Start-Sleep -Milliseconds 100;$supSrc=$MyInvocation.MyCommand.Definition;try{&{Invoke-Expression (Invoke-Expression $supSrc.Substring(%04d,$supSrc.Length-%04d)) -ErrorAction Continue}}catch{throw};if(-not $global:supLastOk -and $LASTEXITCODE){exit $LASTEXITCODE};exit 0}"

// clmMark is the line psCLM prints first: deterministic for one command and
// never produced by accident (it starts with the control character 0x1E).
func clmMark(command string) string {
	sum := sha256.Sum256([]byte(command))
	return fmt.Sprintf("\x1esup-clm %x", sum[:8])
}

// psWrap builds the script that powershell.exe runs for one command.
//
// Why a wrapper (PowerShell 5.1 behaviour it relies on):
//   - the exit code of -Command/-EncodedCommand is only 0/1 from the success
//     flag ($?) of the LAST statement, and a non-terminating error earlier in
//     the command does not change it (an Invoke-WebRequest that got HTTP 403
//     came back exit_code 0). The prelude makes cmdlet errors terminating, the
//     catch below reports them and calls `exit 1` itself.
//   - the error text: when the session is non-interactive, stderr is
//     redirected and the command arrives encoded, the host writes its error
//     stream as CLIXML (`#< CLIXML <Objs ...>`). `-OutputFormat Text` (psArgs)
//     stops that only from PowerShell 6.2 on; Windows PowerShell 5.1 probably
//     writes CLIXML whatever it says. The daemon turns it into text
//     (clixml.go). The catch still formats the error with Out-String and writes
//     it with [Console]::Error.WriteLine (straight to the stderr handle, never
//     through the host's stream serializer). The Write-Error fallback of the
//     catch is for a command that switched its own session to Constrained
//     Language Mode, where [Console] is blocked.
//   - a session that STARTS in Constrained Language Mode never gets past line 1
//     (psCLM). Its errors go through the host, as warnings, verbose and debug
//     lines and a Write-Error with its own -ErrorAction do in either mode.
//   - the user's command is a single-quoted PowerShell literal (every quote
//     character PowerShell treats as a single quote is doubled, see psQuote):
//     nothing in it can end the literal, so no `$`, double quote, here-string
//     terminator or smart quote can break the wrapper, and it costs 1x the
//     command size (the whole script is then UTF-16LE base64'd, which is what
//     the 32767-char command line limit is measured against). It is PARSED by
//     [scriptblock]::Create inside the try: a syntax error is an ordinary
//     exception (exit 1, plain text), not a parse error of the whole script
//     raised before any try runs.
//   - `exit N` in the command ends the host with N (ExitException is not
//     catchable); `return` just ends the script block; the command's own
//     try/catch handle their errors as before (the wrapper's catch only sees
//     what escapes them).
//   - the exit code of a command that ends with a native program: `$?` after
//     `& $block` only says whether the invocation raised an error, not
//     whether the block's last statement succeeded. So `;$global:supLastOk=$?`
//     is appended INSIDE the block (after a newline, so a trailing `# comment`
//     cannot swallow it); it records the last user statement's success.
//     `return` and `exit` skip it, which is right. Afterwards, if that last
//     statement failed and left a nonzero $LASTEXITCODE, that code is the exit
//     code; otherwise 0.
//   - error positions: a syntax error and an exception text point into the
//     user's command (the block is compiled from it). A cmdlet's Write-Error
//     is the exception: PowerShell records its call site, which is the
//     wrapper's `& $supBlock` line, so that one shows wrapper text next to
//     the message (checked on pwsh 7.4: the ErrorRecord carries no user
//     position; ScriptStackTrace has it but also the wrapper frames).
func psWrap(command string) string { return psWrapScript("", command) }

// psWrapScript is psWrap with pre put in front of line 1 (ASCII, one line).
// Only tests pass it, to start the script in Constrained Language Mode.
func psWrapScript(pre, command string) string {
	const open = "try{\n" +
		"$supBlock=[scriptblock]::Create("
	const tail = ");\n" +
		"& $supBlock\n" +
		"}catch{\n" +
		"$supMsg=($_|Out-String -Width 4096).TrimEnd();\n" +
		"if($ExecutionContext.SessionState.LanguageMode -eq 'FullLanguage'){[Console]::Error.WriteLine($supMsg)}else{Write-Error $supMsg -ErrorAction Continue};\n" +
		"exit 1\n" +
		"}\n" +
		"if(-not $global:supLastOk -and $LASTEXITCODE){exit $LASTEXITCODE}\n" +
		"exit 0"
	mark := clmMark(command)
	line1 := func(from, rest int) string { return pre + psPrelude + fmt.Sprintf(psCLM, mark, from, rest) + "\n" }
	// The literal is script[from : len(script)-len(tail)]. All text around it
	// is ASCII, so these byte counts are PowerShell's UTF-16 offsets, and %04d
	// keeps the length of line 1 fixed.
	from := len(line1(0, 0)) + len(open)
	return line1(from, from+len(tail)) + open + "'" + psQuote(command) + "\n;$global:supLastOk=$?'" + tail
}

// psQuote escapes s for use inside a PowerShell single-quoted string: every
// character the PowerShell tokenizer treats as a single quote (' and the
// typographic U+2018, U+2019, U+201A, U+201B) is doubled. Nothing else is
// special inside such a string.
func psQuote(s string) string {
	return strings.NewReplacer(
		"'", "''",
		"‘", "‘‘",
		"’", "’’",
		"‚", "‚‚",
		"‛", "‛‛",
	).Replace(s)
}

// psArgs are the powershell.exe arguments (after the program name) for one
// command; the script goes in -EncodedCommand only. -OutputFormat Text: see
// psWrap (it stops CLIXML only from PowerShell 6.2 on; before that clixml.go
// converts it).
func psArgs(command string) []string {
	return []string{"-NoLogo", "-NoProfile", "-NonInteractive", "-OutputFormat", "Text", "-EncodedCommand", encodePS(psWrap(command))}
}

func encodePS(s string) string {
	u := utf16.Encode([]rune(s))
	b := make([]byte, 2*len(u))
	for i, v := range u {
		b[2*i] = byte(v)
		b[2*i+1] = byte(v >> 8)
	}
	return base64.StdEncoding.EncodeToString(b)
}
