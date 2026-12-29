# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""uia.ps1 as the relay sends it, run by a real PowerShell against a fake UI Automation: a Chromium window whose page appears only after the
first query. The CI job `python` runs it in PowerShell 7 on Linux, the job `windows` in Windows PowerShell 5.1 (IT_SUPPORT_TEST_POWERSHELL,
`--noconftest`: only it_support.uia is imported). Real UI Automation is not covered."""
from __future__ import annotations

import base64
import json
import os
import re
import shutil
import subprocess

import pytest

from it_support import uia

SHELL = os.environ.get("IT_SUPPORT_TEST_POWERSHELL") or shutil.which("pwsh")
pytestmark = pytest.mark.skipif(not SHELL, reason="no PowerShell")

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
  public struct Box { public double X, Y, Width, Height; public bool IsEmpty { get { return Width <= 0; } } }
  public class Info {
    public string Name = "", AutomationId = "", ClassName = ""; public ControlType ControlType = new ControlType();
    public bool IsEnabled = true, IsOffscreen = false; public int ProcessId = 0, NativeWindowHandle = 0; public Box BoundingRectangle;
  }
  public class InvokePattern {
    public static readonly AutomationPattern Pattern = new AutomationPattern("InvokePatternIdentifiers.Pattern");
    string name; public InvokePattern(string n) { name = n; }
    public void Invoke() { Console.Out.WriteLine("INVOKED " + name); Console.Out.Flush(); }
  }
  public class WindowInfo { public string WindowVisualState = "Normal"; }
  public class WindowPattern {
    public static readonly AutomationPattern Pattern = new AutomationPattern("WindowPatternIdentifiers.Pattern");
    public WindowInfo Current = new WindowInfo();
  }
  public class AutomationElement {
    public static AutomationElement RootElement = new AutomationElement();
    public static List<AutomationElement> Frames = new List<AutomationElement>(); static int frame = 0;
    public Info Current = new Info(); public string State = ""; public AutomationElement Parent; public List<AutomationElement> Kids = new List<AutomationElement>();
    public void Add(AutomationElement k) { k.Parent = this; Kids.Add(k); }
    public AutomationElement[] FindAll(TreeScope s, Condition c) { return new AutomationElement[] { Frames[0] }; }
    public static AutomationElement FromHandle(IntPtr h) {
      if (h.ToInt64() != 4242) throw new ArgumentException("handle");
      Console.Out.WriteLine("AGAIN"); if (frame < Frames.Count - 1) frame++; return Frames[frame];
    }
    public AutomationPattern[] GetSupportedPatterns() { return Current.ControlType.ProgrammaticName == "ControlType.Button" ? new AutomationPattern[] { InvokePattern.Pattern } : new AutomationPattern[0]; }
    public object GetCurrentPattern(AutomationPattern p) {
      if (p == InvokePattern.Pattern && GetSupportedPatterns().Length > 0) return new InvokePattern(Current.Name);
      if (p == WindowPattern.Pattern && State != "") { WindowPattern w = new WindowPattern(); w.Current.WindowVisualState = State; return w; }
      throw new InvalidOperationException("pattern");
    }
  }
  public class TreeWalker {
    public static readonly TreeWalker ControlViewWalker = new TreeWalker();
    public AutomationElement GetFirstChild(AutomationElement e) { return e.Kids.Count > 0 ? e.Kids[0] : null; }
    public AutomationElement GetNextSibling(AutomationElement e) { int i = e.Parent.Kids.IndexOf(e) + 1; return i < e.Parent.Kids.Count ? e.Parent.Kids[i] : null; }
    public AutomationElement GetParent(AutomationElement e) { return e.Parent; }
  }
}
'@
function Add-Type{}
if(-not (Get-Alias sleep -ErrorAction SilentlyContinue)){ function sleep{ param([int]$m) [Threading.Thread]::Sleep($m) } }
function FakeEl($o){
  $e=New-Object System.Windows.Automation.AutomationElement
  $e.Current.Name=[string]$o.n; $e.Current.AutomationId=[string]$o.id; $e.Current.ClassName=[string]$o.c; $e.State=[string]$o.state
  $e.Current.ControlType.ProgrammaticName='ControlType.'+$o.t; $e.Current.NativeWindowHandle=4242
  foreach($k in $o.k){ if($k){ $e.Add((FakeEl $k)) } }
  $e
}
foreach($f in ([Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('FRAMES'))|ConvertFrom-Json).f){ [System.Windows.Automation.AutomationElement]::Frames.Add((FakeEl $f)) }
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
    """The parsed answer (``out``) or the error (``code``, ``out`` = its data), how often the window was taken again and what was invoked."""

    def __init__(self, tmp_path, op, frames, **args):
        args = {"timeout_s": 20, **({"limit": 30} if op == "find" else {"action": "invoke"}), **args}
        data = base64.b64encode(json.dumps({"f": frames}).encode()).decode()
        path = tmp_path / "run.ps1"
        path.write_text(FAKE.replace("FRAMES", data) + uia.build_command(op, args), encoding="ascii")
        env = {**os.environ, "TERM": "dumb", "NO_COLOR": "1", "POWERSHELL_TELEMETRY_OPTOUT": "1", "POWERSHELL_UPDATECHECK": "Off"}
        p = subprocess.run([SHELL, "-NoLogo", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(path)],
                           capture_output=True, timeout=120, env=env)
        text = p.stdout.decode("utf-8", "replace")
        assert text.count(uia.MARKER) == 1, (p.returncode, text[-2000:], p.stderr.decode("utf-8", "replace")[-2000:])
        self.again = len(re.findall(r"^AGAIN\s*$", text, re.M))
        self.invoked = [m.strip() for m in re.findall(r"^INVOKED (.*)$", text, re.M)]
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
