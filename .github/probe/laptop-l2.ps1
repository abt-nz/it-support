# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
<#
Temporary probe (card led_459bfc945f8b), never merged. Laptop step L2, self-contained, Windows PowerShell 5.1.
Shows one test form titled "typed probe", waits for a click in its box, records for at most 5 s and closes. Writes one line of
compact JSON and deletes its files. Keys are recorded only as recorder.cs below says: injected or VK_PACKET events; of a physical
key only the fact. Invented texts only, and nobody types during a run.

  powershell -File laptop-l2.ps1 -Mode off|hook|inproc|both [-Expect <text>] [-WindowMs 5000] [-WaitS 60] [-Control]

The box must be clicked within -WaitS; all the text (both copies) must be sent within -WindowMs of that click.
-Control (CI only, needs inproc or both) changes '-' to 'x' in WM_CHAR at the box.
#>
param(
    [ValidateSet('off', 'hook', 'inproc', 'both')][string]$Mode = 'both',
    [string]$Expect = 'typed-marker-42 typed-marker-42 ',
    [int]$WindowMs = 5000,
    [int]$WaitS = 60,
    [switch]$Control
)
$ErrorActionPreference = 'Stop'
$WindowMs = [Math]::Max(100, [Math]::Min(5000, $WindowMs))
# the copy of recorder.cs; CI fails when they differ
$source = @'
// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov
// Temporary probe (card led_459bfc945f8b), never merged. Built by csc before a run, as a program (a low-level keyboard hook in its own
// process) and as a library (inside the form's process: the message queue before translation, and the text box).
//
// WHAT IS RECORDED. Keys are recorded ONLY from the first click in the test box, for at most 5 s per run; then the keyboard hook is
// removed and the in-process recorder detaches. The hook records only events that are injected (LLKHF_INJECTED) or VK_PACKET, with
// their unit. For a physical key only the fact "physical key" is kept (a line "P"), never which key, its scan code or its time. The
// in-process recorder cannot see the injected flag: it keeps values only for VK_PACKET keys and for characters with no scan code, and
// writes "P" for everything else. A program that re-injects physical keys (a remapper) makes them injected: do not type during a run.
using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;
using System.Windows.Forms;

public class Rec : IMessageFilter
{
    public const int MaxWindowMs = 5000;

    static readonly List<string> lines = new List<string>(4096);
    static readonly Stopwatch clock = new Stopwatch();
    static int windowMs = MaxWindowMs;

    public static int Clamp(int ms) { return Math.Max(100, Math.Min(MaxWindowMs, ms)); }

    static bool Open() { return clock.IsRunning && clock.ElapsedMilliseconds < windowMs; }

    public static string Hex(string s)
    {
        var r = new StringBuilder();
        foreach (char c in s ?? "") r.Append(r.Length == 0 ? "" : " ").Append(((int)c).ToString("x4"));
        return r.ToString();
    }

    // -- what the form's process holds: asked for after the typing

    // every module of this process as "name<TAB>company"
    public static string[] Modules()
    {
        var r = new List<string>();
        foreach (ProcessModule p in Process.GetCurrentProcess().Modules)
        {
            string company = "";
            try { company = p.FileVersionInfo.CompanyName ?? ""; }
            catch (Exception) { company = "?"; }
            r.Add(p.ModuleName.ToLowerInvariant() + "\t" + company.Trim());
        }
        return r.ToArray();
    }

    // -- in the form's process

    static Tap tap;
    static Rec filter;
    static IntPtr boxHandle;
    static bool corrupt;
    static System.Windows.Forms.Timer end;

    static bool Keyish(int m)
    {
        return (m >= 0x100 && m <= 0x109) || (m >= 0x10D && m <= 0x10F) || m == 0x50 || m == 0x51 || m == 0x286 || m == 0xC2 || m == 0x0C || m == 0x302;
    }

