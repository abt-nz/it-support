// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov
// Temporary probe (card led_459bfc945f8b), never merged. Built before the runs, as a program (a low-level keyboard hook in its own
// process) and as a library (inside the form's process: the message queue before translation, and the text box).
using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Runtime.InteropServices;
using System.Windows.Forms;

public class Rec : IMessageFilter
{
    static readonly List<string> lines = new List<string>(8192);
    static string outPath;
    static bool corrupt;
    static Tap tap;

    static void Add(string layer, int msg, long a, long b, string extra)
    {
        lines.Add(layer + "\t" + Stopwatch.GetTimestamp() + "\t" + msg + "\t" + a + "\t" + b + "\t" + extra);
    }

    static bool Keyish(int m)
    {
        return (m >= 0x100 && m <= 0x109) || (m >= 0x10D && m <= 0x10F) || m == 0x50 || m == 0x51 || m == 0x286 || m == 0xC2 || m == 0x0C || m == 0x302;
    }

    static void Write()
    {
        Add("END", 0, 0, 0, "");
        File.WriteAllLines(outPath, lines.ToArray());
    }

    // -- in the form's process

    public bool PreFilterMessage(ref Message m)
    {
        if (Keyish(m.Msg)) Add("Q", m.Msg, m.WParam.ToInt64(), m.LParam.ToInt64(), "");
        return false;
    }

    [DllImport("user32.dll")] static extern int GetWindowTextLength(IntPtr h);
    [DllImport("user32.dll")] static extern IntPtr GetKeyboardLayout(uint tid);

    class Tap : NativeWindow
    {
        protected override void WndProc(ref Message m)
        {
            int msg = m.Msg;
            if (!Keyish(msg)) { base.WndProc(ref m); return; }
            long w = m.WParam.ToInt64(), l = m.LParam.ToInt64();
            string s = "";
            if ((msg == 0xC2 || msg == 0x0C) && l != 0) s = Marshal.PtrToStringUni(m.LParam);
            // the control run: a wrong character made here, so that the recording must show it
            if (corrupt && msg == 0x102 && w == '-') { m.WParam = (IntPtr)'x'; w = 'x'; }
            base.WndProc(ref m);
            Add("T", msg, w, l, GetWindowTextLength(Handle) + " " + GetKeyboardLayout(0).ToInt64() + " " + s);
        }
    }

    static List<string> Modules()
    {
        var r = new List<string>();
        foreach (ProcessModule p in Process.GetCurrentProcess().Modules) r.Add(p.ModuleName.ToLowerInvariant());
        return r;
    }

    public static void Attach(Form f, TextBox b, string path, bool corruptIt)
    {
        outPath = path;
        corrupt = corruptIt;
        Application.AddMessageFilter(new Rec());
        b.HandleCreated += delegate { tap = new Tap(); tap.AssignHandle(b.Handle); };
        List<string> atStart = null;
        f.Shown += delegate
        {
            var langs = new List<string>();
            foreach (InputLanguage il in InputLanguage.InstalledInputLanguages) langs.Add((il.Handle.ToInt64() & 0xffffffffL).ToString("x8"));
            Add("L", 0, InputLanguage.CurrentInputLanguage.Handle.ToInt64(), 0, string.Join(",", langs.ToArray()));
            atStart = Modules();
        };
        f.FormClosed += delegate
        {
            var added = new List<string>();
            foreach (string n in Modules()) if (atStart == null || !atStart.Contains(n)) added.Add(n);
            Add("M", 0, added.Count, 0, string.Join(",", added.ToArray()));
            Write();
        };
    }

    // -- the low-level hook, a process of its own

    delegate IntPtr Hook(int code, IntPtr w, IntPtr l);
    [DllImport("user32.dll", SetLastError = true)] static extern IntPtr SetWindowsHookEx(int id, Hook fn, IntPtr mod, uint tid);
    [DllImport("user32.dll")] static extern bool UnhookWindowsHookEx(IntPtr h);
    [DllImport("user32.dll")] static extern IntPtr CallNextHookEx(IntPtr h, int code, IntPtr w, IntPtr l);
    [DllImport("kernel32.dll")] static extern IntPtr GetModuleHandle(string name);

    [StructLayout(LayoutKind.Sequential)]
    struct KbdLl { public uint vk, scan, flags, time; public IntPtr extra; }

    static Hook hook;

    public static int Main(string[] args)
    {
        outPath = args[0];
        string stop = args[1];
        hook = delegate(int code, IntPtr w, IntPtr l)
        {
            if (code >= 0)
            {
                var k = (KbdLl)Marshal.PtrToStructure(l, typeof(KbdLl));
                Add("W", (int)w, k.vk, k.scan, k.flags + " " + k.extra.ToInt64());
            }
            return CallNextHookEx(IntPtr.Zero, code, w, l);
        };
        IntPtr h = SetWindowsHookEx(13, hook, GetModuleHandle(null), 0);
        if (h == IntPtr.Zero) return 2;
        var t = new Timer();
        t.Interval = 50;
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
