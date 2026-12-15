// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package ops

import (
	"encoding/base64"
	"strings"
	"unicode/utf16"
)

// psPrelude makes PowerShell write UTF-8, drops the progress stream (it would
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
//   - $global:LASTEXITCODE=$null / $global:supLastOk=$true: a value left from
//     before the command is never reported.
const psPrelude = "[Console]::OutputEncoding=[System.Text.Encoding]::UTF8;$ProgressPreference='SilentlyContinue';$PSDefaultParameterValues=@{'*:ErrorAction'='Stop'};$global:LASTEXITCODE=$null;$global:supLastOk=$true;"

// psWrap builds the script that powershell.exe runs for one command.
//
// Why a wrapper (PowerShell 5.1 behaviour it relies on):
//   - the exit code of -Command/-EncodedCommand is only 0/1 from the success
//     flag ($?) of the LAST statement, and a non-terminating error earlier in
//     the command does not change it (an Invoke-WebRequest that got HTTP 403
//     came back exit_code 0). The prelude makes cmdlet errors terminating, the
//     catch below reports them and calls `exit 1` itself.
//   - the error text: when -OutputFormat is not given, the session is
//     non-interactive, stderr is redirected and the command arrives encoded,
//     the host writes the error stream as CLIXML (`#< CLIXML <Objs ...>`).
//     psArgs passes `-OutputFormat Text`, which switches that off, and the
//     catch additionally formats the error with Out-String and writes it with
//     [Console]::Error.WriteLine (straight to the stderr handle, never through
//     the host's stream serializer). Warning, verbose and debug lines are
//     written by the host UI as plain text on stdout (not stderr) once
//     -OutputFormat Text is set. In Constrained Language Mode the [Console]
//     call is blocked, so the catch falls back to Write-Error there.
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
func psWrap(command string) string {
	return psPrelude + "\n" +
		"try{\n" +
		"$supBlock=[scriptblock]::Create('" + psQuote(command) + "\n;$global:supLastOk=$?');\n" +
		"& $supBlock\n" +
		"}catch{\n" +
		"$supMsg=($_|Out-String -Width 4096).TrimEnd();\n" +
		"if($ExecutionContext.SessionState.LanguageMode -eq 'FullLanguage'){[Console]::Error.WriteLine($supMsg)}else{Write-Error $supMsg -ErrorAction Continue};\n" +
		"exit 1\n" +
		"}\n" +
		"if(-not $global:supLastOk -and $LASTEXITCODE){exit $LASTEXITCODE}\n" +
		"exit 0"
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
// psWrap (no CLIXML on stderr; warning/verbose/debug as plain text on stdout).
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