    // one message as it may be kept
    public static string Keep(string layer, long ms, int msg, long w, long l, string text)
    {
        bool key = msg == 0x100 || msg == 0x101 || msg == 0x104 || msg == 0x105;
        bool ch = msg == 0x102 || msg == 0x103 || (msg >= 0x106 && msg <= 0x109) || msg == 0x286;
        long scan = (l >> 16) & 0xff;
        if ((key && w != 0xE7) || (ch && scan != 0)) return "P";
        long value = key || ch ? w : (msg == 0x50 || msg == 0x51 ? l : 0);
        return layer + "\t" + ms + "\t" + msg + "\t" + value + "\t" + Hex(text);
    }

    public bool PreFilterMessage(ref Message m)
    {
        if (m.Msg == 0x201 && m.HWnd == boxHandle && !clock.IsRunning)
        {
            clock.Start();
            end = new System.Windows.Forms.Timer();
            end.Interval = windowMs;
            end.Tick += delegate { Detach(); };
            end.Start();
        }
        else if (Open() && Keyish(m.Msg)) lines.Add(Keep("Q", clock.ElapsedMilliseconds, m.Msg, m.WParam.ToInt64(), m.LParam.ToInt64(), ""));
        return false;
    }

    class Tap : NativeWindow
    {
        protected override void WndProc(ref Message m)
        {
            int msg = m.Msg;
            if (!Open() || !Keyish(msg)) { base.WndProc(ref m); return; }
            long w = m.WParam.ToInt64(), l = m.LParam.ToInt64(), ms = clock.ElapsedMilliseconds;
            string s = (msg == 0xC2 || msg == 0x0C) && l != 0 ? Marshal.PtrToStringUni(m.LParam) : "";
            // the control run: a wrong character made here, so that the recording must show it
            if (corrupt && msg == 0x102 && w == '-') { m.WParam = (IntPtr)'x'; w = 'x'; }
            base.WndProc(ref m);
            lines.Add(Keep("T", ms, msg, w, l, s));
        }
    }

    static void Detach()
    {
        if (end != null) { end.Stop(); end = null; }
        if (filter != null) { Application.RemoveMessageFilter(filter); filter = null; }
        if (tap != null) { tap.ReleaseHandle(); tap = null; }
    }

    public static void Attach(TextBox b, int ms, bool corruptIt)
    {
        windowMs = Clamp(ms);
        corrupt = corruptIt;
        boxHandle = b.Handle;
        tap = new Tap();
        tap.AssignHandle(b.Handle);
        filter = new Rec();
        Application.AddMessageFilter(filter);
    }

    public static string[] Lines() { Detach(); return lines.ToArray(); }

    // -- the low-level hook, a process of its own

    delegate IntPtr Hook(int code, IntPtr w, IntPtr l);
    [DllImport("user32.dll", SetLastError = true)] static extern IntPtr SetWindowsHookEx(int id, Hook fn, IntPtr mod, uint tid);
    [DllImport("user32.dll")] static extern bool UnhookWindowsHookEx(IntPtr h);
    [DllImport("user32.dll")] static extern IntPtr CallNextHookEx(IntPtr h, int code, IntPtr w, IntPtr l);
    [DllImport("kernel32.dll")] static extern IntPtr GetModuleHandle(string name);
    [DllImport("user32.dll")] static extern bool SetProcessDPIAware();
    [DllImport("user32.dll")] static extern IntPtr WindowFromPoint(Point p);

    [StructLayout(LayoutKind.Sequential)]
    struct Point { public int x, y; }
    [StructLayout(LayoutKind.Sequential)]
    struct KbdLl { public uint vk, scan, flags, time; public IntPtr extra; }
    [StructLayout(LayoutKind.Sequential)]
    struct MsLl { public Point pt; public uint data, flags, time; public IntPtr extra; }

