# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""One-off measurement for a CI runner with an interactive desktop, never merged: support_ui_find's script as it is (A) and with the
client-side providers registered in it (B), against WPF, WinForms, plain Win32 and Edge windows; then two facts about WindowFromPoint and
one about SetForegroundWindow. Every result line starts with ``P|``."""
import base64
import json
import os
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "server" / "src"))

from it_support import uia  # noqa: E402

SHELL = ["powershell.exe", "-NoLogo", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass"]
LABELS = ("Send", "Plain", "Pick", "Tick", "Close", "File")
RUNS = 7

# -- the variants

SCRIPT_A = uia.script
_raw = (Path(uia.__file__).with_name("uia") / "uia.ps1").read_text(encoding="utf-8")
_MARK = "#[check\n# client-side providers"
_TABLE = "([UIAutomationClientsideProviders.UIAutomationClientSideProviders]::ClientSideProviderDescriptionTable)"
assert _raw.count(_MARK) == 1 and _raw.count(_TABLE) == 1
FILTERED = '(([UIAutomationClientsideProviders.UIAutomationClientSideProviders]::ClientSideProviderDescriptionTable|?{$_.ClassName-ne"#nonclient"}))'
_wide = _raw.replace(_MARK, "#[check find\n# client-side providers")
_SCRIPTS = {"A": SCRIPT_A("find"), "B": uia.minify(uia._part(_wide, "find")),
            "C": uia.minify(uia._part(_wide.replace(_TABLE, FILTERED), "find"))}
assert "RegisterClientSideProviders" not in _SCRIPTS["A"] and "#nonclient" in _SCRIPTS["C"]


def command(variant: str, **args) -> str:
    uia.script = lambda op="": _SCRIPTS[variant]
    try:
        return uia.build_command("find", {"limit": 100, "timeout_s": 20, **args})
    finally:
        uia.script = SCRIPT_A


def say(*parts) -> None:
    print("P|" + "|".join(p if isinstance(p, str) else json.dumps(p, ensure_ascii=True, separators=(",", ":")) for p in parts), flush=True)


def powershell(path: Path, *args: str, sta: bool = False, timeout: int = 90):
    return subprocess.run([*SHELL, *(["-STA"] if sta else []), "-File", str(path), *args], capture_output=True, timeout=timeout,
                          stdin=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW)


def find(folder: Path, variant: str, **args):
    """(the parsed result or an error word, wall time of the whole powershell.exe process)"""
    path = folder / f"ui-{variant}.ps1"
    path.write_text(command(variant, **args), encoding="ascii")
    start = time.perf_counter()
    p = powershell(path)
    took = time.perf_counter() - start
    try:
        return uia.parse_output(p.stdout.decode("utf-8", "replace")), took
    except uia.UiaError as e:
        return {"error": e.code, "detail": str(e.data.get("detail", ""))[:200]}, took


# -- the windows

WPF = r"""param([string]$Out)
$ErrorActionPreference='Stop'
Add-Type -AssemblyName PresentationFramework,PresentationCore,WindowsBase,System.Xaml
$w=New-Object Windows.Window
$w.Title='probe wpf'; $w.WindowStartupLocation='Manual'; $w.Left=40; $w.Top=40; $w.Width=360; $w.Height=520; $w.Topmost=$true
$w.Content=New-Object Windows.Controls.StackPanel
function Add-Control($type,$id){ $c=New-Object "Windows.Controls.$type"; $c.Name=$id; $c.Margin='6'; $null=$w.Content.Children.Add($c); $c }
$c=Add-Control 'TextBox' 'plain'; [Windows.Automation.AutomationProperties]::SetName($c,'Plain')
$c=Add-Control 'Button' 'send'; $c.Content='Send'
$c=Add-Control 'Button' 'send2'; $t=New-Object Windows.Controls.TextBlock; $t.Text='Send'; $c.Content=$t
$c=Add-Control 'Button' 'open'; $c.Content='Open'
$c=Add-Control 'Button' 'ownclose'; $c.Content='Close'
$c=Add-Control 'CheckBox' 'tick'; $c.Content='Tick'
$c=Add-Control 'Label' 'picklabel'; $c.Content='Pick'
$c=Add-Control 'ComboBox' 'pick'; [Windows.Automation.AutomationProperties]::SetName($c,'Pick'); $null=$c.Items.Add('Alpha'); $null=$c.Items.Add('Beta'); $c.SelectedIndex=0
$c=Add-Control 'ListBox' 'picklist'; [Windows.Automation.AutomationProperties]::SetName($c,'Pick list'); $null=$c.Items.Add('Pick one'); $null=$c.Items.Add('Other')
$w.Add_ContentRendered({ $null=$w.Activate(); [IO.File]::WriteAllText($Out,'true') })
$null=$w.ShowDialog()
"""
WINFORMS = r"""param([string]$Out)
$ErrorActionPreference='Stop'
Add-Type -AssemblyName System.Windows.Forms,System.Drawing
$form=New-Object Windows.Forms.Form
$form.Text='probe winforms'; $form.StartPosition='Manual'; $form.TopMost=$true
$form.Location=New-Object Drawing.Point(40,40); $form.ClientSize=New-Object Drawing.Size(360,520)
function New-Control($type,$id,$y,$text,$parent){ if(-not $parent){$parent=$form}; $c=New-Object "Windows.Forms.$type"; $c.Name=$id; $c.Location=New-Object Drawing.Point(20,$y); $c.Width=300; if($text){$c.Text=$text}; $parent.Controls.Add($c); $c }
$null=New-Control 'Label' 'plainlabel' 10 'Plain'
$null=New-Control 'TextBox' 'plain' 35
$null=New-Control 'Button' 'send' 70 'Send'
$null=New-Control 'Button' 'ownclose' 400 'Close'
$c=New-Control 'TextBox' 'multi' 435; $c.Multiline=$true; $c.ScrollBars='Vertical'; $c.Height=60; $c.Text="1`r`n2`r`n3`r`n4`r`n5`r`n6`r`n7`r`n8"
$menu=New-Object Windows.Forms.MainMenu; $mi=$menu.MenuItems.Add('File'); $null=$mi.MenuItems.Add('Exit'); $form.Menu=$menu
$null=New-Control 'CheckBox' 'tick' 105 'Tick'
$null=New-Control 'RadioButton' 'pickradio' 135 'Pick'
$null=New-Control 'Label' 'picklabel' 170 'Pick'
$c=New-Control 'ComboBox' 'pick' 195; $null=$c.Items.Add('Alpha'); $null=$c.Items.Add('Beta'); $c.SelectedIndex=0
$c=New-Control 'ListBox' 'picklist' 235; $c.Height=60; $null=$c.Items.Add('Pick one'); $null=$c.Items.Add('Other')
$g=New-Control 'GroupBox' 'group' 310 'Tick group'; $g.Height=80
$null=New-Control 'RadioButton' 'inner' 30 'Tick inner' $g
$form.Add_Shown({ $form.Activate(); [IO.File]::WriteAllText($Out,'true') })
[Windows.Forms.Application]::Run($form)
"""
WIN32 = r"""param([string]$Out)
$ErrorActionPreference='Stop'
Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;
public static class Plain32 {
  public delegate IntPtr WndProc(IntPtr h, uint m, IntPtr w, IntPtr l);
  [StructLayout(LayoutKind.Sequential, CharSet=CharSet.Unicode)]
  public struct WNDCLASSEX { public uint cbSize, style; public WndProc proc; public int clsExtra, wndExtra; public IntPtr inst, icon, cursor, brush;
    public string menu, name; public IntPtr iconSm; }
  [StructLayout(LayoutKind.Sequential)]
  public struct MSG { public IntPtr h; public uint m; public IntPtr w, l; public uint time; public int x, y; }
  [DllImport("user32.dll", CharSet=CharSet.Unicode)] static extern ushort RegisterClassEx(ref WNDCLASSEX c);
  [DllImport("user32.dll", CharSet=CharSet.Unicode)] static extern IntPtr CreateWindowEx(int ex, string cls, string text, uint style, int x, int y, int w, int h, IntPtr parent, IntPtr menu, IntPtr inst, IntPtr p);
  [DllImport("user32.dll", CharSet=CharSet.Unicode)] static extern IntPtr DefWindowProc(IntPtr h, uint m, IntPtr w, IntPtr l);
  [DllImport("user32.dll", CharSet=CharSet.Unicode)] static extern IntPtr SendMessage(IntPtr h, uint m, IntPtr w, string l);
  [DllImport("user32.dll")] static extern int GetMessage(out MSG m, IntPtr h, uint a, uint b);
  [DllImport("user32.dll")] static extern bool TranslateMessage(ref MSG m);
  [DllImport("user32.dll")] static extern IntPtr DispatchMessage(ref MSG m);
  [DllImport("user32.dll")] static extern bool SetForegroundWindow(IntPtr h);
  [DllImport("user32.dll")] static extern void PostQuitMessage(int c);
  [DllImport("kernel32.dll", CharSet=CharSet.Unicode)] static extern IntPtr GetModuleHandle(string n);
  [DllImport("user32.dll")] static extern IntPtr CreateMenu();
  [DllImport("user32.dll")] static extern IntPtr CreatePopupMenu();
  [DllImport("user32.dll", CharSet=CharSet.Unicode)] static extern bool AppendMenu(IntPtr m, uint f, IntPtr id, string text);
  [DllImport("user32.dll")] static extern bool SetMenu(IntPtr h, IntPtr m);
  static WndProc keep = Proc;
  static IntPtr Proc(IntPtr h, uint m, IntPtr w, IntPtr l) { if (m == 2) { PostQuitMessage(0); return IntPtr.Zero; } return DefWindowProc(h, m, w, l); }
  static int id = 100;
  static IntPtr top, inst;
  static IntPtr Child(string cls, string text, uint style, int y, int h) {
    IntPtr c = CreateWindowEx(0, cls, text, 0x50000000u | style, 20, y, 300, h, top, (IntPtr)(id++), inst, IntPtr.Zero);
    if (c == IntPtr.Zero) throw new Exception("CreateWindowEx " + cls);
    return c;
  }
  public static void Run(string ready) {
    inst = GetModuleHandle(null);
    WNDCLASSEX k = new WNDCLASSEX();
    k.cbSize = (uint)Marshal.SizeOf(typeof(WNDCLASSEX)); k.proc = keep; k.inst = inst; k.brush = (IntPtr)16; k.name = "ProbePlain32";
    if (RegisterClassEx(ref k) == 0) throw new Exception("RegisterClassEx");
    top = CreateWindowEx(8, "ProbePlain32", "probe win32", 0x10CF0000u, 40, 40, 380, 560, IntPtr.Zero, IntPtr.Zero, inst, IntPtr.Zero);
    Child("STATIC", "Plain", 0, 10, 20);
    Child("EDIT", "", 0x00810000u, 35, 24);
    Child("BUTTON", "Send", 0x00010000u, 70, 28);
    Child("BUTTON", "Tick", 0x00010003u, 105, 24);
    Child("BUTTON", "Pick", 0x00010009u, 135, 24);
    Child("STATIC", "Pick", 0, 170, 20);
    Child("BUTTON", "Close", 0x00010000u, 400, 28);
    IntPtr multi = Child("EDIT", "", 0x00A10004u, 435, 60);
    SendMessage(multi, 0x0C, IntPtr.Zero, "1\r\n2\r\n3\r\n4\r\n5\r\n6\r\n7\r\n8");
    IntPtr bar = CreateMenu(), sub = CreatePopupMenu();
    AppendMenu(sub, 0, (IntPtr)1, "Exit"); AppendMenu(bar, 0x10, sub, "File"); SetMenu(top, bar);
    IntPtr combo = Child("COMBOBOX", "", 0x00210003u, 195, 120);
    SendMessage(combo, 0x143, IntPtr.Zero, "Alpha"); SendMessage(combo, 0x143, IntPtr.Zero, "Beta"); SendMessage(combo, 0x14E, IntPtr.Zero, null);
    IntPtr list = Child("LISTBOX", "", 0x00A10001u, 235, 70);
    SendMessage(list, 0x180, IntPtr.Zero, "Pick one"); SendMessage(list, 0x180, IntPtr.Zero, "Other");
    SetForegroundWindow(top);
    System.IO.File.WriteAllText(ready, "true");
    MSG m;
    while (GetMessage(out m, IntPtr.Zero, 0, 0) > 0) { TranslateMessage(ref m); DispatchMessage(ref m); }
  }
}
'@
[Plain32]::Run($Out)
"""
PAGE = """<!doctype html><html><head><meta charset="utf-8"><title>probe edge</title></head><body>
<p><label for="plain">Plain</label> <input id="plain" type="text"></p>
<p><button id="send">Send</button></p>
<p><label><input id="tick" type="checkbox">Tick</label></p>
<p><label for="pick">Pick</label> <select id="pick"><option>Alpha</option><option>Beta</option></select></p>
</body></html>
"""


def measure(folder: Path, kind: str, title: str) -> None:
    for v in "ABC":  # warm-up, thrown away
        find(folder, v, window=title)
    for v in "ABC":
        got, _ = find(folder, v, window=title)
        head = {k: got.get(k) for k in ("error", "detail", "truncated", "page", "dpi") if got.get(k) is not None}
        head["count"] = len(got.get("elements") or [])
        say("all", kind, v, head)
        for e in got.get("elements") or []:
            say("el", kind, v, [e.get("name"), e.get("type"), e.get("automation_id"), e.get("class"), e.get("patterns")])
        for label in LABELS:
            got, _ = find(folder, v, window=title, name=label)
            say("name", kind, v, label, got.get("error") or [[e.get("name"), e.get("type"), e.get("automation_id"), e.get("patterns")]
                                                             for e in got.get("elements") or []])
    times, counts = {v: [] for v in "ABC"}, {v: set() for v in "ABC"}
    for v in ("ABCCBA" * RUNS)[:3 * RUNS]:
        got, took = find(folder, v, window=title)
        times[v].append(round(took, 3))
        counts[v].add(got.get("error") or len(got.get("elements") or []))
    for v in "ABC":
        say("time", kind, v, {"median": statistics.median(times[v]), "all": times[v], "counts": sorted(map(str, counts[v]))})


def wait_file(path: Path, host: subprocess.Popen) -> str:
    end = time.monotonic() + 90
    while not path.exists():
        assert host.poll() is None and time.monotonic() < end, f"{path.name}: the window did not come up (exit {host.poll()})"
        time.sleep(0.2)
    time.sleep(1.0)
    return path.read_text(encoding="utf-8-sig").strip()


def start_window(folder: Path, name: str, source: str):
    """The window of ``source`` in a process of its own: (process, what it wrote once shown)."""
    form, ready = folder / f"{name}.ps1", folder / f"{name}.ready"
    form.write_text(source, encoding="ascii")
    ready.unlink(missing_ok=True)
    host = subprocess.Popen([*SHELL, "-STA", "-File", str(form), str(ready)], stdin=subprocess.DEVNULL,
                            creationflags=subprocess.CREATE_NO_WINDOW)
    try:
        return host, wait_file(ready, host)
    except BaseException:
        stop(host)
        raise


def stop(host: subprocess.Popen) -> None:
    subprocess.run(["taskkill", "/F", "/T", "/PID", str(host.pid)], capture_output=True)
    host.wait(timeout=30)


def windows(folder: Path) -> None:
    for kind, source in (("wpf", WPF), ("winforms", WINFORMS), ("win32", WIN32)):
        host, _ = start_window(folder, kind, source)
        try:
            time.sleep(2)
            measure(folder, kind, f"probe {kind}")
        finally:
            stop(host)


def edge(folder: Path) -> None:
    exe = next(p for p in (Path(os.environ[v]) / "Microsoft" / "Edge" / "Application" / "msedge.exe"
                           for v in ("ProgramFiles(x86)", "ProgramFiles")) if p.exists())
    page = folder / "page.html"
    page.write_text(PAGE, encoding="utf-8")
    host = subprocess.Popen([str(exe), f"--user-data-dir={folder / 'edge-profile'}", "--no-first-run", "--no-default-browser-check",
                             "--disable-sync", "--new-window", page.as_uri()], stdin=subprocess.DEVNULL)
    try:
        time.sleep(15)
        measure(folder, "edge", "probe edge")
    finally:
        stop(host)


# -- the provider table and the draft of the design

TABLE = r"""Add-Type -AssemblyName UIAutomationClient,UIAutomationTypes,UIAutomationClientsideProviders
$i=0
foreach($d in [UIAutomationClientsideProviders.UIAutomationClientSideProviders]::ClientSideProviderDescriptionTable){
  "P|table|$i|class=$($d.ClassName)|image=$($d.ImageName)|flags=$($d.Flags)|$($d.ClientSideProviderFactoryCallback.Method.DeclaringType.Name).$($d.ClientSideProviderFactoryCallback.Method.Name)"; $i++ }
