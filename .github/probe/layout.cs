// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov
// Temporary probe (card led_459bfc945f8b), never merged: a keyboard layout change while a text is being typed. Built as a program (a
// low-level keyboard hook in its own process, which also changes the form's layout a set time after the first typed key) and as a
// library (inside the form's process: records the messages in the order the form's thread handles them, and can change the layout
// itself at a chosen character).
using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Runtime.InteropServices;
using System.Threading;
using System.Windows.Forms;

public class Lay : IMessageFilter
{
    const int AppChange = 0x8001; // WM_APP+1: the form's thread changes its own layout

    static readonly List<string> lines = new List<string>(4096);
    static string outPath;

    static void Add(string layer, int msg, long a, long b, string extra)
    {
        long now = Stopwatch.GetTimestamp();
        lock (lines) lines.Add(layer + "\t" + now + "\t" + msg + "\t" + a + "\t" + b + "\t" + extra);
    }

    static void Write()
    {
        Add("END", 0, 0, 0, "");
        lock (lines) File.WriteAllLines(outPath, lines.ToArray());
    }

    static bool Keyish(int m)
    {
        return (m >= 0x100 && m <= 0x109) || (m >= 0x10D && m <= 0x10F) || m == 0x50 || m == 0x51 || m == 0x286 || m == 0xC2 || m == 0x0C;
    }

    [DllImport("user32.dll")] static extern IntPtr GetKeyboardLayout(uint tid);
    [DllImport("user32.dll")] static extern IntPtr ActivateKeyboardLayout(IntPtr hkl, uint flags);
    [DllImport("user32.dll")] static extern int GetWindowTextLength(IntPtr h);
    [DllImport("user32.dll", SetLastError = true)] static extern IntPtr SetWindowsHookEx(int id, Hook fn, IntPtr mod, uint tid);
    [DllImport("user32.dll")] static extern bool UnhookWindowsHookEx(IntPtr h);
    [DllImport("user32.dll")] static extern IntPtr CallNextHookEx(IntPtr h, int code, IntPtr w, IntPtr l);
    [DllImport("user32.dll")] static extern bool PostMessage(IntPtr h, int msg, IntPtr w, IntPtr l);
    [DllImport("user32.dll", SetLastError = true)] static extern uint SendInput(uint n, Input[] inputs, int size);
    [DllImport("user32.dll")] static extern bool SystemParametersInfo(uint action, uint param, IntPtr data, uint winIni);
    [DllImport("kernel32.dll")] static extern IntPtr GetModuleHandle(string name);
    [DllImport("kernel32.dll")] static extern uint GetCurrentThreadId();

    delegate IntPtr Hook(int code, IntPtr w, IntPtr l);

    static string Layout()
    {
        return (GetKeyboardLayout(0).ToInt64() & 0xffffffffL).ToString("x8");
    }

    // -- in the form's process

    static string point = "";
    static long target;
    static int nth, seen;
    static bool corrupt;
    static Tap tap;
    static FormTap formTap;
    static Hook getHook;

    static void Activate(string why)
    {
        IntPtr prev = ActivateKeyboardLayout(new IntPtr(target), 0);
        Add("A", 0, target, prev.ToInt64() & 0xffffffffL, why);
    }

    public bool PreFilterMessage(ref Message m)
    {
        if (!Keyish(m.Msg)) return false;
        Add("Q", m.Msg, m.WParam.ToInt64(), m.LParam.ToInt64(), Layout());
        // between the retrieval of the nth typed key and its translation
        if (point == "filter-down" && m.Msg == 0x100 && (m.WParam.ToInt64() & 0xFFFF) == 0xE7 && ++seen == nth) Activate(point);
        // between the retrieval of the nth character and its handling
        if (point == "filter-char" && m.Msg == 0x102 && ++seen == nth) Activate(point);
        return false;
    }

    [StructLayout(LayoutKind.Sequential)]
    struct Msg { public IntPtr hwnd; public uint message; public IntPtr wParam, lParam; public uint time; public int x, y; }

    class Tap : NativeWindow
    {
        protected override void WndProc(ref Message m)
        {
            int msg = m.Msg;
            if (msg == AppChange) { target = m.LParam.ToInt64(); Activate("app"); return; }
            if (!Keyish(msg)) { base.WndProc(ref m); return; }
            long w = m.WParam.ToInt64(), l = m.LParam.ToInt64();
            // the control run: a wrong character made here, so that the recording must show it
            if (corrupt && msg == 0x102 && w == '-') { m.WParam = (IntPtr)'x'; w = 'x'; }
            base.WndProc(ref m);
            Add("T", msg, w, l, Layout() + " " + GetWindowTextLength(Handle));
        }
    }

    class FormTap : NativeWindow
    {
        protected override void WndProc(ref Message m)
        {
            int msg = m.Msg;
            long w = m.WParam.ToInt64(), l = m.LParam.ToInt64();
            base.WndProc(ref m);
            if (msg == 0x50 || msg == 0x51) Add("F", msg, w, l, Layout());
        }
    }

