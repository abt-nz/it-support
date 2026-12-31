// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov
// Temporary probe (card led_459bfc945f8b), never merged. Built by csc before a run, as a program (a low-level keyboard hook in its own
// process) and as a library (inside the form's process: the message queue before translation, and the text box).
//
// WHAT IS RECORDED. Keys are recorded ONLY from the first click in the test box, for at most 5 s per run; then the keyboard hook is
// removed and the in-process recorder detaches. The hook records only events that are injected (LLKHF_INJECTED) or VK_PACKET, with
// their unit. For a physical key only the fact "physical key" is kept (a line "P"), never which key, its scan code or its time. The
// in-process recorder cannot see the injected flag: it keeps values only for VK_PACKET keys and for characters with no scan code, and
// writes "P" for everything else. One exception, "layout-ctrl": the left-Ctrl release that Windows itself adds at a layout change
// (ru to en-US; scan 0x21D, not marked injected). The in-process recorder sees it as a Ctrl release without a press. A program that re-injects physical keys (a remapper) makes them injected: do not type during a run.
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

    static bool ctrlDown;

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
        if ((msg == 0x100 || msg == 0x104) && w == 0x11) ctrlDown = true;
        if (msg == 0x101 && w == 0x11 && scan == 0x1D && (l & 0x1000000) == 0 && !ctrlDown) return "layout-ctrl";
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
    [DllImport("user32.dll")] static extern bool IsWindowVisible(IntPtr h);

    [StructLayout(LayoutKind.Sequential)]
    struct Point { public int x, y; }
    [StructLayout(LayoutKind.Sequential)]
    struct KbdLl { public uint vk, scan, flags, time; public IntPtr extra; }
    [StructLayout(LayoutKind.Sequential)]
    struct MsLl { public Point pt; public uint data, flags, time; public IntPtr extra; }

    // one keyboard hook event as it may be kept
    public static string Key(long ms, int msg, uint vk, uint scan, uint flags, long extra)
    {
        if ((flags & 0x10) == 0 && vk == 0xA2 && scan == 0x21D && (flags & 0x80) != 0) return "layout-ctrl\t" + ms;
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
            // a closed form ends the recording at once
            if (IsWindowVisible(box) && (clock.IsRunning ? Open() : life.ElapsedMilliseconds < waitMs)) return;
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
