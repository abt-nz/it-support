# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
# Temporary probe (card led_459bfc945f8b), never merged: checks laptop-l2.ps1 and laptop-l3.ps1 on a CI runner.
$ErrorActionPreference = 'Stop'
$here = $PSScriptRoot
$work = Join-Path $env:RUNNER_TEMP 'laptop-check'
New-Item -ItemType Directory -Force $work | Out-Null
$script:failures = @()
function Assert($name, $cond) { if (-not $cond) { $script:failures += $name; Write-Host "FAIL $name" } }

# the copy inside laptop-l2.ps1 is recorder.cs
$ps = (Get-Content -Raw "$here\laptop-l2.ps1") -replace "`r", ''
$cs = (Get-Content -Raw "$here\recorder.cs") -replace "`r", ''
Assert 'embedded recorder.cs' ($ps.Contains("`$source = @'`n$cs'@"))

# the rules for what is kept of a key, without a keyboard
Add-Type -Path "$here\recorder.cs" -ReferencedAssemblies System.Windows.Forms
Assert 'physical key, hook' ([Rec]::Key(1, 0x100, 0x41, 0x1E, 0, 0) -ceq 'P')
Assert 'packet, hook' ([Rec]::Key(1, 0x100, 0xE7, 0x2D, 0x10, 0) -like 'K*')
Assert 'physical key, queue' ([Rec]::Keep('Q', 1, 0x100, 0x41, 0x1E0001, '') -ceq 'P')
Assert 'physical char, box' ([Rec]::Keep('T', 1, 0x102, 0x61, 0x1E0001, '') -ceq 'P')
Assert 'packet char, box' ([Rec]::Keep('T', 1, 0x102, 0x61, 1, '') -like 'T*')
Assert 'clamp' ([Rec]::Clamp(20000) -eq 5000)

function Run($name, [string[]]$l2, [hashtable]$l3 = @{}) {
    $p = Start-Process powershell -ArgumentList (@('-NoProfile', '-File', "`"$here\laptop-l2.ps1`"") + $l2) -NoNewWindow -PassThru `
        -RedirectStandardOutput "$work\$name.json" -RedirectStandardError "$work\$name.err"
    $sent = & "$here\laptop-l3.ps1" @l3
    if (-not $p.WaitForExit(120000)) { $p.Kill(); throw "$name`: the form did not end" }
    $lines = @(Get-Content "$work\$name.json")
    Assert "$name one line" ($lines.Count -eq 1)
    $r = $lines[-1] | ConvertFrom-Json
    $short = $lines[-1] -replace ',"modules":\{.*\},"files_deleted"', ',"files_deleted"'
    Write-Host "== $name`n$sent`n$short"
    Assert "$name no error" (-not $r.error)
    Assert "$name clicked" $r.click
    Assert "$name files deleted" $r.files_deleted
    $mods = @($r.modules.PSObject.Properties | ForEach-Object { $_.Value })
    Write-Host "modules: $($mods.Count); companies: $(@($r.modules.PSObject.Properties.Name) -join ' | ')"
    Assert "$name modules" ($mods.Count -gt 20 -and $mods -contains 'user32.dll' -and $mods -contains 'system.windows.forms.ni.dll')
    $r
}
$want = @(('typed-marker-42 typed-marker-42 ').ToCharArray() | ForEach-Object { '{0:x4}' -f [int]$_ }) -join ' '

foreach ($mode in 'off', 'hook', 'inproc', 'both') {
    $r = Run "clean-$mode" @('-Mode', $mode)
    Assert "clean-$mode ok" ($r.ok -and -not $r.first_bad -and $r.text -ceq $want)
    Assert "clean-$mode layers" (($null -ne $r.hook) -eq ($mode -in 'hook', 'both') -and ($null -ne $r.inproc) -eq ($mode -in 'inproc', 'both'))
    if ($r.hook) { Assert "clean-$mode hook" ($r.hook.down -ceq $want -and $r.hook.removed -and $r.hook.physical -eq 0 -and $r.hook.removed_ms -le 6000) }
    if ($r.inproc) { Assert "clean-$mode inproc" ($r.inproc.char_box -ceq $want -and $r.inproc.physical -eq 0) }
}
$r = Run 'wrong-sent-both' @('-Mode', 'both') @{ Text = 'typed-markexx42 ' }
Assert 'wrong sent seen at the hook' ($r.first_bad -ceq 'hook' -and -not $r.ok)
$r = Run 'wrong-sent-inproc' @('-Mode', 'inproc') @{ Text = 'typed-markexx42 ' }
Assert 'wrong sent seen in the queue' ($r.first_bad -ceq 'char_queue')
$r = Run 'changed-char' @('-Mode', 'both', '-Control')
Assert 'changed WM_CHAR seen at the box' ($r.first_bad -ceq 'char_box' -and $r.hook.down -ceq $want -and $r.inproc.char_queue -ceq $want -and -not $r.ok)
foreach ($mode in 'hook', 'inproc', 'both') {
    # the second copy comes after the recording time: in the box, in no record
    $r = Run "time-$mode" @('-Mode', $mode, '-WindowMs', '1500') @{ GapMs = 1700 }
    $first = $want.Substring(0, 16 * 5 - 1)
    Assert "time-$mode box has both" ($r.text -ceq $want)
    if ($r.hook) { Assert "time-$mode hook gone" ($r.hook.removed -and $r.hook.down -ceq $first -and $r.hook.removed_ms -ge 1500 -and $r.hook.removed_ms -lt 2000) }
    if ($r.inproc) { Assert "time-$mode inproc gone" ($r.inproc.char_box -ceq $first -and $r.inproc.char_queue -ceq $first) }
}
$r = Run 'clamped' @('-Mode', 'hook', '-WindowMs', '60000')
Assert 'clamped to 5 s' ($r.window_ms -eq 5000 -and $r.hook.removed_ms -ge 5000 -and $r.hook.removed_ms -lt 5500)
$r = Run 'one-array' @('-Mode', 'both') @{ OneArray = $true }
Assert 'one array ok' ($r.ok -and -not $r.first_bad)
$r = Run 'pauses' @('-Mode', 'both') @{ PauseMs = 5 }
Assert 'pauses ok' ($r.ok -and -not $r.first_bad)
# an ordinary injected key: the hook keeps it (injected), the in-process record only says that there was one, the text is withheld
$r = Run 'plain-key' @('-Mode', 'both') @{ PlainKey = $true }
Assert 'plain key at the hook' (@($r.hook.other).Count -eq 2)
Assert 'plain key kept out in process' ($r.inproc.physical -ge 2 -and $r.inproc.char_box -ceq $want -and $r.text -like 'withheld*')

Assert 'no probe files left' (-not (Get-ChildItem $env:TEMP -Filter 'probe-*' -ErrorAction SilentlyContinue))
if ($script:failures.Count) { Write-Host "$($script:failures.Count) failures: $($script:failures -join '; ')"; exit 1 }
Write-Host 'ALL CHECKS PASSED'
