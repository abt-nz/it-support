# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
<#
Temporary probe (card led_459bfc945f8b), never merged. Laptop step L3 (and L6), self-contained, Windows PowerShell 5.1.
A small C# program, built and run as a process of its own, clicks the box of the laptop-l2.ps1 form and sends the units as the
agent's sendUnicodeText does: KEYEVENTF_UNICODE, down and up for each UTF-16 unit, one SendInput call for each event.
Run it while laptop-l2.ps1 shows its form (it waits -WaitFormS for it). Writes one line of compact JSON and deletes its files.

  powershell -File laptop-l3.ps1 [-Text 'typed-marker-42 '] [-Repeat 2] [-GapMs 500] [-OneArray] [-PauseMs 5]

-OneArray: one SendInput call for all events of a copy. -PauseMs: a pause after each unit (not with -OneArray).
-Title: the title of the laptop-l2.ps1 form.
-FromLayout, -ToLayout, -ChangeAt (CI only): post the first layout to the box before the click and the second after that many units.
-PlainKey (CI only): after the text, one ordinary key with a scan code, to see that the recorder keeps it out of its record.
#>
param(
    [string]$Text = 'typed-marker-42 ',
    [int]$Repeat = 2,
    [int]$GapMs = 500,
    [switch]$OneArray,
    [int]$PauseMs = 0,
    [int]$AfterClickMs = 0,
    [int]$WaitFormS = 30,
    [string]$Title = 'typed probe',
    [string]$FromLayout = '0',
    [string]$ToLayout = '0',
    [int]$ChangeAt = 11,
    [switch]$PlainKey
)
$ErrorActionPreference = 'Stop'
$source = @'
using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;

static class Sender
{
    [StructLayout(LayoutKind.Sequential)] struct Mouse { public int dx, dy; public uint data, flags, time; public IntPtr extra; }
    [StructLayout(LayoutKind.Sequential)] struct Keybd { public ushort vk, scan; public uint flags, time; public IntPtr extra; }
    [StructLayout(LayoutKind.Explicit)] struct Union { [FieldOffset(0)] public Mouse mi; [FieldOffset(0)] public Keybd ki; }
    [StructLayout(LayoutKind.Sequential)] struct Input { public uint type; public Union u; }
    [StructLayout(LayoutKind.Sequential)] struct Rect { public int left, top, right, bottom; }