    // one keyboard hook event as it may be kept
    public static string Key(long ms, int msg, uint vk, uint scan, uint flags, long extra)
    {
        if ((flags & 0x10) == 0 && vk != 0xE7) return "P";
        return "K\t" + ms + "\t" + msg + "\t" + vk + "\t" + scan + "\t" + flags + "\t" + extra;
    }

    static Hook keys, mouse;
    static IntPtr keyHook, mouseHook;

    // args: record file, the box's window handle, the recording time in ms, how long to wait for the click in ms
    public static int Main(string[] args)
    {
        SetProcessDPIAware();
        string outPath = args[0];
        IntPtr box = new IntPtr(long.Parse(args[1]));
        windowMs = Clamp(int.Parse(args[2]));
        int waitMs = int.Parse(args[3]);
        keys = delegate(int code, IntPtr w, IntPtr l)
        {
            if (code >= 0 && Open())
            {
                var k = (KbdLl)Marshal.PtrToStructure(l, typeof(KbdLl));
                lines.Add(Key(clock.ElapsedMilliseconds, (int)w, k.vk, k.scan, k.flags, k.extra.ToInt64()));
            }
            return CallNextHookEx(IntPtr.Zero, code, w, l);
        };
        // The mouse hook records nothing. It installs the keyboard hook inside the click on the box, before any key sent after it.
        mouse = delegate(int code, IntPtr w, IntPtr l)
        {
            if (code >= 0 && (int)w == 0x201 && keyHook == IntPtr.Zero && WindowFromPoint(((MsLl)Marshal.PtrToStructure(l, typeof(MsLl))).pt) == box)
            {
                keyHook = SetWindowsHookEx(13, keys, GetModuleHandle(null), 0);
                clock.Start();
                // whatever happens to the message loop, the process and with it the hook end here
                var guard = new Thread(delegate() { Thread.Sleep(windowMs + 2000); Environment.Exit(3); });
                guard.IsBackground = true;
                guard.Start();
            }
            return CallNextHookEx(IntPtr.Zero, code, w, l);
        };
        mouseHook = SetWindowsHookEx(14, mouse, GetModuleHandle(null), 0);
        if (mouseHook == IntPtr.Zero) return 2;
        var life = Stopwatch.StartNew();
        var t = new System.Windows.Forms.Timer();
        t.Interval = 20;
        t.Tick += delegate
        {
            if (clock.IsRunning && mouseHook != IntPtr.Zero) { UnhookWindowsHookEx(mouseHook); mouseHook = IntPtr.Zero; }
            if (clock.IsRunning ? Open() : life.ElapsedMilliseconds < waitMs) return;
            t.Stop();
            bool removed = keyHook != IntPtr.Zero && UnhookWindowsHookEx(keyHook);
            if (mouseHook != IntPtr.Zero) UnhookWindowsHookEx(mouseHook);
            lines.Add("H\t" + (clock.IsRunning ? 1 : 0) + "\t" + (removed ? 1 : 0) + "\t" + clock.ElapsedMilliseconds);
            File.WriteAllLines(outPath, lines.ToArray());
            Application.ExitThread();
        };
        t.Start();
        File.WriteAllText(outPath + ".ready", "1");
        Application.Run();
        return 0;
    }
}
'@

