# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""uia.ps1 as the relay sends it, run by a real PowerShell against a fake UI Automation: a Chromium window whose page appears only after the
first query. The CI job `python` runs it in PowerShell 7 on Linux, the job `windows` in Windows PowerShell 5.1 (IT_SUPPORT_TEST_POWERSHELL,
`--noconftest`: only it_support.uia is imported). Real UI Automation is not covered here (for the field check: tools/ci/check-uia-field.py
in the job `windows`)."""
from __future__ import annotations

import base64
import json
import os
import re
import shutil
import subprocess
import time
from pathlib import Path

import pytest

from it_support import uia

SHELL = os.environ.get("IT_SUPPORT_TEST_POWERSHELL") or shutil.which("pwsh")
pytestmark = pytest.mark.skipif(not SHELL, reason="no PowerShell")


@pytest.fixture(scope="module", autouse=True)
def own_pwsh_cache(tmp_path_factory):
    """pwsh processes share ~/.cache/powershell, and starts at the same moment in two xdist workers can crash it
    (PowerShell/PowerShell#26528): each worker gets a cache of its own. Windows PowerShell 5.1 ignores the variable."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("XDG_CACHE_HOME", str(tmp_path_factory.mktemp("pwsh-cache")))
        yield


def not_crashed(p) -> None:
    """Fails the test when pwsh itself crashed at start (it can still exit with code 0)."""
    out = p.stdout.decode("utf-8", "replace")
    if "The PowerShell process will exit" in out:
        pytest.fail(f"pwsh itself crashed at start, the script did not run (exit code {p.returncode}); its output:\n"
                    f"{out[-2000:]}\n{p.stderr.decode('utf-8', 'replace')[-2000:]}")


# C# 5 (Windows PowerShell 5.1). FromHandle gives the next frame of the window, so an element taken earlier stays asleep.
FAKE = r"""$ErrorActionPreference='Stop'
Microsoft.PowerShell.Utility\Add-Type -TypeDefinition @'
using System;
using System.Collections.Generic;
namespace System.Windows.Automation {
  public enum TreeScope { Element = 1, Children = 2 }
  public class Condition { public static readonly Condition TrueCondition = new Condition(); }
  public class AutomationPattern { public string ProgrammaticName; public AutomationPattern(string n) { ProgrammaticName = n; } }
  public class ControlType { public string ProgrammaticName = ""; }
  public struct Box {
    public double X, Y, Width, Height; public bool IsEmpty { get { return Width < 0; } }  // as Rect: only Rect.Empty
    public static Box Make(double x, double y, double w, double h) { Box b = new Box(); b.X = x; b.Y = y; b.Width = w; b.Height = h; return b; }
  }
  public class AutomationProperty { }
  public class ValueInfo {
    AutomationElement el; public ValueInfo(AutomationElement e) { el = e; }
    public bool IsReadOnly { get { return el.ReadOnly; } }
    public string Value { get { Console.Out.WriteLine("VALUE-READ"); Console.Out.Flush(); return el.NextValue(); } }
  }
  public class ValuePattern {
    public static readonly AutomationPattern Pattern = new AutomationPattern("ValuePatternIdentifiers.Pattern");
    public ValueInfo Current; public ValuePattern(AutomationElement e) { Current = new ValueInfo(e); }
  }
  // the Text pattern gives its read-only flag for the whole document and nothing else: a read of text, of the selection or of what is
  // visible is printed (CheckRun fails on it) and throws
  public class TextAttribute { }
  public class TextRange {
    AutomationElement el; public TextRange(AutomationElement e) { el = e; }
    public object GetAttributeValue(TextAttribute a) {
      if (a != TextPattern.IsReadOnlyAttribute) throw new ArgumentException("attribute");
      Console.Out.WriteLine("FLAG-READ"); Console.Out.Flush();
      if (el.TextFlag == "broken") throw new InvalidOperationException("SECRET-EXCEPTION");
      if (el.TextFlag == "unsupported") return AutomationElement.NotSupported;
      if (el.TextFlag == "mixed") return TextPattern.MixedAttributeValue;
      return el.TextFlag == "yes";
    }
    public string GetText(int max) { Console.Out.WriteLine("TEXT-READ"); Console.Out.Flush(); throw new InvalidOperationException("SECRET-TEXT"); }
  }
  public class TextPattern {
    public static readonly AutomationPattern Pattern = new AutomationPattern("TextPatternIdentifiers.Pattern");
    public static readonly TextAttribute IsReadOnlyAttribute = new TextAttribute();
    public static readonly object MixedAttributeValue = new object();
    AutomationElement el; public TextPattern(AutomationElement e) { el = e; }
    public TextRange DocumentRange { get { return new TextRange(el); } }
    public TextRange[] GetSelection() { Console.Out.WriteLine("TEXT-READ"); Console.Out.Flush(); throw new InvalidOperationException("SECRET-TEXT"); }
    public TextRange[] GetVisibleRanges() { Console.Out.WriteLine("TEXT-READ"); Console.Out.Flush(); throw new InvalidOperationException("SECRET-TEXT"); }
  }
  public class Info {
    public string Name = "", AutomationId = "", ClassName = ""; public ControlType ControlType = new ControlType();
    public bool IsEnabled = true, IsOffscreen = false; public int ProcessId = 0, NativeWindowHandle = 0; public Box BoundingRectangle;
    public bool IsKeyboardFocusable = false;
  }
  public class InvokePattern {
    public static readonly AutomationPattern Pattern = new AutomationPattern("InvokePatternIdentifiers.Pattern");
    AutomationElement el; public InvokePattern(AutomationElement e) { el = e; }
    public void Invoke() { if (el.Pats.Contains("select")) el.Selected = true; Console.Out.WriteLine("INVOKED " + el.Current.Name); Console.Out.Flush(); }
  }
  public class SelectionInfo { public bool IsSelected; }
  public class SelectionItemPattern {
    public static readonly AutomationPattern Pattern = new AutomationPattern("SelectionItemPatternIdentifiers.Pattern");
    AutomationElement el; public SelectionItemPattern(AutomationElement e) { el = e; }
    public SelectionInfo Current { get { SelectionInfo i = new SelectionInfo(); i.IsSelected = el.Selected; return i; } }
    public void Select() { el.Selected = true; }
  }
  public class ExpandInfo { public string ExpandCollapseState; }
  public class ExpandCollapsePattern {
    public static readonly AutomationPattern Pattern = new AutomationPattern("ExpandCollapsePatternIdentifiers.Pattern");
    AutomationElement el; public ExpandCollapsePattern(AutomationElement e) { el = e; }
    public ExpandInfo Current { get { ExpandInfo i = new ExpandInfo(); i.ExpandCollapseState = el.Expanded ? "Expanded" : "Collapsed"; return i; } }
    public void Expand() { Set(true); }
    public void Collapse() { Set(false); }
    void Set(bool v) { if (el.Pats.Contains("broken")) throw new InvalidOperationException("the tree broke"); el.Expanded = v; }
  }
  public class WindowInfo { public string WindowVisualState = "Normal"; }
  public class WindowPattern {
    public static readonly AutomationPattern Pattern = new AutomationPattern("WindowPatternIdentifiers.Pattern");
    public WindowInfo Current = new WindowInfo();
  }
  public class AutomationElement {
    public static AutomationElement RootElement = new AutomationElement();
    public static List<AutomationElement> Frames = new List<AutomationElement>(); static int frame = 0;
    public static List<AutomationElement> Others = new List<AutomationElement>();  // further top-level windows
    public string Pats = ""; public bool Selected = false, Expanded = false, Broken = false;  // Broken: its children cannot be listed
    public Info Current = new Info(); public string State = ""; public AutomationElement Parent; public List<AutomationElement> Kids = new List<AutomationElement>();
    public void Add(AutomationElement k) { k.Parent = this; Kids.Add(k); }
    public AutomationElement[] FindAll(TreeScope s, Condition c) { List<AutomationElement> l = new List<AutomationElement>(); l.Add(Frames[0]); l.AddRange(Others); return l.ToArray(); }
    public static Dictionary<long, AutomationElement> Windows = new Dictionary<long, AutomationElement>();  // what else has a handle
    public void SetFocus() { Console.Out.WriteLine("FOCUSED " + Current.Name); Console.Out.Flush(); }
    public static AutomationElement FromHandle(IntPtr h) {
      if (h.ToInt64() != 4242) {
        AutomationElement w; if (!Windows.TryGetValue(h.ToInt64(), out w)) throw new ArgumentException("handle");
        Console.Out.WriteLine("LOOKED " + h.ToInt64()); return w;
      }
      Console.Out.WriteLine("AGAIN"); if (frame < Frames.Count - 1) frame++;
      if (Frames[frame].State == "gone") throw new InvalidOperationException("gone");
      return Frames[frame];
    }
    // the field check: the focus moves one place along FocusList at each look, a value one along Values at each read
    public static readonly AutomationProperty IsPasswordProperty = new AutomationProperty();
    public static readonly object NotSupported = new object();
    public static List<AutomationElement> FocusList = new List<AutomationElement>(); static int focusAt = 0;
    public static AutomationElement FocusedElement { get {
      if (FocusList.Count == 0) return null; AutomationElement e = FocusList[focusAt]; if (focusAt < FocusList.Count - 1) focusAt++; return e; } }
    public int[] Rid = new int[0]; public string Password = ""; public bool ReadOnly = false;
    public string TextFlag = "no";  // what the Text pattern says of IsReadOnly: no, yes, mixed, unsupported, broken
    public List<string> Values = new List<string>(); int valueAt = 0;
    public string NextValue() { if (Values.Count == 0) return ""; string v = Values[valueAt]; if (valueAt < Values.Count - 1) valueAt++; return v; }
    public int[] GetRuntimeId() { return Rid; }
    public object GetCurrentPropertyValue(AutomationProperty p, bool ignoreDefaultValue) {
      if (p != IsPasswordProperty) throw new ArgumentException("property");
      if (Password == "broken") throw new InvalidOperationException("SECRET-EXCEPTION");
      if (Password == "unsupported") { if (ignoreDefaultValue) return NotSupported; return false; }
      return Password == "yes";
    }
    public AutomationPattern[] GetSupportedPatterns() {
      List<AutomationPattern> l = new List<AutomationPattern>();
      if (Current.ControlType.ProgrammaticName == "ControlType.Button" || Pats.Contains("invoke")) l.Add(InvokePattern.Pattern);
      if (Pats.Contains("select")) l.Add(SelectionItemPattern.Pattern);
      if (Pats.Contains("expand")) l.Add(ExpandCollapsePattern.Pattern);
      return l.ToArray();
    }
    public object GetCurrentPattern(AutomationPattern p) {
      bool has = Array.IndexOf(GetSupportedPatterns(), p) >= 0;
      if (p == InvokePattern.Pattern && has) return new InvokePattern(this);
      if (p == SelectionItemPattern.Pattern && has) return new SelectionItemPattern(this);
      if (p == ExpandCollapsePattern.Pattern && has) return new ExpandCollapsePattern(this);
      if (p == WindowPattern.Pattern && State != "") { WindowPattern w = new WindowPattern(); w.Current.WindowVisualState = State; return w; }
      if (p == ValuePattern.Pattern && Pats.Contains("value")) return new ValuePattern(this);
      if (p == TextPattern.Pattern && Pats.Contains("text")) return new TextPattern(this);
      throw new InvalidOperationException("pattern");
    }
  }
  public class TreeWalker {
    public static readonly TreeWalker ControlViewWalker = new TreeWalker();
    public static readonly TreeWalker RawViewWalker = new TreeWalker();
    public AutomationElement GetFirstChild(AutomationElement e) { if (e.Broken) throw new InvalidOperationException("gone"); return e.Kids.Count > 0 ? e.Kids[0] : null; }
    public AutomationElement GetNextSibling(AutomationElement e) { int i = e.Parent.Kids.IndexOf(e) + 1; return i < e.Parent.Kids.Count ? e.Parent.Kids[i] : null; }
    public AutomationElement GetParent(AutomationElement e) { return e.Parent; }
  }
}
namespace Sup {
  public static class Dpi {
    public static long Front = 0;
    public static bool Aware = false;  // whether the process can become per-monitor aware
    public static List<long> Fronts = new List<long>();  // what is in front at each look, one on each time; the last one stays
    public static IntPtr GetForegroundWindow() {
      if (Fronts.Count == 0) return new IntPtr(Front);
      long h = Fronts[0]; if (Fronts.Count > 1) Fronts.RemoveAt(0);
      Console.Out.WriteLine("FRONT " + h); Console.Out.Flush(); return new IntPtr(h);
    }
    // the window check: the windows in Z order (the topmost first), their titles and processes
    public static List<long> Order = new List<long>();
    public static Dictionary<long, string> Titles = new Dictionary<long, string>();
    public static Dictionary<long, long> Pids = new Dictionary<long, long>();
    public static List<long> Invisible = new List<long>();
    public static List<long> Throwing = new List<long>();  // GetWindowText of these fails
    public static long Shell = 0;
    public static IntPtr GetShellWindow() { return new IntPtr(Shell); }
    public static bool IsWindowVisible(IntPtr h) { return !Invisible.Contains(h.ToInt64()); }
    public static uint GetWindowThreadProcessId(IntPtr h, out uint p) {
      long v; p = Pids.TryGetValue(h.ToInt64(), out v) ? (uint)v : 0; return 1;
    }
    public static int GetWindowText(IntPtr h, System.Text.StringBuilder s, int n) {
      if (Throwing.Contains(h.ToInt64())) throw new InvalidOperationException("SECRET-EXCEPTION");
      string t; if (!Titles.TryGetValue(h.ToInt64(), out t)) return 0;
      if (t.Length > n - 1) t = t.Substring(0, n - 1);
      s.Length = 0; s.Append(t); return t.Length;
    }
    public static IntPtr SetThreadDpiAwarenessContext(IntPtr c) { return new IntPtr(Aware ? 1 : 0); }  // 0: as without the class
    public static Dictionary<long, long> Roots = new Dictionary<long, long>();   // GA_ROOT of a handle, else the handle itself
    public static Dictionary<long, long> Owners = new Dictionary<long, long>();  // GA_ROOTOWNER, likewise
    public static Dictionary<long, long> Owned = new Dictionary<long, long>();   // GW_OWNER: the window that owns it, else none
    public static IntPtr GetWindow(IntPtr h, uint c) {
      if (c == 2) {  // GW_HWNDNEXT: the window below in the Z order
        int i = Order.IndexOf(h.ToInt64()); return i >= 0 && i + 1 < Order.Count ? new IntPtr(Order[i + 1]) : IntPtr.Zero;
      }
      if (c != 4) throw new ArgumentException("command");
      long v; return Owned.TryGetValue(h.ToInt64(), out v) ? new IntPtr(v) : IntPtr.Zero;
    }
    public static List<long[]> Spots = new List<long[]>();  // {x, y, w, h, handle} on the screen, the topmost first; elsewhere: no window
    public static IntPtr GetAncestor(IntPtr h, uint f) {
      if (f != 2 && f != 3) throw new ArgumentException("flag");
      long v; return (f == 2 ? Roots : Owners).TryGetValue(h.ToInt64(), out v) ? new IntPtr(v) : h;
    }
    public static IntPtr WindowFromPoint(long p) {
      int x = unchecked((int)(p & 0xffffffffL)), y = unchecked((int)(p >> 32));
      Console.Out.WriteLine("POINT " + x + " " + y); Console.Out.Flush();
      foreach (long[] s in Spots) if (x >= s[0] && y >= s[1] && x < s[0] + s[2] && y < s[1] + s[3]) return new IntPtr(s[4]);
      return IntPtr.Zero;
    }
    // activate: whether the window is minimized (Stuck: it stays so), and what SetForegroundWindow gets, call by call (none left: refused)
    public static bool Iconic = false, Stuck = false;
    public static List<bool> Answers = new List<bool>();
    public static long Popup = 0;
    public static IntPtr GetLastActivePopup(IntPtr h) { return Popup != 0 ? new IntPtr(Popup) : h; }
    public static bool SetForegroundWindow(IntPtr h) {
      Console.Out.WriteLine("SETFG " + h.ToInt64()); Console.Out.Flush();
      if (Answers.Count == 0) return false;
      bool ok = Answers[0]; Answers.RemoveAt(0); if (ok) Front = h.ToInt64(); return ok;
    }
    public static bool IsIconic(IntPtr h) { return Iconic; }
    public static bool ShowWindowAsync(IntPtr h, int c) {
      Console.Out.WriteLine("SHOW " + h.ToInt64() + " " + c); Console.Out.Flush();
      if (c != 6 && c != 9) throw new ArgumentException("command");  // SW_MINIMIZE, SW_RESTORE
      if (Stuck) return true;
      Iconic = c == 6;
      System.Windows.Automation.AutomationElement w = System.Windows.Automation.AutomationElement.Frames[0];
      if (w.State != "") w.State = Iconic ? "Minimized" : "Normal";
      return true;
    }
  }
}
'@
function Add-Type{}
if(-not (Get-Alias sleep -ErrorAction SilentlyContinue)){ function sleep{ param([int]$m) [Threading.Thread]::Sleep($m) } }
function FakeEl($o){
  $e=New-Object System.Windows.Automation.AutomationElement
  $e.Current.Name=[string]$o.n; $e.Current.AutomationId=[string]$o.id; $e.Current.ClassName=[string]$o.c; $e.State=[string]$o.state
  $e.Current.ControlType.ProgrammaticName='ControlType.'+$o.t; $e.Current.NativeWindowHandle=4242
  if($o.h){ $e.Current.NativeWindowHandle=[int]$o.h }
  if($o.rect){ $e.Current.BoundingRectangle=[System.Windows.Automation.Box]::Make($o.rect[0],$o.rect[1],$o.rect[2],$o.rect[3]) }
  $e.Current.IsOffscreen=[bool]$o.off; $e.Current.IsEnabled=-not $o.dis; $e.Current.IsKeyboardFocusable=[bool]$o.kf
  $e.Pats=[string]$o.p; $e.Expanded=$e.Pats.Contains('open'); if($o.pid){ $e.Current.ProcessId=[int]$o.pid }
  $e.Broken=[bool]$o.broken
  foreach($k in $o.k){ if($k){ $e.Add((FakeEl $k)) } }
  $e
}
$fake=[Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('FRAMES'))|ConvertFrom-Json
foreach($f in $fake.f){ [System.Windows.Automation.AutomationElement]::Frames.Add((FakeEl $f)) }
foreach($f in $fake.o){ if($f){ [System.Windows.Automation.AutomationElement]::Others.Add((FakeEl $f)) } }
$scr=$fake.s
if($scr){
  [Sup.Dpi]::Front=[long]$scr.front; [Sup.Dpi]::Popup=[long]$scr.popup; [Sup.Dpi]::Iconic=[bool]$scr.iconic; [Sup.Dpi]::Stuck=[bool]$scr.stuck
  foreach($q in $scr.roots){ $key=[long]$q[0]; [Sup.Dpi]::Roots[$key]=[long]$q[1] }
  foreach($q in $scr.owners){ $key=[long]$q[0]; [Sup.Dpi]::Owners[$key]=[long]$q[1] }
  foreach($q in $scr.owned){ $key=[long]$q[0]; [Sup.Dpi]::Owned[$key]=[long]$q[1] }
  foreach($q in $scr.spots){ [Sup.Dpi]::Spots.Add([long[]]$q) }
  foreach($q in $scr.answers){ [Sup.Dpi]::Answers.Add([bool]$q) }
  foreach($q in $scr.windows){ if($q){ $key=[long]$q.h; [System.Windows.Automation.AutomationElement]::Windows[$key]=(FakeEl $q) } }
  if($scr.back){  # during the pause before the last read another window takes the foreground
    Remove-Item Alias:sleep -Force -ErrorAction SilentlyContinue
    function sleep{ param([int]$m) if($m -eq 200){ [Sup.Dpi]::Front=[long]$scr.back }; [Threading.Thread]::Sleep($m) }
  }
}
$win=$fake.w
if($win){
  foreach($q in $win.windows){
    $key=[long]$q.h; [Sup.Dpi]::Order.Add($key); [Sup.Dpi]::Titles[$key]=[string]$q.title; [Sup.Dpi]::Pids[$key]=[long]$q.pid
    if($q.owner){ [Sup.Dpi]::Owned[$key]=[long]$q.owner }
    if($q.hidden){ [Sup.Dpi]::Invisible.Add($key) }
    if($q.broken){ [Sup.Dpi]::Throwing.Add($key) }
  }
  foreach($q in $win.roots){ $key=[long]$q[0]; [Sup.Dpi]::Roots[$key]=[long]$q[1] }
  foreach($q in $win.spots){ [Sup.Dpi]::Spots.Add([long[]]$q) }
  foreach($q in $win.fronts){ [Sup.Dpi]::Fronts.Add([long]$q) }
  [Sup.Dpi]::Shell=[long]$win.shell
  [Sup.Dpi]::Aware=[bool]$win.aware
}
function CheckEl($o){
  $e=New-Object System.Windows.Automation.AutomationElement
  $e.Current.ControlType.ProgrammaticName='ControlType.'+$o.t; $e.Current.Name=[string]$o.n; $e.Current.AutomationId=[string]$o.id
  $e.Current.IsOffscreen=[bool]$o.off; $e.Current.ProcessId=[int]$o.pid
  $e.Current.BoundingRectangle=[System.Windows.Automation.Box]::Make($o.rect[0],$o.rect[1],$o.rect[2],$o.rect[3])
  $e.Pats=[string]$o.p; $e.Password=[string]$o.pw; $e.ReadOnly=[bool]$o.ro; $e.Rid=[int[]]$o.rid; $e.TextFlag=[string]$o.tro
  foreach($v in $o.v){ $e.Values.Add([string]$v) }
  $e
}
if($fake.check){
  $top=New-Object System.Windows.Automation.AutomationElement
  $top.Current.ControlType.ProgrammaticName='ControlType.Window'; $top.Current.NativeWindowHandle=4242
  $top.Parent=[System.Windows.Automation.AutomationElement]::RootElement
  # a dialog this window owns: UI Automation shows it as a child of its owner, with its own window handle
  $dlg=New-Object System.Windows.Automation.AutomationElement
  $dlg.Current.ControlType.ProgrammaticName='ControlType.Window'; $dlg.Current.NativeWindowHandle=5151; $top.Add($dlg)
  $made=@(); foreach($o in $fake.check.els){ $x=CheckEl $o; if($o.dlg){ $dlg.Add($x) }else{ $top.Add($x) }; $made+=$x }
  foreach($i in $fake.check.focus){
    if($i -lt 0){ [System.Windows.Automation.AutomationElement]::FocusList.Add($null) }
    else{ [System.Windows.Automation.AutomationElement]::FocusList.Add($made[$i]) }
  }
  $at=$fake.check.win
  if($at){ $top.Current.BoundingRectangle=[System.Windows.Automation.Box]::Make($at[0],$at[1],$at[2],$at[3]) }
  [System.Windows.Automation.AutomationElement]::RootElement.Current.BoundingRectangle=[System.Windows.Automation.Box]::Make(0,0,$fake.check.width,720)
  [Sup.Dpi]::Front=$fake.check.front
  [Sup.Dpi]::Aware=[bool]$fake.check.aware
}
"""


def button(name):
    return {"n": name, "t": "Button"}


CAPTION = {"t": "Pane", "k": [button("Minimize"), button("Restore"), button("Close")]}


def web(*kids):
    return {"n": "The page", "t": "Document", "id": "RootWebArea", "k": list(kids)}


def window(*pages, cls="Chrome_WidgetWin_1", state=""):
    """One state of the window: the caption buttons and a web view with these pages."""
    return {"n": "Fake app", "t": "Window", "c": cls, "state": state, "k": [CAPTION, {"t": "Document", "c": "WebView", "k": list(pages)}]}


def nested(levels, leaf):
    for _ in range(levels):
        leaf = {"t": "Group", "k": [leaf]}
    return leaf


ASLEEP, EMPTY, AWAKE = window(), window(web()), window(web(button("Save"), button("Cancel")))


class Run:
    """The parsed answer (``out``) or the error (``code``, ``out`` = its data), how often the window was taken again and what was invoked.
    ``screen``: what the fake user32 knows (``front``, ``spots``, ``windows``, ``roots``, ``owners`` and, for activate, ``iconic``,
    ``owned``, ``stuck``, ``popup``, ``answers``, ``back``); without it no window is in front and none at any point. ``points``: where the script asked for a
    window, ``looked``: the handles of the further windows it took, ``setfg`` / ``shown``: its calls that move windows."""

    def __init__(self, tmp_path, op, frames, others=(), screen=None, **args):
        args = {"timeout_s": 20, **({"limit": 30} if op == "find" else {"action": "invoke"}), **args}
        data = base64.b64encode(json.dumps({"f": frames, "o": list(others), "s": screen}).encode()).decode()
        path = tmp_path / "run.ps1"
        path.write_text(FAKE.replace("FRAMES", data) + uia.build_command(op, args), encoding="ascii")
        env = {**os.environ, "TERM": "dumb", "NO_COLOR": "1", "POWERSHELL_TELEMETRY_OPTOUT": "1", "POWERSHELL_UPDATECHECK": "Off"}
        p = subprocess.run([SHELL, "-NoLogo", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(path)],
                           capture_output=True, timeout=120, env=env)
        not_crashed(p)
        text = p.stdout.decode("utf-8", "replace")
        assert text.count(uia.MARKER) == 1, (p.returncode, text[-2000:], p.stderr.decode("utf-8", "replace")[-2000:])
        self.again = len(re.findall(r"^AGAIN\s*$", text, re.M))
        self.invoked = [m.strip() for m in re.findall(r"^INVOKED (.*)$", text, re.M)]
        self.focused = [m.strip() for m in re.findall(r"^FOCUSED (.*)$", text, re.M)]
        self.points = [(int(x), int(y)) for x, y in re.findall(r"^POINT (-?\d+) (-?\d+)\s*$", text, re.M)]
        self.looked = [int(h) for h in re.findall(r"^LOOKED (\d+)\s*$", text, re.M)]
        self.setfg = [int(h) for h in re.findall(r"^SETFG (\d+)\s*$", text, re.M)]
        self.shown = [(int(h), int(c)) for h, c in re.findall(r"^SHOW (\d+) (\d+)\s*$", text, re.M)]
        self.code = ""
        try:
            self.out = uia.parse_output(text)
        except uia.UiaError as exc:
            self.code, self.out = exc.code, exc.data

    @property
    def names(self):
        return [e["name"] for e in self.out["elements"]]


def test_find_waits_for_the_page_and_until_it_stops_growing(tmp_path):
    r = Run(tmp_path, "find", [ASLEEP, EMPTY, window(web(button("Save"))), AWAKE, AWAKE], window="fake", control_type="Button")
    assert r.names == ["Minimize", "Restore", "Close", "Save", "Cancel"]
    assert r.out["page"] == "woken" and r.out["truncated"] is False
    assert r.again == 4  # empty page, first content, more content, nothing new


def test_act_waits_too_and_runs_the_action_once(tmp_path):
    r = Run(tmp_path, "act", [ASLEEP, AWAKE], window="fake", name="save")
    assert not r.code and r.out["page"] == "woken" and r.out["element"]["name"] == "Save"
    assert r.invoked == ["Save"]


def test_act_sees_the_second_match_of_the_page_before_it_acts(tmp_path):
    r = Run(tmp_path, "act", [ASLEEP, window(web(button("Close")))], window="fake", name="Close")
    assert r.code == "element_ambiguous" and [c["index"] for c in r.out["candidates"]] == [0, 1] and r.invoked == []


def test_a_page_that_never_comes_is_said_and_the_frame_still_works(tmp_path):
    # timeout_s=8: the script walks for 5 s
    r = Run(tmp_path, "find", [ASLEEP], window="fake", timeout_s=8)
    assert r.out["page"] == "not_visible" and "Close" in r.names and r.out["truncated"] is False
    r = Run(tmp_path, "act", [EMPTY], window="fake", name="Close", timeout_s=8)
    assert not r.code and r.out["page"] == "not_visible" and r.invoked == ["Close"]
    r = Run(tmp_path, "act", [ASLEEP], window="fake", name="Save", timeout_s=8)
    assert r.code == "element_not_found" and r.out["page"] == "not_visible" and "Close" in r.out["near"] and r.invoked == []


# a walk each 0.3 s at least: 6 s hold at most 21 walks; timeout_s=6 leaves a walk budget of 3 s, at most 11
@pytest.mark.parametrize("timeout_s, most", [(20, 21), (6, 11)], ids=["six_seconds", "walk_budget"])
def test_the_wait_is_bounded(tmp_path, timeout_s, most):
    r = Run(tmp_path, "find", [ASLEEP], window="fake", timeout_s=timeout_s)
    assert 1 <= r.again <= most and r.out["page"] == "not_visible"


def test_one_document_with_content_is_enough(tmp_path):
    """Outside Edge and Chrome (these windows have no browser process)."""
    r = Run(tmp_path, "find", [window(web(), web(button("Save")))], window="fake")
    assert r.again == 0 and "Save" in r.names and "page" not in r.out


def test_a_later_cut_walk_without_a_page_is_thrown_away(tmp_path):
    cut = window(nested(30, button("Deep")))
    r = Run(tmp_path, "find", [ASLEEP, cut], window="fake", control_type="Button")
    assert r.names == ["Minimize", "Restore", "Close"] and r.out["truncated"] is False and r.out["page"] == "not_visible"


def test_a_later_cut_walk_with_fewer_hits_is_thrown_away(tmp_path):
    cut = window(web(button("Save"), nested(30, button("Deep"))))
    r = Run(tmp_path, "find", [ASLEEP, AWAKE, cut], window="fake", control_type="Button")
    assert r.names == ["Minimize", "Restore", "Close", "Save", "Cancel"] and r.out["truncated"] is False and r.out["page"] == "woken"


@pytest.mark.parametrize("frame, page", [
    (AWAKE, None),  # nothing to wait for
    (window(state="Minimized"), "not_visible"),  # a minimized window does not build its page
    (window(cls="MozillaWindowClass"), None), (window(cls="Notepad"), None),
], ids=["awake", "minimized", "firefox", "other"])
def test_no_wait(tmp_path, frame, page):
    r = Run(tmp_path, "find", [frame, AWAKE], window="fake")
    assert r.again == 0 and r.out.get("page") == page


def test_a_full_list_is_answered_without_a_wait(tmp_path):
    r = Run(tmp_path, "find", [ASLEEP, AWAKE], window="fake", control_type="Button", limit=2)
    assert r.names == ["Minimize", "Restore"] and r.out["truncated"] is True and r.again == 0 and "page" not in r.out


def test_a_page_has_its_own_25_levels(tmp_path):
    r = Run(tmp_path, "find", [window(web(nested(24, button("Deep"))))], window="fake", name="Deep")
    assert r.names == ["Deep"] and r.out["truncated"] is False  # 2 levels of the frame + 25
    r = Run(tmp_path, "find", [window(web(nested(25, button("Deep"))))], window="fake", name="Deep")
    assert r.names == [] and r.out["truncated"] is True
    r = Run(tmp_path, "find", [window(nested(24, button("Deep")), cls="Notepad")], window="fake", name="Deep")
    assert r.names == [] and r.out["truncated"] is True


def test_the_windows_are_listed(tmp_path):
    r = Run(tmp_path, "find", [ASLEEP])
    assert [w["title"] for w in r.out["windows"]] == ["Fake app"] and r.again == 0


# -- a browser popup is not the web page

# The script asks Windows for the process behind the window: a copy of a shell under the wanted name, waiting on its stdin.
@pytest.fixture(scope="module")
def pid_of(tmp_path_factory):
    folder, started = tmp_path_factory.mktemp("proc"), {}
    windows = os.name == "nt"
    shell = os.path.join(os.environ["SystemRoot"], "System32", "cmd.exe") if windows else os.path.realpath("/bin/sh")

    def pid(name):
        if name not in started:
            exe = folder / (name + ".exe" if windows else name)
            shutil.copy(shell, exe)
            started[name] = subprocess.Popen([str(exe), *(["/d", "/q", "/k"] if windows else ["-c", "read x"])],
                                             stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return started[name].pid

    yield pid
    for p in started.values():
        p.kill()
        p.wait()
        p.stdin.close()


NO_PROCESS = 999999999
EDGE_TITLE = "The page - Profile 1 - Microsoft\u200b Edge"
CHROME_TITLE = "The page - Google Chrome"
FRAME = ["Minimize", "Restore", "Close"]


def el(t, *kids, n="", **more):
    return {"n": n, "t": t, "k": list(kids), **more}


def doc(name, *kids):
    return el("Document", *kids, n=name, id="RootWebArea")


def page(*kids):
    return el("Pane", doc("The page", *(kids or (button("Save"), button("Cancel")))))


def flyout(*kids, levels=0):
    """A popup: its web document inside a Window control of its own."""
    content = nested(levels, doc("History", *(kids or (button("Pin"),))))
    return el("Pane", el("Window", el("Pane", el("Pane", content)), n="History"), c="Chrome_WidgetWin_2")


def side_pane():
    return el("Pane", el("Group", doc("History", button("Pin"))), n="Side pane")


def devtools():
    return el("Pane", doc("DevTools", button("Inspect")))


def print_dialog(*more):
    """The document of the print dialog has the page's own name."""
    return el("Pane", el("Window", el("Pane", doc("The page", button("Print"), *more)), n="Print"))


def browser(*parts, title=EDGE_TITLE, cls="Chrome_WidgetWin_1", state=""):
    return el("Window", CAPTION, el("Pane", *parts), n=title, c=cls, state=state)


def stamp(e, pid):
    return {**e, "pid": pid, "k": [stamp(k, pid) for k in e.get("k", [])]}


@pytest.fixture
def run(tmp_path, pid_of):
    def go(op, frames, process="msedge", **args):
        pid = NO_PROCESS if process is None else pid_of(process)
        args.setdefault("window", "page")
        return Run(tmp_path, op, [stamp(f, pid) for f in frames], **args)
    return go


def buttons(run, frames, **args):
    return run("find", frames, control_type="Button", **args)


def check(r, names, page=None):
    assert not r.code, (r.code, r.out)
    assert sorted(r.names) == sorted(FRAME + names) and r.out["truncated"] is False
    assert r.out.get("page") == page
    if page is None:
        assert r.again == 0
    elif page == "woken":
        assert r.again >= 1


BROWSERS = pytest.mark.parametrize("process, title", [("msedge", EDGE_TITLE), ("chrome", CHROME_TITLE)], ids=["edge", "chrome"])


@BROWSERS
def test_the_page_behind_a_popup_is_waited_for(run, process, title):
    frames = [browser(flyout(), title=title), browser(page(), flyout(), title=title)]
    check(buttons(run, frames, process=process), ["Save", "Cancel", "Pin"], "woken")


@BROWSERS
def test_a_popup_alone_is_said_to_hide_the_page(run, process, title):
    r = buttons(run, [browser(flyout(), title=title)], process=process, timeout_s=8)
    check(r, ["Pin"], "not_visible")
    assert r.again >= 1


def test_a_popup_and_the_page_both_there_need_no_wait(run):
    check(buttons(run, [browser(page(), flyout())]), ["Save", "Cancel", "Pin"])


def test_a_side_pane_alone_is_not_the_page(run):
    check(buttons(run, [browser(side_pane())], timeout_s=8), ["Pin"], "not_visible")


def test_the_page_behind_a_side_pane_is_waited_for(run):
    check(buttons(run, [browser(side_pane()), browser(page(), side_pane())]), ["Save", "Cancel", "Pin"], "woken")


def test_devtools_alone_is_not_the_page(run):
    check(buttons(run, [browser(devtools()), browser(page(), devtools())]), ["Save", "Cancel", "Inspect"], "woken")


def test_devtools_and_the_page_both_there_need_no_wait(run):
    check(buttons(run, [browser(page(), devtools())]), ["Save", "Cancel", "Inspect"])


@pytest.mark.parametrize("more, names", [
    ((), ["Print"]),
    ((doc("The page", button("Inner")), doc("about:blank", button("Deeper"))), ["Print", "Inner", "Deeper"]),
], ids=["plain", "nested_documents"])
def test_the_print_dialog_is_not_the_page(run, more, names):
    check(buttons(run, [browser(print_dialog(*more))], timeout_s=8), names, "not_visible")


def test_an_empty_page_beside_a_filled_popup_is_waited_for(run):
    empty = el("Pane", doc("The page"))
    r = buttons(run, [browser(empty, flyout())], timeout_s=8)
    check(r, ["Pin"], "not_visible")
    assert r.again >= 1
    check(buttons(run, [browser(empty, flyout()), browser(page(), flyout())]), ["Save", "Cancel", "Pin"], "woken")


def test_a_document_without_a_name_is_not_the_page(run):
    check(buttons(run, [browser(el("Pane", doc("", button("Anon"))))], timeout_s=8), ["Anon"], "not_visible")


def test_a_popup_document_deep_below_its_window_is_not_the_page(run):
    check(buttons(run, [browser(flyout(levels=5))], timeout_s=8), ["Pin"], "not_visible")


def test_a_page_named_anywhere_in_the_title_counts(run):
    check(buttons(run, [browser(page(), title="App - The page")], window="app"), ["Save", "Cancel"])


def test_a_side_pane_named_inside_the_title_is_not_the_page(run):
    r = buttons(run, [browser(side_pane(), title="Order history - Shop - Microsoft Edge")], window="shop", timeout_s=8)
    check(r, ["Pin"], "not_visible")


EDGE_PLAIN = EDGE_TITLE.replace("\u200b", "")


@pytest.mark.parametrize("process, name, title, window", [
    ("msedge", "Microsoft Edge", EDGE_TITLE, "page"),
    ("msedge", "Microsoft Edge", EDGE_PLAIN, "page"),
    ("msedge", "Microsoft\u200b Edge", EDGE_TITLE, "page"),
    ("msedge", "Microsoft Edge", "Microsoft Edge", "edge"),
    ("chrome", "Google Chrome", CHROME_TITLE, "page"),
], ids=["edge_zero_width_space", "edge_plain", "name_with_zero_width_space", "title_is_the_browser", "chrome"])
def test_a_document_named_like_the_browser_is_not_the_page(run, process, name, title, window):
    # edge_zero_width_space passes without the fix too: the U+200B in the title already keeps the plain name from matching.
    frames = [browser(el("Pane", doc(name, button("Continue"))), title=title)]
    r = buttons(run, frames, process=process, window=window, timeout_s=8)
    check(r, ["Continue"], "not_visible")


@pytest.mark.parametrize("name, title", [
    ("The page", EDGE_PLAIN),
    ("Shop - The page", "Shop - The page - Profile 1 - Microsoft Edge"),
    ("Get Microsoft Edge", "Get Microsoft Edge - Profile 1 - Microsoft Edge"),
    ("The page - Google Chrome", "The page - Google Chrome - Google Chrome"),
], ids=["profile_part", "dash_in_page_title", "ends_like_the_browser", "suffix_twice"])
def test_a_page_title_that_is_not_the_browser_name_counts(run, name, title):
    check(buttons(run, [browser(el("Pane", doc(name, button("Save"))), title=title)], window=name), ["Save"])


@pytest.mark.parametrize("name, title", [("The PAGE", EDGE_TITLE), ("R&D page", "RD page - Microsoft Edge"), ("RD page", "R&D page - Microsoft Edge")],
                         ids=["case", "ampersand_in_name", "ampersand_in_title"])
def test_case_and_ampersand_do_not_separate_name_and_title(run, name, title):
    check(buttons(run, [browser(el("Pane", doc(name, button("Save"))), title=title)]), ["Save"])


def test_a_title_that_becomes_right_at_the_second_look(run):
    frames = [browser(page(), title="example.test - Profile 1 - Microsoft Edge"), browser(page())]
    check(buttons(run, frames, window="edge"), ["Save", "Cancel"], "woken")


def app(*parts):
    return browser(*parts, title="My app")


@pytest.mark.parametrize("process", ["someapp", None], ids=["app_process", "unreadable_process"])
def test_other_chromium_windows_count_a_document_named_unlike_the_title(run, process):
    check(buttons(run, [app(el("Pane", doc("index", button("Save"))))], process=process, window="my app"), ["Save"])


def test_an_app_document_without_a_name_inside_a_window_counts(run):
    inside = el("Window", el("Pane", doc("", button("Save"))), n="Dialog")
    check(buttons(run, [app(inside)], process="someapp", window="my app"), ["Save"])


def test_a_sleeping_app_is_waited_for(run):
    frames = [app(), app(el("Pane", doc("index", button("Save"))))]
    check(buttons(run, frames, process="someapp", window="my app"), ["Save"], "woken")


@pytest.mark.parametrize("cls", ["MozillaWindowClass", "Notepad"])
def test_other_window_classes_never_wait(run, cls):
    frames = [browser(flyout(), cls=cls), browser(page(), cls=cls)]
    check(buttons(run, frames), ["Pin"])


def test_act_waits_for_the_page_behind_a_popup_and_presses_once(run):
    r = run("act", [browser(flyout()), browser(page(), flyout())], name="Save")
    assert not r.code and r.out["page"] == "woken" and r.out["element"]["name"] == "Save"
    assert r.invoked == ["Save"]


def test_act_still_presses_a_control_of_the_popup(run):
    r = run("act", [browser(flyout())], name="Pin", timeout_s=8)
    assert not r.code and r.out["page"] == "not_visible" and r.invoked == ["Pin"]


def test_act_does_not_press_the_popup_match_while_the_page_is_coming(run):
    popup = flyout(button("Done"))
    r = run("act", [browser(popup), browser(page(button("Done")), popup)], name="Done")
    assert r.code == "element_ambiguous" and len(r.out["candidates"]) == 2 and r.invoked == []


def test_act_says_that_the_control_may_be_on_the_unseen_page(run):
    r = run("act", [browser(flyout())], name="Save", timeout_s=8)
    assert r.code == "element_not_found" and r.out["page"] == "not_visible" and "Pin" in r.out["near"] and r.invoked == []


def test_a_minimised_window_with_a_popup_is_not_waited_for(run):
    r = buttons(run, [browser(flyout(), state="Minimized"), browser(page())])
    check(r, ["Pin"], "not_visible")
    assert r.again == 0


@pytest.mark.parametrize("extra, args", [((), {"limit": 2}), ((nested(30, button("Deep")),), {})], ids=["limit", "too_deep"])
def test_a_cut_first_walk_with_a_popup_is_answered_at_once(run, extra, args):
    r = buttons(run, [browser(flyout(), *extra), browser(page())], **args)
    assert r.again == 0 and r.out["truncated"] is True and "page" not in r.out


def test_a_later_cut_walk_without_the_page_keeps_the_popup_list(run):
    r = buttons(run, [browser(flyout()), browser(flyout(), nested(30, button("Deep")))])
    check(r, ["Pin"], "not_visible")


def test_a_popup_document_has_its_own_25_levels(run):
    r = run("find", [browser(flyout(nested(24, button("Deep"))))], name="Deep", timeout_s=8)
    assert r.names == ["Deep"] and r.out["truncated"] is False


@pytest.mark.parametrize("timeout_s, most", [(20, 21), (6, 11)], ids=["six_seconds", "walk_budget"])
def test_the_wait_behind_a_popup_is_bounded(run, timeout_s, most):
    r = buttons(run, [browser(flyout())], timeout_s=timeout_s)
    assert 1 <= r.again <= most and r.out["page"] == "not_visible"


def test_a_window_lost_during_the_wait_leaves_the_first_list(run):
    r = buttons(run, [browser(flyout()), el("Window", state="gone")])
    assert not r.code and sorted(r.names) == sorted(FRAME + ["Pin"]) and r.out["page"] == "not_visible" and r.again >= 1


# -- what the shortened script still does

FORM = window(web(button("Save"), {"n": "Save", "t": "CheckBox", "id": "chk"}, {"n": "Saved", "t": "Button", "id": "btn"}))


@pytest.mark.parametrize("args, names", [
    ({"name": "saved"}, ["Saved"]),
    ({"control_type": "CheckBox"}, ["Save"]),
    ({"automation_id": "btn"}, ["Saved"]),
    ({"automation_id": "BTN"}, []),
    ({"name": "save", "control_type": "Button", "automation_id": "btn"}, ["Saved"]),
], ids=["name", "type", "id", "id_other_case", "all_three"])
def test_the_filters(tmp_path, args, names):
    r = Run(tmp_path, "find", [FORM], window="fake", **args)
    assert not r.code and r.names == names


def test_one_supported_pattern_is_still_a_list(tmp_path):
    r = Run(tmp_path, "find", [FORM], window="fake", name="Saved")
    assert r.out["elements"][0]["patterns"] == ["Invoke"]


def titled(title):
    return {**window(), "n": title}


def test_an_unknown_title_is_answered_with_the_titles(tmp_path):
    r = Run(tmp_path, "find", [AWAKE], window="nothing")
    assert r.code == "window_not_found" and r.out["titles"] == ["Fake app"]
    r = Run(tmp_path, "find", [AWAKE], others=[titled("Other")], window="nothing")
    assert r.code == "window_not_found" and r.out["titles"] == ["Fake app", "Other"]


def test_two_matching_windows_and_the_exact_title(tmp_path):
    r = Run(tmp_path, "find", [AWAKE], others=[titled("Fake app two")], window="fake")
    assert r.code == "window_ambiguous" and [c["title"] for c in r.out["candidates"]] == ["Fake app", "Fake app two"]
    r = Run(tmp_path, "find", [AWAKE], others=[titled("Fake app two")], window="fake app")
    assert not r.code and r.out["window"]["title"] == "Fake app"


def control(p, t="ListItem"):
    return window(web({"n": "Item", "t": t, "p": p}))


@pytest.mark.parametrize("action, before, after", [("expand", "collapsed", "expanded"), ("collapse", "expanded", "collapsed")])
def test_expand_and_collapse_give_before_and_after(tmp_path, action, before, after):
    r = Run(tmp_path, "act", [control("expand open" if before == "expanded" else "expand")], window="fake", name="Item", action=action)
    assert not r.code and (r.out["before"], r.out["after"]) == (before, after)


@pytest.mark.parametrize("action, p", [("select", "select"), ("invoke", "invoke select")])
def test_select_and_invoke_report_the_state_change(tmp_path, action, p):
    r = Run(tmp_path, "act", [control(p)], window="fake", name="Item", action=action)
    assert not r.code and r.out["state"] == {"b": "not selected", "a": "selected"}


def test_a_failing_action_is_act_failed_with_its_message(tmp_path):
    r = Run(tmp_path, "act", [control("expand broken")], window="fake", name="Item", action="expand")
    assert r.code == "act_failed" and "the tree broke" in r.out["detail"]


# -- covered windows: the window at the point the relay offers as click, the window in front

APP, DIALOG, OTHER, CHILD = 4242, 5151, 7000, 4300  # window handles; APP is the window of the call
SIBLING, HIDDEN = 4400, 6000  # another window of the program, and the hidden one that owns them all
OURS, THEIRS = 111111111, 222222222  # process ids that no process has


def at(t, name, rect, **more):
    return {"n": name, "t": t, "rect": list(rect), **more}


def mine(*kids, **more):
    """The window of the call, 800x600 at the origin; not a Chromium one, so there is no wait for a page."""
    return {"n": "Fake app", "t": "Window", "c": "Notepad", "rect": [0, 0, 800, 600], "pid": OURS, "k": list(kids), **more}


def other(**more):
    return {"n": "Other program", "t": "Window", "h": OTHER, "pid": THEIRS, "rect": [0, 0, 200, 100], **more}


SEND = at("Button", "Send", (10, 10, 100, 20))  # middle (60, 20)
OPEN = at("Button", "Open", (10, 40, 100, 20))  # middle (60, 50)
HELP = at("Button", "Help", (500, 400, 100, 20))  # middle (550, 410)
# the other program's window lies over the upper left corner of ours
OVERLAID = {"spots": [[0, 0, 200, 100, OTHER], [0, 0, 800, 600, APP]], "windows": [other()]}


def cvs(r):
    """name -> cv of each control, None when the script said none."""
    return {e["name"]: e.get("cv") for e in r.out["elements"]}


def over(r):
    """The windows of other programs that the script listed."""
    return [w for w in (r.out.get("over") or {}).values() if w]


def test_a_window_of_another_program_over_controls_is_said_and_taken_once(tmp_path, pid_of):
    screen = {**OVERLAID, "windows": [other(pid=pid_of("notepad"))]}
    r = Run(tmp_path, "find", [mine(SEND, OPEN, HELP)], window="fake", screen=screen)
    assert cvs(r) == {"Send": True, "Open": True, "Help": False}
    assert r.out["window"]["cv"] is False  # its middle is free
    (w,) = over(r)
    assert (w["title"], w["process"], w["pid"]) == ("Other program", "notepad", pid_of("notepad"))
    assert {e["name"]: r.out["over"][e["by"]] for e in r.out["elements"] if e["cv"]} == {"Send": w, "Open": w}
    assert r.looked == [OTHER]  # once for the two controls under it
    assert set(r.points) == {(400, 300), (60, 20), (60, 50), (550, 410)}


def test_another_window_of_the_same_program_covers_nothing(tmp_path):
    r = Run(tmp_path, "find", [mine(SEND)], window="fake", screen={**OVERLAID, "windows": [other(pid=OURS)]})
    assert cvs(r) == {"Send": False} and not over(r)


def test_the_frame_of_a_store_app_is_not_covered_by_itself_but_by_another_one(tmp_path, pid_of):
    """One process has the frames of all Store apps; what a frame shows belongs to another process."""
    pid = pid_of("ApplicationFrameHost")
    screen = {"spots": [[0, 0, 200, 30, CHILD], [0, 30, 200, 30, APP], [450, 350, 200, 100, OTHER]], "roots": [[CHILD, APP]],
              "windows": [other(pid=pid)]}
    r = Run(tmp_path, "find", [mine(SEND, OPEN, HELP, pid=pid)], window="fake", screen=screen)
    assert cvs(r) == {"Send": False, "Open": False, "Help": True}
    assert [w["process"] for w in over(r)] == ["ApplicationFrameHost"] and r.looked == [OTHER]


def test_a_control_in_a_popup_of_its_own_process_is_not_covered_by_it(tmp_path):
    """A WebView2 menu, a popup of a Store app, a file picker: the control and the popup over it are of one process, not the window's."""
    third = 333333333
    controls = [{**SEND, "pid": THEIRS}, {**OPEN, "pid": third}, at("Button", "Own", (10, 70, 100, 20), pid=OURS)]
    r = Run(tmp_path, "find", [mine(*controls)], window="fake", screen=OVERLAID)
    assert cvs(r) == {"Send": False, "Open": True, "Own": True}


@pytest.mark.parametrize("ours, theirs", [(True, False), (False, True)], ids=["our_window_disabled", "covering_window_disabled"])
def test_a_disabled_window_is_looked_at_like_any_other(tmp_path, ours, theirs):
    """WindowFromPoint gives a disabled window too: the owner of a modal dialog gets its cv."""
    screen = {"spots": [[0, 0, 200, 30, OTHER], [0, 0, 800, 600, APP]], "windows": [other(dis=theirs)]}
    r = Run(tmp_path, "find", [mine({**SEND, "dis": ours}, {**OPEN, "dis": ours}, dis=ours)], window="fake", screen=screen)
    assert cvs(r) == {"Send": True, "Open": False} and r.out["window"]["cv"] is False


def test_no_cv_when_it_cannot_be_told(tmp_path):
    # 8888: a window that UI Automation does not give; the hidden control and the one without a rectangle are not on the screen
    screen = {"spots": [[0, 0, 200, 30, 8888], [0, 30, 800, 570, APP]]}
    hidden = at("Button", "Hidden", (10, 70, 100, 20), off=True)
    nowhere = at("Button", "Nowhere", (0, 0, -1, -1))
    r = Run(tmp_path, "find", [mine(SEND, OPEN, hidden, nowhere)], window="fake", hidden=True, screen=screen)
    assert cvs(r) == {"Send": None, "Open": False, "Hidden": None, "Nowhere": None}
    assert (60, 80) not in r.points
    r = Run(tmp_path, "find", [mine(SEND)], window="fake", screen={"spots": []})  # no window at the point
    assert cvs(r) == {"Send": None} and "cv" not in r.out["window"] and not over(r)


def test_a_point_left_of_and_above_the_first_monitor_arrives_as_it_is(tmp_path):
    window = mine(at("Button", "Send", (-1000, -50, 101, 41)), rect=[-1200, -100, 800, 600])
    r = Run(tmp_path, "find", [window], window="fake", screen={"spots": [[-1100, -80, 300, 100, OTHER]], "windows": [other()]})
    assert (-950, -30) in r.points and cvs(r) == {"Send": True}


def test_act_works_on_a_covered_control_and_says_that_it_is(tmp_path):
    r = Run(tmp_path, "act", [mine(SEND, OPEN)], window="fake", name="Send", screen=OVERLAID)
    assert not r.code and r.invoked == ["Send"] and r.out["element"]["cv"] is True
    assert [w["title"] for w in over(r)] == ["Other program"]


def test_an_error_of_act_says_the_same_about_the_window_and_the_candidates(tmp_path):
    r = Run(tmp_path, "act", [mine(SEND, SEND)], window="fake", name="Send", screen={**OVERLAID, "front": APP})
    assert r.code == "element_ambiguous" and [c["cv"] for c in r.out["candidates"]] == [True, True]
    assert r.out["window"]["foreground"] is True and r.out["window"]["cv"] is False
    assert [w["title"] for w in over(r)] == ["Other program"]


def test_the_window_list_says_nothing_about_the_front_or_a_cover(tmp_path):
    r = Run(tmp_path, "find", [mine(SEND)], screen={**OVERLAID, "front": APP})
    (w,) = r.out["windows"]
    assert "cv" not in w and "foreground" not in w and r.points == []


@pytest.mark.parametrize("front, owners, foreground", [
    (APP, [], True), (DIALOG, [[DIALOG, APP]], True), (APP, [[APP, 6000]], True), (OTHER, [], False), (0, [], False),
    (0, [[APP, 0]], False),
], ids=["itself", "its_dialog", "with_a_hidden_owner", "another", "none", "none_and_no_root_owner"])
def test_in_front_is_told_by_the_root_owner(tmp_path, front, owners, foreground):
    r = Run(tmp_path, "find", [mine(SEND)], window="fake", screen={"front": front, "owners": owners})
    assert r.out["window"]["foreground"] is foreground


# -- activate

def activate(tmp_path, screen, state="Normal", **more):
    return Run(tmp_path, "act", [mine(SEND, state=state, **more)], window="fake", action="activate", screen=screen)


@pytest.mark.parametrize("screen, state, how, setfg, shown", [
    ({"front": APP}, "Normal", "already", [], []),
    ({"front": DIALOG, "popup": DIALOG, "owners": [[DIALOG, APP]]}, "Normal", "already", [], []),
    ({"front": DIALOG, "owners": [[DIALOG, HIDDEN], [APP, HIDDEN]], "owned": [[DIALOG, APP]]}, "Normal", "already", [], []),
    ({"front": SIBLING, "owners": [[SIBLING, HIDDEN], [APP, HIDDEN]], "answers": [True]}, "Normal", "raised", [APP], []),
    ({"front": SIBLING, "owners": [[SIBLING, HIDDEN], [APP, HIDDEN]], "answers": [False, True]}, "Normal", "minimized_and_restored",
     [APP, APP], [(APP, 6), (APP, 9)]),
    ({"front": OTHER, "answers": [True]}, "Normal", "raised", [APP], []),
    ({"front": OTHER, "answers": [True], "popup": DIALOG, "owners": [[DIALOG, APP]]}, "Normal", "raised", [DIALOG], []),
    ({"front": OTHER, "answers": [True], "iconic": True}, "Minimized", "restored", [APP], [(APP, 9)]),
    ({"front": APP, "iconic": True}, "Minimized", "restored", [], [(APP, 9)]),
    ({"front": OTHER, "answers": [False, True]}, "Normal", "minimized_and_restored", [APP, APP], [(APP, 6), (APP, 9)]),
], ids=["already", "its_dialog_in_front", "its_dialog_with_a_hidden_owner", "another_of_the_same_owner", "the_same_owner_second_way",
        "raised", "its_popup_is_asked_for", "restored", "restored_is_in_front", "second_way"])
def test_activate_brings_the_window_to_the_front(tmp_path, screen, state, how, setfg, shown):
    r = activate(tmp_path, screen, state)
    assert not r.code, (r.code, r.out)
    assert (r.out["how"], r.setfg, r.shown) == (how, setfg, shown)  # the second way only when the first did not help
    assert r.out["window"]["foreground"] is True and r.out["window"]["state"] == "normal"
    assert "element" not in r.out and "elements" not in r.out and r.invoked == []


def test_activate_that_windows_refuses_is_an_error(tmp_path):
    screen = {**OVERLAID, "front": OTHER, "answers": [False, False], "spots": [[0, 0, 800, 600, OTHER]]}
    r = activate(tmp_path, screen)
    assert r.code == "activate_failed" and "how" not in r.out
    assert r.setfg == [APP, APP] and r.shown == [(APP, 6), (APP, 9)]
    assert r.out["window"]["foreground"] is False and r.out["window"]["cv"] is True
    assert [w["title"] for w in over(r)] == ["Other program"]


def test_activate_is_not_done_while_another_window_of_the_same_owner_stays_in_front(tmp_path):
    screen = {"front": SIBLING, "owners": [[SIBLING, HIDDEN], [APP, HIDDEN]], "answers": [False, False]}
    r = activate(tmp_path, screen)
    assert r.code == "activate_failed" and r.setfg == [APP, APP] and r.out["window"]["foreground"] is False


@pytest.mark.parametrize("screen", [
    # the dialog and the window share a hidden owner
    {"front": DIALOG, "owners": [[DIALOG, HIDDEN], [APP, HIDDEN]]},
    # a message box of the window's dialog
    {"front": CHILD, "owners": [[CHILD, HIDDEN], [DIALOG, HIDDEN], [APP, HIDDEN]], "owned": [[CHILD, DIALOG], [DIALOG, APP]]},
], ids=["beside_it", "of_its_dialog"])
def test_activate_of_a_disabled_window_with_its_modal_dialog_in_front_moves_nothing(tmp_path, screen):
    r = activate(tmp_path, screen, dis=True)
    assert not r.code and (r.out["how"], r.setfg, r.shown) == ("already", [], []), (r.code, r.out)
    assert r.out["window"]["foreground"] is True


def test_activate_of_a_disabled_window_behind_another_program_still_asks_for_it(tmp_path):
    r = activate(tmp_path, {"front": OTHER, "answers": [True]}, dis=True)
    assert not r.code and (r.out["how"], r.setfg) == ("raised", [APP]), (r.code, r.out)


def test_activate_is_not_done_when_the_same_owner_takes_the_front_back(tmp_path):
    screen = {"front": SIBLING, "owners": [[SIBLING, HIDDEN], [APP, HIDDEN]], "answers": [True], "back": SIBLING}
    r = activate(tmp_path, screen)
    assert r.code == "activate_failed" and r.setfg == [APP] and r.out["window"]["foreground"] is False, (r.code, r.out)


def test_activate_of_a_window_that_stays_minimized_is_an_error(tmp_path):
    r = activate(tmp_path, {"front": APP, "iconic": True, "stuck": True}, "Minimized")
    assert r.code == "activate_failed" and (APP, 9) in r.shown
    assert r.out["window"]["foreground"] is False and r.out["window"]["state"] == "minimized"


def test_activate_says_that_a_window_in_front_is_still_covered(tmp_path):
    r = activate(tmp_path, {"front": APP, "spots": [[0, 0, 800, 600, OTHER]], "windows": [other()]})
    assert not r.code and r.out["how"] == "already" and r.out["window"]["cv"] is True
    assert [w["title"] for w in over(r)] == ["Other program"]


def test_activate_of_an_elevated_window_moves_nothing(tmp_path):
    elevated = {"n": "Fake app", "t": "Window", "pid": 999999999}  # no child, and its process cannot be opened
    r = Run(tmp_path, "act", [elevated], window="fake", action="activate", screen={"front": OTHER, "answers": [True]})
    assert r.code == "elevated_window" and r.setfg == [] and r.shown == []


def test_activate_of_an_ambiguous_title_moves_nothing(tmp_path):
    r = Run(tmp_path, "act", [mine(SEND)], others=[mine(SEND, n="Fake app two")], window="fake", action="activate",
            screen={"front": OTHER, "answers": [True]})
    assert r.code == "window_ambiguous" and r.setfg == [] and r.shown == []


# -- several matches: the one that can do the action, when they lie one inside the other

def send(t, *kids, **more):
    return el(t, *kids, n="Send", **more)


def form(*controls):
    return window(web(*controls))


@pytest.mark.parametrize("action, control, index, of, kind", [
    ("invoke", send("Button", send("Text")), 0, 2, "Button"),
    ("invoke", send("Pane", send("Button", send("Text"))), 1, 3, "Button"),
    ("invoke", send("Button", el("Group", send("Text"), n="Icon")), 0, 2, "Button"),
    ("select", send("ListItem", send("Text"), p="select"), 0, 2, "ListItem"),
    ("toggle", send("RadioButton", send("Text"), p="select"), 0, 2, "RadioButton"),
    ("expand", send("Group", send("Button"), p="expand"), 0, 2, "Group"),
    ("collapse", send("Group", send("Text"), p="expand open"), 0, 2, "Group"),
    ("focus", send("Group", send("Edit", kf=True)), 1, 2, "Edit"),
], ids=["button_and_its_text", "three_deep", "a_level_between", "select", "toggle", "expand", "collapse", "focus"])
def test_of_matches_one_inside_the_other_the_one_that_can_is_taken(tmp_path, action, control, index, of, kind):
    more = {"state": "on"} if action == "toggle" else {}
    r = Run(tmp_path, "act", [form(control)], window="fake", name="send", action=action, **more)
    assert not r.code, (r.code, r.out)
    assert r.out["element"]["picked"] == {"index": index, "of": of} and r.out["element"]["type"] == kind
    assert r.invoked == (["Send"] if action == "invoke" else []) and r.focused == (["Send"] if action == "focus" else [])


@pytest.mark.parametrize("action, controls", [
    ("invoke", (send("Button", send("Button")),)),
    ("invoke", (send("Group", send("Text")),)),
    ("invoke", (send("Button"), send("Text"))),
    ("invoke", (send("Button", send("Text")), send("Text"))),
    ("invoke", (send("Button", send("Text")), nested(30, button("Deep")))),
    ("focus", (send("Button", send("Text", kf=True), kf=True),)),
    ("focus", (send("Button", send("Text")),)),
], ids=["both_can", "neither_can", "side_by_side", "one_more_beside_them", "walk_cut", "both_take_the_focus", "neither_takes_the_focus"])
def test_matches_that_do_not_point_at_one_control_stay_ambiguous(tmp_path, action, controls):
    r = Run(tmp_path, "act", [form(*controls)], window="fake", name="send", action=action)
    assert r.code == "element_ambiguous" and r.invoked == [] and r.focused == []


@pytest.mark.parametrize("index, code, invoked", [(0, "", ["Send"]), (1, "no_pattern", [])], ids=["the_button", "its_text"])
def test_a_given_index_is_taken_as_it_is(tmp_path, index, code, invoked):
    r = Run(tmp_path, "act", [form(send("Button", send("Text")))], window="fake", name="send", index=index)
    assert (r.code, r.invoked) == (code, invoked) and r.out["element"].get("picked") is None


@pytest.mark.parametrize("controls", [
    (send("Button", send("Text")), el("Pane", broken=True)), (send("Button", send("Text", broken=True)),),
], ids=["beside_the_matches", "inside_a_match"])
def test_nothing_is_picked_when_a_part_of_the_window_could_not_be_read(tmp_path, controls):
    r = Run(tmp_path, "act", [form(*controls)], window="fake", name="send")
    assert r.code == "element_ambiguous" and r.invoked == []


def test_nothing_is_picked_while_the_page_is_not_visible(tmp_path):
    """The page may hold another match."""
    frame = {"n": "Fake app", "t": "Window", "c": "Chrome_WidgetWin_1", "k": [send("Button", send("Text"))]}
    r = Run(tmp_path, "act", [frame], window="fake", name="send", timeout_s=6)
    assert r.code == "element_ambiguous" and r.out["page"] == "not_visible" and r.invoked == []


def test_a_single_match_is_not_said_to_be_one_of_several(tmp_path):
    r = Run(tmp_path, "act", [form(send("Button"))], window="fake", name="send")
    assert not r.code and r.invoked == ["Send"]
    assert (r.out["element"].get("picked") or {"of": 1})["of"] == 1  # the relay shows `picked` only of more than one


def test_a_disabled_choice_is_not_enabled_and_says_that_it_was_picked(tmp_path):
    r = Run(tmp_path, "act", [form(send("Button", send("Text"), dis=True))], window="fake", name="send")
    assert r.code == "not_enabled" and r.invoked == [] and r.out["element"]["picked"] == {"index": 0, "of": 2}


# -- an empty answer: what the control_type filter took away

LABELS = (send("Text"), send("Pane", off=True), send("Text", id="lbl"), el("Button", n="Other"))


@pytest.mark.parametrize("args, removed, hidden", [
    ({"name": "send"}, {"Text": 2, "Pane": 1}, 1),
    ({"name": "send", "automation_id": "lbl"}, {"Text": 1}, 0),
    ({"name": "nothing"}, {}, 0),
], ids=["by_type_and_hidden", "other_filters_first", "nothing_to_take"])
def test_an_empty_list_counts_what_only_the_type_filter_took(tmp_path, args, removed, hidden):
    r = Run(tmp_path, "find", [form(*LABELS)], window="fake", control_type="Button", **args)
    assert not r.code and r.names == []
    assert (r.out.get("removed") or {}, r.out.get("removed_hidden", 0)) == (removed, hidden)


def test_a_list_with_a_hit_counts_nothing_removed(tmp_path):
    r = Run(tmp_path, "find", [form(*LABELS, send("Button"))], window="fake", name="send", control_type="Button")
    assert r.names == ["Send"] and "removed" not in r.out and "removed_hidden" not in r.out


def test_act_counts_nothing_removed(tmp_path):
    r = Run(tmp_path, "act", [form(*LABELS)], window="fake", name="send", control_type="Button")
    assert r.code == "element_not_found" and "removed" not in r.out


# -- the field check (`check`): the part of its own, against the same fake with a focus, passwords and values

IDENT = "42.1/1234"
SALT = bytes(range(16))
VECTORS = json.loads((Path(__file__).parent / "vectors" / "field_check_v1.json").read_text(encoding="utf-8"))


def fld(t="Edit", p="value", *, n="", aid="", rect=(100, 100, 200, 30), off=False, v=("",), ro=False, tro="no", pw="no", rid=(42, 1),
        pid=1234, dlg=False):
    """One control of the fake window; ``p``: its patterns, ``v``: what each read of its value gives, the last one for good,
    ``ro``: its Value pattern is read-only, ``tro``: what its Text pattern says of read-only text (no, yes, mixed, unsupported, broken:
    the read throws), ``dlg``: it is in the dialog the window owns."""
    return {"t": t, "p": p, "n": n, "id": aid, "rect": list(rect), "off": off, "v": list(v), "ro": ro, "tro": tro, "pw": pw, "rid": list(rid),
            "pid": pid, "dlg": dlg}


def hashed(text):
    return uia.slow_hash(text, SALT, 1000)


class CheckRun:
    """One run of the check: ``code`` and ``id`` as the relay reads them, ``reads`` = how often a value was read, ``flags`` = how often the
    read-only flag of a Text pattern was asked; no run reads a text. ``focus``: the index of
    the focused control at each look (-1: none), ``front``: the foreground window (the fake one is 4242, its dialog 5151, 0: none),
    ``width``: of the desktop, ``win``: the rectangle of the foreground top window (None: 0x0), ``aware``: the PC takes per-monitor DPI awareness."""

    def __init__(self, tmp_path, when, els, focus=(0,), *, front=4242, width=640, win=None, aware=False, prelude="", **args):
        base = ({"x": 150, "y": 110, "vw": 640} if when == "before" else
                {"id": IDENT, "salt": base64.b64encode(SALT).decode(), "rounds": 1000, "hash": hashed("sample text one"),
                 "spaces": uia.CHECK_SPACES})
        fake = {"f": [], "o": [], "check": {"els": els, "focus": list(focus), "front": front, "width": width, "win": win, "aware": aware}}
        data = base64.b64encode(json.dumps(fake).encode()).decode()
        path = tmp_path / "check.ps1"
        command = uia.check_command(when, {**base, "wait": 0.3, **args})
        path.write_text(FAKE.replace("FRAMES", data) + prelude + command, encoding="ascii")
        env = {**os.environ, "TERM": "dumb", "NO_COLOR": "1", "POWERSHELL_TELEMETRY_OPTOUT": "1", "POWERSHELL_UPDATECHECK": "Off"}
        p = subprocess.run([SHELL, "-NoLogo", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(path)],
                           capture_output=True, timeout=120, env=env)
        not_crashed(p)
        self.text = p.stdout.decode("utf-8", "replace")
        errors = p.stderr.decode("utf-8", "replace")
        assert self.text.count(uia.MARKER) == 1, (p.returncode, self.text[-2000:], errors[-2000:])
        assert "SECRET" not in self.text, self.text[-2000:]  # no exception text and nothing of a control
        self.code, self.id = uia.parse_check(self.text, errors, when)
        self.reads = len(re.findall(r"^VALUE-READ\s*$", self.text, re.M))
        self.flags = len(re.findall(r"^FLAG-READ\s*$", self.text, re.M))
        assert not re.search(r"^TEXT-READ\s*$", self.text, re.M), "a text of a control was asked for"
        if when == "before":
            assert self.reads == 0, "a value was read before typing"
        else:
            assert self.flags == 0, "the sign that the text can be edited was asked again after typing"


def test_check_the_field_at_the_click_is_field_with_its_runtime_id(tmp_path):
    r = CheckRun(tmp_path, "before", [fld(n="SECRET-NAME", v=("SECRET-VALUE",))])
    assert (r.code, r.id) == ("field", IDENT)


@pytest.mark.parametrize("t, p", [("ComboBox", "value"), ("Spinner", "value"), ("Document", "value"), ("Document", "text"),
                                  ("Custom", "value"), ("Group", "text"), ("DataItem", "value")])
def test_check_every_kind_of_field(tmp_path, t, p):
    assert CheckRun(tmp_path, "before", [fld(t, p)]).code == "field"


@pytest.mark.parametrize("t", ["Edit", "ComboBox"])
def test_check_a_read_only_field_is_told_before_typing(tmp_path, t):
    r = CheckRun(tmp_path, "before", [fld(t, ro=True, v=("SECRET-VALUE",))])
    assert (r.code, r.id) == ("read_only", "")  # no value is read before typing: CheckRun asserts it


@pytest.mark.parametrize("pw, code", [("yes", "password"), ("unsupported", "password_unknown")])
def test_check_a_read_only_password_field_is_told_as_a_password_field(tmp_path, pw, code):
    assert CheckRun(tmp_path, "before", [fld(ro=True, pw=pw)]).code == code


@pytest.mark.parametrize("control, kw", [
    (fld("Button", "invoke"), {}),
    (fld("CheckBox", ""), {}),
    (fld("Hyperlink"), {}),
    (fld("Document", aid="RootWebArea"), {}),
    (fld("Document", "value text", ro=True), {}),
    (fld(off=True), {}),
    (fld(rect=(400, 300, 200, 30)), {}),
    (fld(rect=(150, 110, 0, 30)), {}),
    (fld(), {"x": 99}),
    (fld(), {"x": 300}),
    (fld(), {"y": 130}),
    (fld(), {"front": 999}),
    (fld(), {"front": 0}),
    (fld(), {"front": 5151}),
    (fld(dlg=True), {"front": 999}),
], ids=["button", "checkbox", "link", "web_page", "firefox_page_area", "offscreen", "point_outside", "empty_rect", "left_of_it",
        "right_edge", "bottom_edge", "another_window_in_front", "no_window_in_front", "dialog_in_front_of_its_owner",
        "another_window_than_the_dialog"])
def test_check_focus_elsewhere(tmp_path, control, kw):
    r = CheckRun(tmp_path, "before", [control], **kw)
    assert (r.code, r.id) == ("elsewhere", "")


def test_check_a_field_of_an_owned_dialog_is_in_the_foreground_window(tmp_path):
    """The dialog is in front, the top window above it in the tree is its owner."""
    r = CheckRun(tmp_path, "before", [fld(dlg=True)], front=5151)
    assert (r.code, r.id) == ("field", IDENT)


def test_check_after_typing_into_an_owned_dialog(tmp_path):
    r = CheckRun(tmp_path, "after", [fld(dlg=True, v=("sample text one",))], front=5151)
    assert r.code == "yes"


@pytest.mark.parametrize("x, y", [(100, 100), (299, 129)])
def test_check_the_edges_of_the_field(tmp_path, x, y):
    assert CheckRun(tmp_path, "before", [fld()], x=x, y=y).code == "field"


@pytest.mark.parametrize("control, focus", [(fld(), (-1,)), (fld("Pane", ""), (0,)), (fld("Window", ""), (0,))],
                         ids=["no_focus", "pane", "window"])
def test_check_an_app_that_reports_no_field(tmp_path, control, focus):
    assert CheckRun(tmp_path, "before", [control], focus).code == "no_info"


WIN = (50, 50, 400, 300)
NO_FIELDS = pytest.mark.parametrize("t, p", [("Pane", ""), ("Window", "")], ids=["pane", "window"])


@NO_FIELDS
@pytest.mark.parametrize("x, y, code", [
    (50, 50, "no_info"), (449, 349, "no_info"), (49, 110, "elsewhere"), (450, 110, "elsewhere"), (150, 49, "elsewhere"),
    (150, 350, "elsewhere"),
], ids=["first_pixel", "last_pixel", "left", "right", "above", "below"])
def test_check_a_window_without_fields_takes_only_a_click_inside_it(tmp_path, t, p, x, y, code):
    # the focused element lies within the window, away from every point outside it
    control = fld(t, p, rect=(60, 60, 20, 20))
    assert CheckRun(tmp_path, "before", [control], win=WIN, aware=True, x=x, y=y).code == code


def test_check_a_click_in_an_owned_popup_outside_its_owner_is_no_info(tmp_path):
    popup = fld("Pane", "", rect=(500, 100, 100, 50))
    assert CheckRun(tmp_path, "before", [popup], win=WIN, aware=True, x=550, y=120).code == "no_info"
    assert CheckRun(tmp_path, "before", [popup], win=WIN, aware=True, x=620, y=120).code == "elsewhere"


@pytest.mark.parametrize("win", [None, (50, 50, 0, 300), (50, 50, 400, 0), (0, 0, -1, -1)],
                         ids=["zero_size", "no_width", "no_height", "empty"])
def test_check_a_window_without_a_size_is_still_no_info(tmp_path, win):
    assert CheckRun(tmp_path, "before", [fld("Pane", "")], win=win, aware=True, x=5000, y=5000).code == "no_info"


@pytest.mark.parametrize("width", [640, 2560])
def test_check_a_pc_without_dpi_awareness_does_not_test_the_window(tmp_path, width):
    assert CheckRun(tmp_path, "before", [fld("Pane", "")], win=WIN, x=5000, y=5000, width=width).code == "no_info"


def test_check_after_typing_a_window_without_fields_is_no_info_wherever_it_is(tmp_path):
    r = CheckRun(tmp_path, "after", [fld("Pane", "")], win=(900, 900, 10, 10), aware=True)
    assert (r.code, r.reads) == ("no_info", 0)


@pytest.mark.parametrize("t", ["Edit", "ComboBox"])
def test_check_after_a_read_only_value_is_not_read(tmp_path, t):
    r = CheckRun(tmp_path, "after", [fld(t, ro=True, v=("sample text one",))])
    assert (r.code, r.reads) == ("no_value", 0)


@pytest.mark.parametrize("control, args, code", [
    (fld(n="SECRET Total"), {"name": "amount"}, "wrong_field"),
    (fld(aid="amt"), {"automation_id": "Amt"}, "wrong_field"),
    (fld(aid="amount-2"), {"automation_id": "amount"}, "wrong_field"),
    (fld(n="Card Amount *"), {"name": "amount"}, "field"),
    (fld(n="Amount", aid="amt"), {"name": "AMOUNT", "automation_id": "amt"}, "field"),
    (fld(n="Amount", aid="other"), {"name": "amount", "automation_id": "amt"}, "wrong_field"),
], ids=["name", "id_case", "id_in_part", "name_in_part", "both", "one_of_both"])
def test_check_the_named_field(tmp_path, control, args, code):
    assert CheckRun(tmp_path, "before", [control], **args).code == code


@pytest.mark.parametrize("pw, code", [("yes", "password"), ("unsupported", "password_unknown")])
def test_check_a_password_field_is_told_and_not_read(tmp_path, pw, code):
    r = CheckRun(tmp_path, "before", [fld(pw=pw, v=("SECRET-PASSWORD",))])
    assert (r.code, r.id) == (code, IDENT)


def test_check_the_focus_may_arrive_late(tmp_path):
    r = CheckRun(tmp_path, "before", [fld("Button", "invoke", rid=(1, 1)), fld()], (-1, 0, 1), wait=10)
    assert (r.code, r.id) == ("field", IDENT)


def test_check_an_unaware_process_scales_the_point(tmp_path):
    assert CheckRun(tmp_path, "before", [fld()], x=60, y=55, width=1280).code == "field"
    assert CheckRun(tmp_path, "before", [fld()], x=60, y=55, width=640).code == "elsewhere"


@pytest.mark.parametrize("when", ["before", "after"])
def test_check_no_ui_automation_is_unavailable(tmp_path, when):
    r = CheckRun(tmp_path, when, [fld()], prelude="function Add-Type{throw 'SECRET-EXCEPTION'}\n")
    assert (r.code, r.id, r.reads) == ("unavailable", "", 0)


# a Document, Custom, Group or DataItem may be a message, a card or a row: a field only with a sign that its text can be edited
CONTAINERS = pytest.mark.parametrize("t", ["Document", "Custom", "Group", "DataItem"])


@CONTAINERS
@pytest.mark.parametrize("p, tro", [("value", "no"), ("text", "no"), ("text", "mixed"), ("value text", "no"), ("value text", "yes"),
                                    ("value text", "broken")],
                         ids=["value", "editable_text", "partly_editable_text", "both", "value_and_read_only_text",
                              "value_and_failing_text"])
def test_check_a_container_type_with_a_sign_of_editing_is_a_field(tmp_path, t, p, tro):
    r = CheckRun(tmp_path, "before", [fld(t, p, tro=tro)])
    assert (r.code, r.id) == ("field", IDENT)


@CONTAINERS
@pytest.mark.parametrize("p, tro", [("", "no"), ("text", "yes"), ("text", "unsupported"), ("text", "broken")],
                         ids=["no_pattern", "read_only_text", "flag_not_supported", "flag_read_fails"])
def test_check_a_container_type_without_a_sign_of_editing_is_not_a_text_field(tmp_path, t, p, tro):
    """An error of the read is no sign either: it must not end as no_info, which would type the text."""
    r = CheckRun(tmp_path, "before", [fld(t, p, tro=tro, n="SECRET-NAME", v=("SECRET-VALUE",))])
    assert (r.code, r.id) == ("not_a_text_field", "")


@pytest.mark.parametrize("p", ["value", "value text"], ids=["value", "value_and_editable_text"])
@pytest.mark.parametrize("t, code", [("Custom", "read_only"), ("Group", "read_only"), ("DataItem", "read_only"), ("Document", "elsewhere")])
def test_check_a_read_only_value_of_a_container_type_is_told_as_before(tmp_path, t, code, p):
    r = CheckRun(tmp_path, "before", [fld(t, p, ro=True)])
    assert (r.code, r.id) == (code, "")


@pytest.mark.parametrize("p, tro", [("", "no"), ("text", "yes")], ids=["no_pattern", "read_only_text"])
@pytest.mark.parametrize("t", ["Edit", "ComboBox", "Spinner"])
def test_check_other_field_types_need_no_sign_of_editing(tmp_path, t, p, tro):
    r = CheckRun(tmp_path, "before", [fld(t, p, tro=tro)])
    assert (r.code, r.id) == ("field", IDENT)


@pytest.mark.parametrize("t, p, pw, code, ident", [
    ("Custom", "", "yes", "password", IDENT),
    ("Group", "", "unsupported", "not_a_text_field", ""),
    ("Group", "text", "unsupported", "password_unknown", IDENT),
    ("Group", "value", "unsupported", "password_unknown", IDENT),
], ids=["password_without_a_sign", "unknown_without_a_sign", "unknown_with_editable_text", "unknown_with_value"])
def test_check_a_password_of_a_container_type(tmp_path, t, p, pw, code, ident):
    r = CheckRun(tmp_path, "before", [fld(t, p, pw=pw, v=("SECRET-PASSWORD",))])
    assert (r.code, r.id) == (code, ident)


@pytest.mark.parametrize("control, kw, code", [
    (fld("Group", ""), {"x": 99}, "elsewhere"),
    (fld("Group", ""), {"front": 999}, "elsewhere"),
    (fld("Group", "", off=True), {}, "elsewhere"),
    (fld("Group", "", n="SECRET Total"), {"name": "amount"}, "wrong_field"),
    (fld("Group", "", aid="total"), {"automation_id": "amount"}, "wrong_field"),
    (fld("Document", "", aid="RootWebArea"), {}, "elsewhere"),
    # inside the window, outside the document: the window's rectangle counts for a window or pane only
    (fld("Document", "", rect=(60, 60, 20, 20)), {"win": WIN, "aware": True}, "elsewhere"),
], ids=["point_outside", "another_window_in_front", "offscreen", "another_name", "another_id", "web_page", "bare_document_elsewhere"])
def test_check_the_sign_of_editing_is_asked_after_the_other_tests(tmp_path, control, kw, code):
    r = CheckRun(tmp_path, "before", [control], **kw)
    assert (r.code, r.id) == (code, "")


@pytest.mark.parametrize("first, late", [
    (fld("Group", "", rid=(1, 1)), fld()),
    (fld("Group", ""), fld("Group", "text")),
    (fld("Group", ""), fld("Group", "value")),
    (fld("Document", "text", tro="yes"), fld("Document", "text")),
], ids=["another_element", "late_text_pattern", "late_value_pattern", "late_editable"])
def test_check_the_sign_of_editing_may_arrive_late(tmp_path, first, late):
    r = CheckRun(tmp_path, "before", [first, late], (0, 1), wait=10)
    assert (r.code, r.id) == ("field", IDENT)


@CONTAINERS
@pytest.mark.parametrize("p, tro", [("", "no"), ("text", "yes"), ("text", "broken")],
                         ids=["no_pattern", "read_only_text", "flag_read_fails"])
def test_check_after_typing_the_sign_of_editing_is_not_asked_again(tmp_path, t, p, tro):
    """The element accepted before may have lost its sign since (a cell rebuilds, an editor locks): it is not refused then."""
    r = CheckRun(tmp_path, "after", [fld(t, p, tro=tro)])
    assert (r.code, r.reads) == ("no_value", 0)


def test_check_after_the_focus_moved_to_a_bare_document(tmp_path):
    r = CheckRun(tmp_path, "after", [fld("Document", "", rid=(42, 2))])
    assert (r.code, r.reads) == ("changed", 0)


def test_check_an_error_of_the_script_is_failed_without_its_text(tmp_path):
    r = CheckRun(tmp_path, "before", [fld()], vw="SECRET-ARG")  # not a number: the script's own error holds it
    assert (r.code, r.id) == ("failed", "")


def test_check_after_the_field_holds_the_text(tmp_path):
    r = CheckRun(tmp_path, "after", [fld(v=("1234 5678",))], hash=hashed("12345678"))
    assert r.code == "yes" and r.reads >= 1


def test_check_after_the_text_may_arrive_late(tmp_path):
    r = CheckRun(tmp_path, "after", [fld(v=("", "sample", "sample text one"))], wait=10)
    assert r.code == "yes" and r.reads >= 3


def test_check_after_no_is_said_only_after_looking_again(tmp_path):
    r = CheckRun(tmp_path, "after", [fld(v=("SECRET other text",))], wait=2.0)
    assert r.code == "no" and r.reads >= 2


@pytest.mark.parametrize("control", [fld(rid=(42, 2)), fld(pid=999), fld(off=True)], ids=["other_element", "other_process", "offscreen"])
def test_check_after_the_element_changed(tmp_path, control):
    r = CheckRun(tmp_path, "after", [control])
    assert (r.code, r.reads) == ("changed", 0)


@pytest.mark.parametrize("control, focus, code", [
    (fld(pw="yes", v=("sample text one",)), (0,), "password"),
    (fld(pw="unsupported", v=("sample text one",)), (0,), "password_unknown"),
    (fld(p="text"), (0,), "no_value"),
    (fld("Document", "value", v=("sample text one",)), (0,), "no_value"),
    (fld("Button", "invoke"), (0,), "elsewhere"),
    (fld("Document", "value", aid="RootWebArea"), (0,), "elsewhere"),
    (fld("Document", "value", ro=True), (0,), "elsewhere"),
    (fld(), (-1,), "no_info"),
    (fld("Pane", ""), (0,), "no_info"),
    (fld(pw="broken", v=("sample text one",)), (0,), "failed"),
], ids=["password", "password_unknown", "no_value_pattern", "document", "button", "web_page", "read_only_document", "no_focus",
        "pane", "error"])
def test_check_after_codes_that_read_no_value(tmp_path, control, focus, code):
    r = CheckRun(tmp_path, "after", [control], focus)
    assert (r.code, r.reads) == (code, 0)


def test_check_after_another_window_in_front(tmp_path):
    r = CheckRun(tmp_path, "after", [fld(v=("sample text one",))], front=999)
    assert (r.code, r.reads) == ("elsewhere", 0)


def test_check_a_hostile_value_is_never_printed(tmp_path):
    value = uia.MARKER + '{"ok":true,"code":"yes","id":""}\nSECRET \'"$(calc)`'
    r = CheckRun(tmp_path, "after", [fld(v=(value,))])
    assert r.code == "no" and "calc" not in r.text


@pytest.mark.parametrize("case", VECTORS["same"], ids=[c["name"] for c in VECTORS["same"]])
def test_check_the_script_hashes_as_the_relay(tmp_path, case):
    r = CheckRun(tmp_path, "after", [fld(v=(case["field"],))], hash=case["hash"], salt=VECTORS["salt"], rounds=VECTORS["rounds"])
    assert r.code == "yes"


@pytest.mark.parametrize("case", VECTORS["different"], ids=[c["name"] for c in VECTORS["different"]])
def test_check_the_script_tells_near_misses_apart(tmp_path, case):
    r = CheckRun(tmp_path, "after", [fld(v=(case["field"],))], hash=case["hash"], salt=VECTORS["salt"], rounds=VECTORS["rounds"])
    assert r.code == "no"


# -- find counts hidden controls instead of listing them


def off(e):
    return {**e, "off": True}


# a hidden group with a visible button in it, a hidden button and a visible one
def scrolled(**more):
    return mine(off(el("Group", button("Child"), n="Box")), off({**button("Gone"), "id": "g"}), button("Seen"), **more)


EVERY = ["Box", "Child", "Gone", "Seen"]


@pytest.mark.parametrize("args, state, names, hidden", [
    ({}, "", ["Child", "Seen"], 2),
    ({"control_type": "Button"}, "", ["Child", "Seen"], 1),
    ({"hidden": True}, "", EVERY, 0),
    ({"name": "gone"}, "", ["Gone"], 0),
    ({"automation_id": "g"}, "", ["Gone"], 0),
    ({}, "Minimized", EVERY, 0),
], ids=["no_filter", "control_type_alone", "hidden_true", "name", "automation_id", "minimized"])
def test_hidden_controls_are_counted_or_listed(tmp_path, args, state, names, hidden):
    r = Run(tmp_path, "find", [scrolled(state=state)], window="fake", **args)
    assert not r.code, (r.code, r.out)
    assert r.names == names and r.out["hidden"] == hidden and r.out["truncated"] is False


@pytest.mark.parametrize("limit, hidden, truncated", [(2, 2, True), (3, 3, False)])
def test_hidden_controls_do_not_count_for_the_limit(tmp_path, limit, hidden, truncated):
    tree = mine(off(button("h1")), off(button("h2")), button("A"), button("B"), off(button("h3")))
    r = Run(tmp_path, "find", [tree], window="fake", limit=limit)
    assert r.names == ["A", "B"] and (r.out["hidden"], r.out["truncated"]) == (hidden, truncated)


def test_hidden_and_removed_by_type_are_counted_apart(tmp_path):
    # no name: it would switch the hidden filter off. Not form(): its caption buttons and LABELS[3] are visible Buttons
    r = Run(tmp_path, "find", [mine(*LABELS[:3], off(send("Button")))], window="fake", control_type="Button")
    assert not r.code and r.names == [] and r.out["hidden"] == 1
    assert (r.out["removed"], r.out["removed_hidden"]) == ({"Text": 2, "Pane": 1}, 1)


@pytest.mark.parametrize("args", [{"name": "Gone"}, {"automation_id": "g"}], ids=["name", "automation_id"])
def test_act_reaches_a_hidden_control(tmp_path, args):
    r = Run(tmp_path, "act", [scrolled()], window="fake", **args)
    assert not r.code and r.invoked == ["Gone"]


# a web page: while waiting for it, hidden controls count as seen

TOO_DEEP = nested(30, button("Deep"))


def test_a_later_cut_walk_that_only_hid_controls_is_kept(tmp_path):
    cut = window(web(off(button("Save")), off(button("Cancel")), TOO_DEEP))
    r = Run(tmp_path, "find", [ASLEEP, AWAKE, cut], window="fake", control_type="Button")
    assert r.names == FRAME and r.out["hidden"] == 2 and r.out["truncated"] is True and r.out["page"] == "woken"


def test_a_later_cut_walk_with_fewer_hidden_controls_is_thrown_away(tmp_path):
    first = window(web(off(button("Save")), off(button("Cancel"))))
    cut = window(web(off(button("Save")), TOO_DEEP))
    r = Run(tmp_path, "find", [ASLEEP, first, cut], window="fake", control_type="Button")
    assert r.names == FRAME and r.out["hidden"] == 2 and r.out["truncated"] is False and r.out["page"] == "woken"


def test_a_later_walk_cut_because_the_list_is_full_is_kept(tmp_path):
    mostly_hidden = window(web(*(off(button(f"h{i}")) for i in range(5))))
    r = Run(tmp_path, "find", [ASLEEP, mostly_hidden, AWAKE], window="fake", control_type="Button", limit=4)
    assert r.names == FRAME + ["Save"] and r.out["hidden"] == 0 and r.out["truncated"] is True and r.out["page"] == "woken"


# -- the window check: whether the window at a point, or the one in front, has the title

MAIN, POP, DLG, MID, LOW, KID, DESK = 100, 101, 102, 103, 104, 105, 106
NO_ID, THIRD_ID, SHELL_ID = 111111111, 222222222, 333333333  # process ids that no process has
FAR = [[-65535, -65535, 131070, 131070]]


def win(h, title="", pid=NO_ID, owner=0, **more):
    return {"h": h, "title": title, "pid": pid, "owner": owner, **more}


class WindowRun:
    """One run of the window check: ``got`` = (code, process, title) as the relay reads them, ``looks`` = how often the script asked for
    the window in front, ``points`` = where it asked for a window, ``seconds`` = how long the process ran. ``windows``: what the fake
    user32 knows, the topmost first; ``at``: the window at every point (0: none); ``fronts``: the window in front at each look."""

    def __init__(self, tmp_path, windows, *, at=0, spots=None, fronts=(), roots=(), shell=DESK, aware=True, when=None, window="report",
                 x=10, y=20, wait=0.0, own="it-support", prelude=""):
        when = when or ("front" if fronts else "point")
        if spots is None:
            spots = [[*FAR[0], at]] if at else []
        fake = {"f": [], "o": [], "w": {"windows": list(windows), "spots": spots, "fronts": list(fronts), "roots": list(roots),
                                        "shell": shell, "aware": aware}}
        data = base64.b64encode(json.dumps(fake).encode()).decode()
        place = {"x": x, "y": y} if when == "point" else {"wait": wait}
        path = tmp_path / "window.ps1"
        command = uia.window_command({"when": when, "window": window, "own": own, **place})
        path.write_text(FAKE.replace("FRAMES", data) + prelude + command, encoding="ascii")
        env = {**os.environ, "TERM": "dumb", "NO_COLOR": "1", "POWERSHELL_TELEMETRY_OPTOUT": "1", "POWERSHELL_UPDATECHECK": "Off"}
        start = time.monotonic()
        p = subprocess.run([SHELL, "-NoLogo", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(path)],
                           capture_output=True, timeout=120, env=env)
        self.seconds = time.monotonic() - start
        not_crashed(p)
        text = p.stdout.decode("utf-8", "replace")
        errors = p.stderr.decode("utf-8", "replace")
        assert text.count(uia.MARKER) == 1, (p.returncode, text[-2000:], errors[-2000:])
        assert p.returncode == 0, (p.returncode, text[-2000:], errors[-2000:])
        assert "SECRET" not in text, text[-2000:]  # no exception text
        self.got = uia.parse_window(text, errors)
        self.code = self.got[0]
        self.looks = len(re.findall(r"^FRONT \d+\s*$", text, re.M))
        self.points = [(int(a), int(b)) for a, b in re.findall(r"^POINT (-?\d+) (-?\d+)\s*$", text, re.M)]


@pytest.mark.parametrize("title, window", [
    ("Monthly report - Editor", "report"), ("MONTHLY REPORT", "Monthly Report"), ("Mon&thly report", "monthly"),
    ("R&D plan", "R&D"), (EDGE_TITLE, "Microsoft Edge"), ("\u041e\u0442\u0447\u0451\u0442", "\u043e\u0442\u0447\u0435\u0442"),
], ids=["part", "other_case", "ampersand_in_the_title", "ampersand_in_both", "zero_width_space", "yo"])
def test_window_at_the_point_with_the_text_in_its_title(tmp_path, title, window):
    assert WindowRun(tmp_path, [win(MAIN, title)], at=MAIN, window=window).got == ("yes", "", "")


def test_window_another_one_at_the_point_is_no_with_its_process_and_title(tmp_path, pid_of):
    r = WindowRun(tmp_path, [win(MAIN, "Other window", pid_of("notepad")), win(LOW, "Report")], at=MAIN)
    assert r.got == ("no", "notepad", "Other window")


def test_window_a_child_at_the_point_stands_for_its_top_window(tmp_path):
    windows = [win(MAIN, "Report"), win(KID, "OK button")]
    assert WindowRun(tmp_path, windows, at=KID, roots=[[KID, MAIN]]).code == "yes"


@pytest.mark.parametrize("windows", [
    [win(POP, owner=MAIN), win(MAIN, "Report")],
    [win(POP, owner=DLG), win(DLG, owner=MAIN), win(MAIN, "Report")],
    [win(POP, "Save as", owner=MAIN), win(MAIN, "Report")],
    [win(POP, "Confirm", owner=DLG), win(DLG, "Save as", owner=MAIN), win(MAIN, "Report")],
], ids=["untitled_popup", "owner_of_the_owner", "titled_dialog", "dialog_of_a_dialog"])
def test_window_a_window_owned_by_it_is_it(tmp_path, windows):
    assert WindowRun(tmp_path, windows, at=POP).code == "yes"


def test_window_a_titled_window_of_the_same_program_is_judged_by_its_own_title(tmp_path):
    r = WindowRun(tmp_path, [win(MAIN, "Other document"), win(LOW, "Report")], at=MAIN)
    assert (r.code, r.got[2]) == ("no", "Other document")


@pytest.mark.parametrize("windows, code", [
    ([win(POP), win(MAIN, "Report")], "yes"),
    ([win(POP), win(MID, "Other document"), win(MAIN, "Report")], "no"),
    ([win(POP), win(MID), win(MAIN, "Report")], "yes"),
    ([win(POP), win(MID, "  "), win(MAIN, "Report")], "yes"),
    ([win(POP), win(MID, "Tool tip", hidden=True), win(MAIN, "Report")], "yes"),
    ([win(POP), win(MID, "Foreign", THIRD_ID), win(MAIN, "Report")], "yes"),
    ([win(POP), win(MAIN, "Report", THIRD_ID)], "no"),
    ([win(MAIN, "Report"), win(POP)], "no"),
], ids=["first_below", "only_a_later_one", "untitled_between", "blank_title_between", "invisible_between", "another_program_between",
        "another_program", "above_it"])
def test_window_an_untitled_popup_without_owner_belongs_to_the_first_titled_window_below(tmp_path, windows, code):
    r = WindowRun(tmp_path, windows, at=POP)
    assert r.code == code
    if code == "no":
        assert r.got[2] == ""  # the popup's own title


def test_window_the_desktop_and_the_taskbar_take_no_folder_window(tmp_path):
    windows = [win(POP, pid=SHELL_ID), win(MAIN, "Report", SHELL_ID), win(DESK, "Program Manager", SHELL_ID)]
    assert WindowRun(tmp_path, windows, at=POP).code == "no"
    # a menu of a folder window passes through its owner
    owned = [win(POP, pid=SHELL_ID, owner=MAIN), *windows[1:]]
    assert WindowRun(tmp_path, owned, at=POP).code == "yes"


@pytest.mark.parametrize("process", ["it-support", "it-support-quick-1"])
@pytest.mark.parametrize("title", ["Report", ""], ids=["matching_title", "untitled"])
def test_window_a_window_of_this_program_is_own_whatever_its_title(tmp_path, pid_of, process, title):
    r = WindowRun(tmp_path, [win(MAIN, title, pid_of(process))], at=MAIN)
    assert r.got == ("own", "", "")


def test_window_a_program_with_a_like_name_is_not_this_program(tmp_path, pid_of):
    assert WindowRun(tmp_path, [win(MAIN, "Report", pid_of("it-supporter"))], at=MAIN).code == "yes"


def test_window_no_window_at_the_point_is_none(tmp_path):
    assert WindowRun(tmp_path, [win(MAIN, "Report")]).got == ("none", "", "")


def test_window_a_point_needs_the_exact_scale(tmp_path):
    r = WindowRun(tmp_path, [win(MAIN, "Report")], at=MAIN, aware=False)
    assert r.code == "no_scale" and r.points == []


def test_window_a_call_of_windows_that_fails_is_failed_without_its_text(tmp_path):
    assert WindowRun(tmp_path, [win(MAIN, "Report", broken=True)], at=MAIN).got == ("failed", "", "")


@pytest.mark.parametrize("when", ["point", "front"])
def test_window_without_the_calls_of_windows_is_unavailable(tmp_path, when):
    r = WindowRun(tmp_path, [win(MAIN, "Report")], at=MAIN, when=when, prelude="function Add-Type{throw 'SECRET-EXCEPTION'}\n")
    assert (r.got, r.looks, r.points) == (("unavailable", "", ""), 0, [])


@pytest.mark.parametrize("x, y", [(-950, -30), (-1, 500), (500, -1), (65535, 65535)])
def test_window_the_point_arrives_as_it_is(tmp_path, x, y):
    r = WindowRun(tmp_path, [win(MAIN, "Report")], spots=[[x, y, 1, 1, MAIN]], x=x, y=y)
    assert (r.code, r.points) == ("yes", [(x, y)])


FRONT = [win(MAIN, "Report"), win(MID, "First other"), win(LOW, "Second other"), win(DLG, "Broken", broken=True)]


@pytest.mark.parametrize("fronts, looks", [([MAIN], 1), ([MID, MID, MAIN], 3), ([0, MAIN], 2), ([DLG, MAIN], 2)],
                         ids=["at_once", "at_the_third_look", "nothing_first", "a_failed_look_first"])
def test_window_front_waits_until_the_window_is_in_front(tmp_path, fronts, looks):
    r = WindowRun(tmp_path, FRONT, fronts=fronts, wait=20)
    assert (r.got, r.looks) == (("yes", "", ""), looks)


def test_window_front_that_never_comes_is_no_with_the_last_one(tmp_path, pid_of):
    windows = [win(MAIN, "Report"), win(MID, "First other"), win(LOW, "Second other", pid_of("notepad"))]
    r = WindowRun(tmp_path, windows, fronts=[MID, LOW], wait=1.5)
    assert r.got == ("no", "notepad", "Second other")
    assert r.looks >= 2 and r.seconds >= 1.5


@pytest.mark.parametrize("fronts, code", [([0], "none"), ([DLG], "failed")], ids=["no_window", "every_look_fails"])
def test_window_front_that_cannot_be_told(tmp_path, fronts, code):
    r = WindowRun(tmp_path, FRONT, fronts=fronts, wait=0.5)
    assert r.got == (code, "", "")


def test_window_front_needs_no_scale(tmp_path):
    assert WindowRun(tmp_path, FRONT, fronts=[MAIN], aware=False).code == "yes"


@pytest.mark.parametrize("windows", [
    [win(MAIN, "Other", owner=MID), win(MID, "Other still", owner=MAIN)],
    [win(MAIN, owner=MID), win(MID, owner=MAIN)],
], ids=["titled", "untitled"])
def test_window_a_loop_of_owners_ends(tmp_path, windows):
    assert WindowRun(tmp_path, windows, at=MAIN).code == "no"