"P|ps|$($PSVersionTable.PSVersion)|0xffffffffL=$(0xffffffffL)|and=$(([long]-5) -band 0xffffffffL)"
"""
PARSE = r"""param([string]$Dir)
foreach($f in Get-ChildItem $Dir -Filter *.ps1){
  $t=$null; $e=$null; $null=[Management.Automation.Language.Parser]::ParseFile($f.FullName,[ref]$t,[ref]$e)
  "P|parse|$($f.BaseName)|errors=$($e.Count)"
  foreach($x in $e|Select-Object -First 5){ "P|parseerr|$($f.BaseName)|line $($x.Extent.StartLineNumber) col $($x.Extent.StartColumnNumber)|$($x.Message)|$($x.Extent.StartScriptPosition.Line)" }
}
"""
DRAFT = (Path(__file__).with_name("uia-draft.ps1")).read_text(encoding="utf-8").replace(_TABLE, FILTERED)
ACTIONS = ("invoke", "toggle", "select", "expand", "collapse", "focus", "activate")


def draft_names(op: str, action: str = "") -> set:
    if op != "act":
        return {op}
    if action == "activate":
        return {"activate"}
    return {"act", "expand" if action == "collapse" else action}


def _keep(names: set) -> list:
    out, skip = [], False
    for ln in DRAFT.splitlines():
        t = ln.strip()
        if t.startswith("#["):
            skip = not names & set(t[2:].split())
        elif t == "#]":
            skip = False
        elif not skip:
            out.append(ln)
    return out


def draft_script(op: str, action: str = "") -> str:
    return uia.minify("\n".join(_keep(draft_names(op, action))))


def draft_run(folder: Path, args: dict) -> dict:
    payload = base64.b64encode(json.dumps(args, ensure_ascii=False, separators=(",", ":")).encode()).decode("ascii")
    path = folder / "draft-run.ps1"
    path.write_text(f"$uiaArgs='{payload}'\n" + draft_script(args["op"], args.get("action", "")), encoding="ascii")
    p = powershell(path)
    try:
        return uia.parse_output(p.stdout.decode("utf-8", "replace"))
    except uia.UiaError as e:
        return {"error": e.code, "detail": str(e.data.get("detail", e))[:300], "stderr": p.stderr.decode("utf-8", "replace")[:300]}


def short(got: dict) -> dict:
    out = {k: got[k] for k in ("error", "detail", "stderr", "how", "after", "state", "pending", "removed", "removed_hidden", "changed_note") if got.get(k)}
    if got.get("window"):
        out["fg"], out["cv"] = got["window"].get("foreground"), got["window"].get("cv")
    el = got.get("element")
    if el:
        out["element"] = [el.get("name"), el.get("type"), el.get("picked"), el.get("cv")]
    if "elements" in got:
        out["count"] = len(got["elements"])
        out["covered"] = [e.get("name") for e in got["elements"] if e.get("cv")]
        out["cv_false"] = sum(e.get("cv") is False for e in got["elements"])
    if "elements" in got:
        out["cv_true"] = [[e.get("name"), e.get("type"), e.get("automation_id"), e.get("rect"), e.get("offscreen")]
                          for e in got["elements"] if e.get("cv")]
        out["win_rect"] = (got.get("window") or {}).get("rect")
    if got.get("over"):
        out["over"] = [[w.get("process"), w.get("title")] for w in got["over"]]
    if got.get("candidates"):
        out["candidates"] = [[c.get("name"), c.get("type")] for c in got["candidates"]]
    return out


def table(folder: Path) -> None:
    path = folder / "table.ps1"
    path.write_text(TABLE, encoding="ascii")
    print(powershell(path).stdout.decode("utf-8", "replace"), flush=True)


def parse_draft(folder: Path) -> None:
    out = folder / "draft"
    out.mkdir()
    for op, action in (("find", ""), ("check", ""), *(("act", a) for a in ACTIONS), ("all", "")):
        text = uia.minify(DRAFT) if op == "all" else draft_script(op, action)
        name = action or op
        (out / f"{name}.ps1").write_text(text, encoding="ascii")
        if op != "all":
            cmd = "$uiaArgs='" + "A" * 1000 + "'\n" + text
            say("draftsize", name, uia.encoded_length(cmd) - uia.encoded_length("$uiaArgs='" + "A" * 1000 + "'\n"))
    (out / "all_today.ps1").write_text(uia.script(), encoding="ascii")
    (out / "act_all.ps1").write_text(uia.minify("\n".join(_keep({"act", *ACTIONS}))), encoding="ascii")
    (out / "act_today.ps1").write_text(uia.script("act"), encoding="ascii")
    path = folder / "parse.ps1"
    path.write_text(PARSE, encoding="ascii")
    print(powershell(path, str(out)).stdout.decode("utf-8", "replace"), flush=True)


COVER = r"""param([string]$Out)
$ErrorActionPreference='Stop'
Add-Type -AssemblyName System.Windows.Forms,System.Drawing
$form=New-Object Windows.Forms.Form
$form.Text='probe cover'; $form.StartPosition='Manual'; $form.TopMost=$true; $form.Location=New-Object Drawing.Point(30,90); $form.Size=New-Object Drawing.Size(420,120)
$form.Add_Shown({ $form.Activate(); [IO.File]::WriteAllText($Out,'true') })
[Windows.Forms.Application]::Run($form)
"""


def draft(folder: Path) -> None:
    for kind, source in (("wpf", WPF), ("winforms", WINFORMS), ("win32", WIN32)):
        title = f"probe {kind}"
        host, _ = start_window(folder, kind, source)
        cover = None
        try:
            time.sleep(2)
            run = lambda label, **a: say("draft", kind, label, short(draft_run(folder, {"window": title, "timeout_s": 20, **a})))
            run("find", op="find", limit=100)
            run("find_empty_type", op="find", limit=100, control_type="Slider")
            run("invoke Send", op="act", action="invoke", name="Send")
            run("toggle Tick", op="act", action="toggle", name="Tick", control_type="CheckBox", state="on")
            run("select Pick one", op="act", action="select", name="Pick one")
            run("expand pick", op="act", action="expand", automation_id="pick")
            run("collapse pick", op="act", action="collapse", automation_id="pick")
            run("focus Plain", op="act", action="focus", name="Plain")
            cover, _ = start_window(folder, "cover", COVER)
            run("find covered", op="find", limit=100)
            run("activate covered", op="act", action="activate")
            run("find after", op="find", limit=100)
        finally:
            for h in (cover, host):
                if h:
                    stop(h)


def main() -> int:
    failed = []
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        folder = Path(tmp)
        say("sizes", {v: uia.encoded_length(command(v, window="probe winforms")) for v in "ABC"})
        for part in (parse_draft, windows, edge, draft):
            try:
                part(folder)
            except Exception as e:  # the other parts still give their numbers
                say("broken", part.__name__, f"{type(e).__name__}: {e}"[:500])
                failed.append(part.__name__)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
