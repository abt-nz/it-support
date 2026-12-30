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
    public string Pats = ""; public bool Selected = false, Expanded = false;
    public Info Current = new Info(); public string State = ""; public AutomationElement Parent; public List<AutomationElement> Kids = new List<AutomationElement>();
    public void Add(AutomationElement k) { k.Parent = this; Kids.Add(k); }
    public AutomationElement[] FindAll(TreeScope s, Condition c) { List<AutomationElement> l = new List<AutomationElement>(); l.Add(Frames[0]); l.AddRange(Others); return l.ToArray(); }
    public static AutomationElement FromHandle(IntPtr h) {
      if (h.ToInt64() != 4242) throw new ArgumentException("handle");
      Console.Out.WriteLine("AGAIN"); if (frame < Frames.Count - 1) frame++;
      if (Frames[frame].State == "gone") throw new InvalidOperationException("gone");
      return Frames[frame];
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
  $e.Pats=[string]$o.p; $e.Expanded=$e.Pats.Contains('open'); if($o.pid){ $e.Current.ProcessId=[int]$o.pid }
  foreach($k in $o.k){ if($k){ $e.Add((FakeEl $k)) } }
  $e
}
$fake=[Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('FRAMES'))|ConvertFrom-Json
foreach($f in $fake.f){ [System.Windows.Automation.AutomationElement]::Frames.Add((FakeEl $f)) }
foreach($f in $fake.o){ if($f){ [System.Windows.Automation.AutomationElement]::Others.Add((FakeEl $f)) } }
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

    def __init__(self, tmp_path, op, frames, others=(), **args):
        args = {"timeout_s": 20, **({"limit": 30} if op == "find" else {"action": "invoke"}), **args}
        data = base64.b64encode(json.dumps({"f": frames, "o": list(others)}).encode()).decode()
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