    public static void Attach(Form f, TextBox b, string path, bool corruptIt, string at, long hkl, int n)
    {
        outPath = path;
        corrupt = corruptIt;
        point = at;
        target = hkl;
        nth = n;
        Application.AddMessageFilter(new Lay());
        b.HandleCreated += delegate { tap = new Tap(); tap.AssignHandle(b.Handle); };
        f.HandleCreated += delegate { formTap = new FormTap(); formTap.AssignHandle(f.Handle); };
        f.Shown += delegate
        {
            if (point != "hook-down") return;
            // a WH_GETMESSAGE hook of the form's own thread, as a hook DLL has it: inside the retrieval of the nth typed key
            getHook = delegate(int code, IntPtr w, IntPtr l)
            {
                if (code >= 0 && w.ToInt64() == 1)
                {
                    var msg = (Msg)Marshal.PtrToStructure(l, typeof(Msg));
                    if (msg.message == 0x100 && (msg.wParam.ToInt64() & 0xFFFF) == 0xE7)
                    {
                        Add("H", (int)msg.message, msg.wParam.ToInt64(), msg.lParam.ToInt64(), Layout());
                        if (++seen == nth) Activate(point);
                    }
                }
                return CallNextHookEx(IntPtr.Zero, code, w, l);
            };
            if (SetWindowsHookEx(3, getHook, IntPtr.Zero, GetCurrentThreadId()) == IntPtr.Zero) Add("H", 0, -1, 0, "no hook");
        };
        f.FormClosed += delegate { Write(); };
    }

    // -- the second process: low-level hook and the change of the layout from outside

    [StructLayout(LayoutKind.Sequential)]
    struct KbdLl { public uint vk, scan, flags, time; public IntPtr extra; }

    [StructLayout(LayoutKind.Sequential)]
    struct Ki { public ushort vk, scan; public uint flags, time; public IntPtr extra; public uint pad1, pad2; }

    [StructLayout(LayoutKind.Sequential)]
    struct Input { public uint type; public Ki ki; }

    static Input Key(ushort vk, ushort scan, bool up)
    {
        var i = new Input();
        i.type = 1;
        i.ki.vk = vk;
        i.ki.scan = scan;
        i.ki.flags = up ? 2u : 0u;
        return i;
    }

    static Hook lowHook;
    static long first;

    // args: record, stop file, box window, way (none, request, app, hotkey), delay after the first typed key in us, layout to change to
    public static int Main(string[] args)
    {
        outPath = args[0];
        string stop = args[1];
        var box = new IntPtr(long.Parse(args[2]));
        string way = args[3];
        long delay = long.Parse(args[4]);
        long hkl = long.Parse(args[5]);
        // SPI_SETLANGTOGGLE: read the language hot key from the registry again
        if (way == "hotkey") SystemParametersInfo(0x5B, 0, IntPtr.Zero, 0);
        var fire = new ManualResetEvent(false);
        var change = new Thread(delegate()
        {
            fire.WaitOne();
            long at = first + delay * Stopwatch.Frequency / 1000000;
            while (Stopwatch.GetTimestamp() < at) Thread.SpinWait(20);
            long result = 0;
            Add("C", 0, delay, 0, way + " begin");
            if (way == "request") result = PostMessage(box, 0x50, IntPtr.Zero, new IntPtr(hkl)) ? 1 : 0;
            if (way == "app") result = PostMessage(box, AppChange, IntPtr.Zero, new IntPtr(hkl)) ? 1 : 0;
            if (way == "hotkey")
            {
                // Left Alt + Left Shift, the language hot key
                var keys = new Input[] { Key(0xA4, 0x38, false), Key(0xA0, 0x2A, false), Key(0xA0, 0x2A, true), Key(0xA4, 0x38, true) };
                result = SendInput(4, keys, Marshal.SizeOf(typeof(Input)));
            }
            Add("C", 0, delay, result, way + " done");
        });
        change.IsBackground = true;
        change.Priority = ThreadPriority.Highest;
        change.Start();
        lowHook = delegate(int code, IntPtr w, IntPtr l)
        {
            if (code >= 0)
            {
                var k = (KbdLl)Marshal.PtrToStructure(l, typeof(KbdLl));
                Add("W", (int)w, k.vk, k.scan, k.flags + " " + k.extra.ToInt64());
                if (first == 0 && (int)w == 0x100 && k.vk == 0xE7)
                {
                    first = Stopwatch.GetTimestamp();
                    if (way != "none") fire.Set();
                }
            }
            return CallNextHookEx(IntPtr.Zero, code, w, l);
        };
        IntPtr h = SetWindowsHookEx(13, lowHook, GetModuleHandle(null), 0);
        if (h == IntPtr.Zero) return 2;
        var t = new System.Windows.Forms.Timer();
        t.Interval = 20;
        t.Tick += delegate
        {
            if (!File.Exists(stop)) return;
            t.Stop();
            UnhookWindowsHookEx(h);
            Write();
            Application.ExitThread();
        };
        t.Start();
        File.WriteAllText(outPath + ".ready", "1");
        Application.Run();
        return 0;
    }
}