function Get-Units($s) { (@($s.ToCharArray() | ForEach-Object { '{0:x4}' -f [int]$_ }) -join ' ') }
$withHook = $Mode -eq 'hook' -or $Mode -eq 'both'
$withIn = $Mode -eq 'inproc' -or $Mode -eq 'both'
$dir = Join-Path $env:TEMP ('probe-' + [guid]::NewGuid().ToString('N'))
$st = @{ click = $false; layoutClick = $null; hook = $null; error = $null; box = ''; modules = @(); inLines = @(); layoutEnd = $null }
$out = [ordered]@{ step = 'L2'; mode = $Mode; window_ms = $WindowMs; control = [bool]$Control }
try {
    New-Item -ItemType Directory -Path $dir | Out-Null
    [IO.File]::WriteAllText("$dir\recorder.cs", $source)
    $csc = "$env:windir\Microsoft.NET\Framework64\v4.0.30319\csc.exe"
    foreach ($t in @(@('winexe', 'recorder.exe'), @('library', 'recorder.dll'))) {
        $log = & $csc /nologo "/target:$($t[0])" "/out:$dir\$($t[1])" "$dir\recorder.cs"
        if ($LASTEXITCODE) { throw "csc: $log" }
    }
    Add-Type -AssemblyName System.Windows.Forms, System.Drawing
    # loaded from bytes so that the file can be deleted; off and hook load it only after the typing
    $load = { [void][Reflection.Assembly]::Load([IO.File]::ReadAllBytes("$dir\recorder.dll")) }

    $f = New-Object Windows.Forms.Form
    $f.Text = 'starting'
    $f.StartPosition = 'Manual'
    $f.Location = New-Object Drawing.Point(600, 200)
    $f.Size = New-Object Drawing.Size(520, 240)
    $f.TopMost = $true
    $b = New-Object Windows.Forms.TextBox
    $b.Location = New-Object Drawing.Point(20, 40)
    $b.Size = New-Object Drawing.Size(460, 30)
    $f.Controls.Add($b)
    if ($withIn) { . $load; [Rec]::Attach($b, $WindowMs, [bool]$Control) }

    $close = New-Object Windows.Forms.Timer
    $close.Interval = $WaitS * 1000
    $close.Add_Tick({ $close.Stop(); $f.Close() })
    $b.Add_MouseDown({
        if ($st.click) { return }
        $st.click = $true
        $st.layoutClick = '{0:x8}' -f ([Windows.Forms.InputLanguage]::CurrentInputLanguage.Handle.ToInt64() -band 0xffffffffL)
        $close.Stop(); $close.Interval = $WindowMs + 700; $close.Start()
    })
    $f.Add_Shown({
        try {
            if ($withHook) {
                $a = @("`"$dir\hook.txt`"", $b.Handle.ToInt64(), $WindowMs, ($WaitS * 1000))
                $st.hook = Start-Process "$dir\recorder.exe" -ArgumentList $a -PassThru
                $until = (Get-Date).AddSeconds(15)
                while (-not (Test-Path "$dir\hook.txt.ready")) {
                    if ($st.hook.HasExited -or (Get-Date) -gt $until) { throw 'the hook did not come up' }
                    Start-Sleep -Milliseconds 50
                }
            }
            $f.Activate()
            $close.Start()
            $f.Text = 'typed probe'
        }
        catch { $st.error = "$_"; $f.Close() }
    })
    $f.Add_FormClosing({
        $st.box = $b.Text
        $st.layoutEnd = '{0:x8}' -f ([Windows.Forms.InputLanguage]::CurrentInputLanguage.Handle.ToInt64() -band 0xffffffffL)
    })
    [void]$f.ShowDialog()
    if ($st.error) { throw $st.error }

    if (-not $withIn) { . $load }
    $st.modules = [Rec]::Modules()
    if ($withIn) { $st.inLines = @([Rec]::Lines()) }
    $hookLines = @()
    if ($withHook -and $st.click) {
        if (-not $st.hook.WaitForExit(10000)) { throw 'the hook process did not end' }
        $hookLines = @(Get-Content "$dir\hook.txt")
    }

    $want = Get-Units $Expect
    $physical = @($hookLines + $st.inLines | Where-Object { $_ -eq 'P' }).Count
    $bad = @()
    $out.click = $st.click
    $out.layout_click = $st.layoutClick
    $out.layout_end = $st.layoutEnd
    $out.layouts = @([Windows.Forms.InputLanguage]::InstalledInputLanguages | ForEach-Object { '{0:x8}' -f ($_.Handle.ToInt64() -band 0xffffffffL) })
    $out.build = [Environment]::OSVersion.Version.Build
    $out.expect = $want

    if ($withHook) {
        $down = @(); $up = @(); $other = @(); $extra = @{}; $end = $null
        foreach ($l in $hookLines) {
            $p = $l -split "`t"
            if ($p[0] -eq 'H') { $end = $p }
            if ($p[0] -ne 'K') { continue }
            $msg = [int]$p[2]; $extra[$p[6]] = 1
            if ([int]$p[3] -ne 0xE7) { $other += "ms=$($p[1]) msg=$msg vk=$($p[3]) scan=$($p[4]) flags=$($p[5])" }
            elseif ($msg -eq 0x100 -or $msg -eq 0x104) { $down += '{0:x4}' -f [int]$p[4] }
            else { $up += '{0:x4}' -f [int]$p[4] }
        }
        $h = [ordered]@{ down = ($down -join ' '); up = ($up -join ' '); other = @($other); extra_info = @($extra.Keys)
            physical = @($hookLines | Where-Object { $_ -eq 'P' }).Count; removed = [bool]($end -and $end[2] -eq '1')
            removed_ms = $(if ($end) { [int]$end[3] } else { $null }) }
        $out.hook = $h
        if ($h.down -ne $want -or $h.up -ne $want -or $other.Count) { $bad += 'hook' }
    }
    if ($withIn) {
        $q = @(); $c = @(); $edit = @(); $keydown = 0; $msgs = @()
        foreach ($l in $st.inLines) {
            $p = $l -split "`t"
            if ($p.Count -lt 5) { continue }
            $msg = [int]$p[2]
            if ($msg -eq 0x102) { if ($p[0] -eq 'Q') { $q += '{0:x4}' -f [int]$p[3] } else { $c += '{0:x4}' -f [int]$p[3] } }
            elseif ($msg -eq 0x100) { if ($p[0] -eq 'Q') { $keydown++ } }
            elseif ($msg -eq 0x101) { }
            elseif ($msg -eq 0xC2 -or $msg -eq 0x0C) { $edit += "$($p[0]) msg=$msg $(if ($physical) { 'withheld' } else { $p[4] })" }
            else { $msgs += "$($p[0]) msg=$msg value=$($p[3])" }
        }
        $out.inproc = [ordered]@{ keydown_packet = $keydown; char_queue = ($q -join ' '); char_box = ($c -join ' '); edit = @($edit); other = @($msgs)
            physical = @($st.inLines | Where-Object { $_ -eq 'P' }).Count }
        if ($out.inproc.char_queue -ne $want) { $bad += 'char_queue' }
        if ($out.inproc.char_box -ne $want) { $bad += 'char_box' }
    }
    $got = Get-Units $st.box
    # a physical key seen: the box may hold what the person typed, so it is not written
    $out.text = $(if ($physical) { 'withheld: physical key' } else { $got })
    $out.ok = ($got -ceq $want)
    if (-not $out.ok) { $bad += 'text' }
    $out.first_bad = $(if ($bad.Count) { $bad[0] } else { $null })
    $mods = [ordered]@{}
    foreach ($m in ($st.modules | Sort-Object)) {
        $n, $company = $m -split "`t", 2
        if (-not $company) { $company = '(none)' }
        if (-not $mods.Contains($company)) { $mods[$company] = @() }
        $mods[$company] += $n
    }
    $out.modules = $mods
}
catch { $out.error = "$_" }
finally {
    if ($st.hook -and -not $st.hook.HasExited) { $st.hook.Kill(); [void]$st.hook.WaitForExit(5000) }
    if (Test-Path $dir) { Remove-Item -LiteralPath $dir -Recurse -Force -ErrorAction SilentlyContinue }
    $out.files_deleted = -not (Test-Path $dir)
}
[Console]::Out.WriteLine((ConvertTo-Json -InputObject $out -Depth 6 -Compress))
