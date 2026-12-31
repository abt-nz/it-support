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
Assert 'layout ctrl, hook' ([Rec]::Key(7, 0x101, 0xA2, 0x21D, 0x80, 0) -ceq "layout-ctrl`t7")
Assert 'layout ctrl press, hook' ([Rec]::Key(1, 0x100, 0xA2, 0x21D, 0, 0) -ceq 'P')
Assert 'other ctrl release, hook' ([Rec]::Key(1, 0x101, 0xA2, 0x1D, 0x80, 0) -ceq 'P')
Assert 'ctrl release without press, queue' ([Rec]::Keep('Q', 1, 0x101, 0x11, 0xC01D0001L, '') -ceq 'layout-ctrl')
Assert 'ctrl press, queue' ([Rec]::Keep('Q', 1, 0x100, 0x11, 0x001D0001L, '') -ceq 'P')
Assert 'ctrl release after press, queue' ([Rec]::Keep('Q', 1, 0x101, 0x11, 0xC01D0001L, '') -ceq 'P')
Assert 'clamp' ([Rec]::Clamp(20000) -eq 5000)

$script:n = 0
function Run($name, [string[]]$l2, [hashtable]$l3 = @{}) {
    $title = "typed probe ci-$((++$script:n))"
    $p = Start-Process powershell -ArgumentList (@('-NoProfile', '-File', "`"$here\laptop-l2.ps1`"", '-Title', "`"$title`"") + $l2) -NoNewWindow -PassThru `
        -RedirectStandardOutput "$work\$name.json" -RedirectStandardError "$work\$name.err"
    $sent = & "$here\laptop-l3.ps1" @l3 -Title $title
    if (-not $p.WaitForExit(120000)) { $p.Kill(); throw "$name`: the form did not end" }
    $lines = @(Get-Content "$work\$name.json")
    Assert "$name two lines" ($lines.Count -eq 2)
    $form = $lines[0] | ConvertFrom-Json
    Assert "$name form line" ($form.title -ceq $title -and @($form.rect).Count -eq 4 -and $form.box_centre[0] -gt $form.rect[0] -and $form.box_centre[1] -lt $form.rect[3])
    $r = $lines[-1] | ConvertFrom-Json
    $short = $lines[-1] -replace ',"modules":\{.*\},"files_deleted"', ',"files_deleted"'
    Write-Host "== $name`n$($lines[0])`n$sent`n$short"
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
    # the second copy comes after the recording time, before the form closes: in the box, in no record
    $r = Run "time-$mode" @('-Mode', $mode, '-WindowMs', '800') @{ GapMs = 1100 }
    $first = $want.Substring(0, 16 * 5 - 1)
    Assert "time-$mode box has both" ($r.text -ceq $want)
    if ($r.hook) { Assert "time-$mode hook gone" ($r.hook.removed -and $r.hook.down -ceq $first -and $r.hook.removed_ms -ge 800 -and $r.hook.removed_ms -lt 1100) }
    if ($r.inproc) { Assert "time-$mode inproc gone" ($r.inproc.char_box -ceq $first -and $r.inproc.char_queue -ceq $first) }
}
$r = Run 'clamped' @('-Mode', 'hook', '-WindowMs', '60000')
Assert 'clamped to 5 s' ($r.window_ms -eq 5000 -and $r.hook.removed_ms -lt 5500)
$r = Run 'one-array' @('-Mode', 'both') @{ OneArray = $true }
Assert 'one array ok' ($r.ok -and -not $r.first_bad)
$r = Run 'pauses' @('-Mode', 'both') @{ PauseMs = 5 }
Assert 'pauses ok' ($r.ok -and -not $r.first_bad)
# an ordinary injected key: the hook keeps it (injected), the in-process record only says that there was one, the text is withheld
$r = Run 'plain-key' @('-Mode', 'both') @{ PlainKey = $true }
Assert 'plain key at the hook' (@($r.hook.other).Count -eq 2)
Assert 'plain key kept out in process' ($r.inproc.physical -ge 2 -and $r.inproc.char_box -ceq $want -and $r.text -like 'withheld*')

foreach ($mode in 'off', 'hook', 'both') {
    $r = Run "layout-$mode" @('-Mode', $mode) @{ FromLayout = '04190419'; ToLayout = '04090409' }
    Assert "layout-$mode changed" ($r.layout_before -ceq '04190419' -and $r.layout_after_first -ceq '04090409' -and $r.layout_end -ceq '04090409')
    Assert "layout-$mode right and not withheld" ($r.ok -and -not $r.first_bad -and $r.text -ceq $want)
    if ($r.hook) { Assert "layout-$mode layout-ctrl" ($r.hook.layout_ctrl -ge 1 -and $r.hook.physical -eq 0 -and @($r.hook.other).Count -eq 0) }
    if ($r.inproc) { Assert "layout-$mode inproc" ($r.inproc.physical -eq 0) }
}

$csc = "$env:windir\Microsoft.NET\Framework64\v4.0.30319\csc.exe"
[IO.File]::WriteAllText("$work\foreign.cs", @'
using System;
using System.Diagnostics;
using System.IO;
using System.Runtime.InteropServices;
using System.Threading;
using System.Windows.Forms;

// waits for the second packet key with scan 0x2D, then sends one Backspace and two X keys
static class Foreign
{
    delegate IntPtr Hook(int code, IntPtr w, IntPtr l);
    [DllImport("user32.dll")] static extern IntPtr SetWindowsHookEx(int id, Hook fn, IntPtr mod, uint tid);
    [DllImport("user32.dll")] static extern IntPtr CallNextHookEx(IntPtr h, int code, IntPtr w, IntPtr l);
    [DllImport("kernel32.dll")] static extern IntPtr GetModuleHandle(string name);
    [DllImport("user32.dll")] static extern void keybd_event(byte vk, byte scan, uint flags, UIntPtr extra);
    [StructLayout(LayoutKind.Sequential)] struct KbdLl { public uint vk, scan, flags, time; public IntPtr extra; }
    static Hook hook;
    static int seen;

    static void Tap(byte vk, byte scan) { keybd_event(vk, scan, 0, UIntPtr.Zero); keybd_event(vk, scan, 2, UIntPtr.Zero); }

    static void Main(string[] args)
    {
        hook = delegate(int code, IntPtr w, IntPtr l)
        {
            if (code >= 0 && (int)w == 0x100)
            {
                var k = (KbdLl)Marshal.PtrToStructure(l, typeof(KbdLl));
                if (k.vk == 0xE7 && k.scan == 0x2D && ++seen == 2)
                    ThreadPool.QueueUserWorkItem(delegate { Tap(0x08, 0x0E); Tap(0x58, 0x2D); Tap(0x58, 0x2D); });
            }
            return CallNextHookEx(IntPtr.Zero, code, w, l);
        };
        if (SetWindowsHookEx(13, hook, GetModuleHandle(null), 0) == IntPtr.Zero) return;
        var end = new System.Windows.Forms.Timer();
        end.Interval = 60000;
        end.Tick += delegate { Application.Exit(); };
        end.Start();
        File.WriteAllText(args[0], "1");
        Application.Run();
    }
}
'@)
$log = & $csc /nologo /target:winexe "/out:$work\foreign.exe" "$work\foreign.cs"
if ($LASTEXITCODE) { throw "csc: $log" }
$foreign = Start-Process "$work\foreign.exe" -ArgumentList "`"$work\foreign.ready`"" -PassThru
try {
    $until = (Get-Date).AddSeconds(15)
    while (-not (Test-Path "$work\foreign.ready")) {
        if ($foreign.HasExited -or (Get-Date) -gt $until) { throw 'the foreign program did not come up' }
        Start-Sleep -Milliseconds 50
    }
    $r = Run 'foreign-keys' @('-Mode', 'hook', '-Expect', '"typed-marker-42 "') @{ Repeat = 1 }
}
finally { if (-not $foreign.HasExited) { $foreign.Kill() } }
$downs = @($r.hook.events | Where-Object { $_ -match ' down ' -and $_ -notmatch ' vk=e7 ' })
Write-Host "foreign downs: $($downs -join ' / ')"
Assert 'foreign keys plain' ($downs.Count -eq 3 -and $downs[0] -match 'vk=08 scan=000e' -and $downs[1] -match 'vk=58 scan=002d' -and $downs[2] -match 'vk=58 scan=002d')
Assert 'foreign keys listed as other' (@($r.hook.other).Count -eq 6)
Assert 'foreign keys: text written and wrong' ($r.hook.physical -eq 0 -and -not $r.ok -and $r.first_bad -ceq 'hook' -and $r.text -notlike 'withheld*')

Assert 'no probe files left' (-not (Get-ChildItem $env:TEMP -Filter 'probe-*' -ErrorAction SilentlyContinue))
if ($script:failures.Count) { Write-Host "$($script:failures.Count) failures: $($script:failures -join '; ')"; exit 1 }
Write-Host 'ALL CHECKS PASSED'
