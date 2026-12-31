// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov
// Temporary probe (card led_459bfc945f8b), never merged: the form of the live steps as a prebuilt program, without PowerShell.
using System;
using System.Drawing;
using System.Text;
using System.Windows.Forms;

static class Program
{
    [STAThread]
    static void Main(string[] a)
    {
        Console.OutputEncoding = Encoding.UTF8;
        var f = new Form();
        f.StartPosition = FormStartPosition.Manual;
        f.Location = new Point(600, 200);
        f.Size = new Size(520, 240);
        f.TopMost = true;
        var b = new TextBox();
        b.Location = new Point(20, 40);
        b.Size = new Size(460, 30);
        f.Controls.Add(b);
        var t = new Timer();
        t.Interval = int.Parse(a[0]);
        t.Tick += delegate { Console.Out.WriteLine("text=" + b.Text); f.Close(); };
        t.Start();
        f.ShowDialog();
    }
}