    delegate bool Enum(IntPtr h, IntPtr p);
    [DllImport("user32.dll", SetLastError = true)] static extern uint SendInput(uint n, Input[] inputs, int size);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)] static extern IntPtr FindWindow(string cls, string title);
    [DllImport("user32.dll")] static extern bool EnumChildWindows(IntPtr h, Enum fn, IntPtr p);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)] static extern int GetClassName(IntPtr h, StringBuilder s, int n);
    [DllImport("user32.dll")] static extern bool GetWindowRect(IntPtr h, out Rect r);
    [DllImport("user32.dll")] static extern bool SetCursorPos(int x, int y);
    [DllImport("user32.dll")] static extern bool SetProcessDPIAware();
    [DllImport("user32.dll")] static extern bool PostMessage(IntPtr h, int msg, IntPtr w, IntPtr l);
    [DllImport("winmm.dll")] static extern uint timeBeginPeriod(uint ms);

    static int calls, failed;

    static void Send(params Input[] e)
    {
        calls++;
        if (SendInput((uint)e.Length, e, Marshal.SizeOf(typeof(Input))) != e.Length) failed++;
    }

    static Input Key(ushort scan, uint flags)
    {
        var i = new Input();
        i.type = 1;
        i.u.ki.scan = scan;
        i.u.ki.flags = flags;
        return i;
    }

    static Input Button(uint flags)
    {
        var i = new Input();
        i.u.mi.flags = flags;
        return i;
    }

    // args: the units as hex joined by '.', copies, gap ms, one array, pause ms, ms after the click, seconds to wait for the form, plain key,
    // the form's title, layout before the click, layout during the text, after how many units
    static int Main(string[] a)
    {
        SetProcessDPIAware();
        var units = new List<ushort>();
        foreach (string s in a[0].Split('.')) units.Add(Convert.ToUInt16(s, 16));
        int copies = int.Parse(a[1]), gap = int.Parse(a[2]), pause = int.Parse(a[4]), afterClick = int.Parse(a[5]);
        bool oneArray = a[3] == "1";
        IntPtr box = IntPtr.Zero;
        var wait = Stopwatch.StartNew();
        while (box == IntPtr.Zero && wait.Elapsed.TotalSeconds < int.Parse(a[6]))
        {
            IntPtr top = FindWindow(null, a[8]);
            if (top != IntPtr.Zero)
                EnumChildWindows(top, delegate(IntPtr h, IntPtr p)
                {
                    var name = new StringBuilder(256);
                    GetClassName(h, name, 256);
                    if (name.ToString().Contains(".EDIT.")) box = h;
                    return true;
                }, IntPtr.Zero);
            if (box == IntPtr.Zero) Thread.Sleep(100);
        }
        if (box == IntPtr.Zero) return 2;
        Thread.Sleep(500);
        timeBeginPeriod(1);
        Rect r;
        GetWindowRect(box, out r);
        SetCursorPos(r.left + (r.right - r.left) / 2, r.top + (r.bottom - r.top) / 2);
        long from = Convert.ToInt64(a[9], 16), to = Convert.ToInt64(a[10], 16);
        int changeAt = int.Parse(a[11]), sent = 0;
        if (from != 0)
        {
            PostMessage(box, 0x50, IntPtr.Zero, new IntPtr(from));
            Thread.Sleep(300);
        }
        Send(Button(2));
        Send(Button(4));
        Thread.Sleep(afterClick);
        var took = new List<string>();
        for (int c = 0; c < copies; c++)
        {
            if (c > 0) Thread.Sleep(gap);
            var sw = Stopwatch.StartNew();
            if (oneArray)
            {
                var all = new List<Input>();
                foreach (ushort u in units) { all.Add(Key(u, 4)); all.Add(Key(u, 6)); }
                Send(all.ToArray());
            }
            else
                foreach (ushort u in units)
                {
                    Send(Key(u, 4));
                    Send(Key(u, 6));
                    if (++sent == changeAt && to != 0) PostMessage(box, 0x50, IntPtr.Zero, new IntPtr(to));
                    if (pause > 0) Thread.Sleep(pause);
                }
            took.Add(sw.Elapsed.TotalMilliseconds.ToString("0.0", System.Globalization.CultureInfo.InvariantCulture));
        }
        if (a[7] == "1")
        {
            Thread.Sleep(100);
            Send(Key(0x1E, 8));  // KEYEVENTF_SCANCODE
            Send(Key(0x1E, 10));
        }
        Console.WriteLine("{\"step\":\"L3\",\"calls\":" + calls + ",\"failed\":" + failed + ",\"copy_ms\":[" + string.Join(",", took.ToArray()) + "]}");
        return failed == 0 ? 0 : 1;
    }
}
'@
$dir = Join-Path $env:TEMP ('probe-' + [guid]::NewGuid().ToString('N'))
$code = 1
try {
    New-Item -ItemType Directory -Path $dir | Out-Null
    [IO.File]::WriteAllText("$dir\sender.cs", $source)
    $log = & "$env:windir\Microsoft.NET\Framework64\v4.0.30319\csc.exe" /nologo /target:exe "/out:$dir\sender.exe" "$dir\sender.cs"
    if ($LASTEXITCODE) { throw "csc: $log" }
    $units = (@($Text.ToCharArray() | ForEach-Object { '{0:x4}' -f [int]$_ }) -join '.')
    $line = & "$dir\sender.exe" $units $Repeat $GapMs ([int][bool]$OneArray) $PauseMs $AfterClickMs $WaitFormS ([int][bool]$PlainKey) $Title $FromLayout $ToLayout $ChangeAt
    $code = $LASTEXITCODE
    if ($code -eq 2) { $line = '{"step":"L3","error":"no form"}' }
}
catch { $line = ConvertTo-Json -Compress -InputObject @{ step = 'L3'; error = "$_" } }
finally { if (Test-Path $dir) { Remove-Item -LiteralPath $dir -Recurse -Force -ErrorAction SilentlyContinue } }
[Console]::Out.WriteLine($line)
exit $code
