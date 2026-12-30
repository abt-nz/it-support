# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""support_exec shell=wsl: a bash script for the PC user's WSL, run by the existing `exec` / `job_start` ops as PowerShell
(run_as=user: WSL belongs to the logged-on user). Pure functions, no relay state.

``build_command`` makes the PowerShell source: it looks for wsl.exe and the distribution, tries a first command, then runs the
script under Linux ``timeout``. The script travels as base64 and is sourced from a pipe, so it needs no quoting and its stdin
stays empty; of what the model supplied only the two names, which match their patterns, stand in the source as they are.
``failure`` reads the line the source prints when WSL did not run the script, which tells that apart from the script's own exit
code."""
from __future__ import annotations

import base64
import re

from . import uia

SCRIPT_MAX = 7000  # UTF-8 bytes of a script (after CRLF -> LF): the command line of powershell.exe holds it (test_wsl.py)
GRACE_S = 15  # the PC's own timeout lies this far behind the Linux one
MARKER = "@@WSL@@"
DISTRIBUTION_RE = r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}"  # fullmatch; no leading "-", so it cannot be an option of wsl.exe
USER_RE = r"[a-z_][a-z0-9_-]{0,31}"  # fullmatch
WHY = {
    "not_installed": "this PC has no WSL",
    "no_distribution": "WSL has no distribution for this Windows user",
    "distribution_not_found": "the PC user has no WSL distribution of this name; list them with shell=powershell run_as=user: wsl -l -q",
    "cannot_start": "the distribution did not start a script (unknown linux_user, no bash, timeout or base64 in it, or WSL itself failed)",
}
CODES = tuple(WHY)


class WslError(ValueError):
    """A refusal before anything is sent; the message begins with its code."""


def build_command(script: str, distribution: str, user: str, inner_s: int, nonce: str) -> str:
    """The PowerShell source that runs ``script`` in WSL under ``timeout inner_s``. "" for ``distribution`` / ``user`` = WSL's own
    default. ``nonce`` marks the failure lines of this call. Raises WslError."""
    for what, value, pattern in (("distribution", distribution, DISTRIBUTION_RE), ("linux_user", user, USER_RE)):
        if value and not re.fullmatch(pattern, value):
            raise WslError(f"bad_request: {what} must match {pattern}")
    raw = script.replace("\r\n", "\n").encode("utf-8")
    if len(raw) > SCRIPT_MAX:
        raise WslError(f"script_too_long: the WSL script is {len(raw)} bytes of UTF-8, at most {SCRIPT_MAX}: write it to a file in "
                       "parts, then run the file")
    b64 = base64.b64encode(raw).decode("ascii")
    if not uia._B64_RE.match(b64):  # an empty script; base64 has no other way out of its letters
        raise WslError("bad_request: command is empty")
    names = [f"'{part}'" for flag, value in (("-d", distribution), ("-u", user)) if value for part in (flag, value)]
    # Single-quoted strings only in the arguments of wsl.exe: Windows PowerShell 5.1 loses double quotes inside them.
    command = "\n".join((
        f"$m='{MARKER}{nonce}:';$env:WSL_UTF8='1';$w=\"$env:SystemRoot\\System32\\wsl.exe\"",
        "if(-not(Test-Path -LiteralPath $w)){$m+'not_installed';exit 1}",
        f"$a=@({','.join(names)});$d='{distribution}'",
        # a wsl.exe too old for WSL_UTF8 lists the names in UTF-16: the NULs go
        "$l=@((& $w -l -q)|%{([string]$_).Replace([string][char]0,'').Trim()}|?{$_})",
        "if($LASTEXITCODE -or -not $l.Count){$m+'no_distribution';exit 1}",
        "if($d -and $l -notcontains $d){$m+'distribution_not_found';exit 1}",
        # a first run tells "cannot start" from the script's own exit code
        "& $w @a --exec timeout 60 bash -c 'type base64 >/dev/null&&exit 42' >$null",
        "if($LASTEXITCODE -ne 42){$m+'cannot_start';exit 1}",
        # --exec: no login shell expands the arguments. cd: the Linux home, not /mnt/c/... No here-string for the script: bash
        # before 5.1 writes one to a temporary file, and when that fails it sources nothing and exits 0.
        f"& $w @a --exec timeout -k 5 {int(inner_s)} bash -c 'cd;b=$1;shift;. <(echo $b|base64 -d)' wsl {b64}",
        "exit $LASTEXITCODE",
    )) + "\n"
    if uia.encoded_length(command) > uia.MAX_ENCODED:  # not reached while SCRIPT_MAX holds
        raise WslError("script_too_long: the WSL script is too long for one command line: write it to a file in parts, then run the file")
    return command


def failure(stdout: str, nonce: str) -> str:
    """The code of CODES that the source of ``build_command`` printed, or "". Only a line with this call's ``nonce`` counts: output of
    the script cannot pass for one."""
    prefix = f"{MARKER}{nonce}:"
    for line in stdout.splitlines() if nonce else ():
        if line.startswith(prefix) and line[len(prefix):] in CODES:
            return line[len(prefix):]
    return ""
