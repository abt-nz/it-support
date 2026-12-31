# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""One-off measurement for a CI runner with an interactive desktop, never merged: support_ui_find's script as it is (A) and with the
client-side providers registered in it (B), against WPF, WinForms, plain Win32 and Edge windows; then two facts about WindowFromPoint and
one about SetForegroundWindow. Every result line starts with ``P|``."""
import ctypes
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
LABELS = ("Send", "Plain", "Pick", "Tick")
RUNS = 7

# -- the variants

SCRIPT_A = uia.script
_raw = (Path(uia.__file__).with_name("uia") / "uia.ps1").read_text(encoding="utf-8")
_MARK = "#[check\n# client-side providers"
assert _raw.count(_MARK) == 1, "the marker line of the providers is not where it was"
_b = uia.minify(uia._part(_raw.replace(_MARK, "#[check find\n# client-side providers"), "find"))
assert "RegisterClientSideProviders" not in SCRIPT_A("find") and "RegisterClientSideProviders" in _b
assert len(_b.splitlines()) == len(SCRIPT_A("find").splitlines()) + 1


def command(variant: str, **args) -> str:
    uia.script = SCRIPT_A if variant == "A" else (lambda op="": _b)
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
    for v in "AB":  # warm-up, thrown away
        find(folder, v, window=title)
    for v in "AB":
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
    times = {"A": [], "B": []}
    counts = {"A": set(), "B": set()}
    for v in ("ABBA" * RUNS)[:2 * RUNS]:
        got, took = find(folder, v, window=title)
        times[v].append(round(took, 3))
        counts[v].add(got.get("error") or len(got.get("elements") or []))
    med = {v: statistics.median(t) for v, t in times.items()}
    for v in "AB":
        say("time", kind, v, {"median": med[v], "all": times[v], "counts": sorted(map(str, counts[v]))})
    say("diff", kind, {"B_minus_A": round(med["B"] - med["A"], 3)})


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


# -- WindowFromPoint and SetForegroundWindow

NATIVE = r"""Add-Type -Namespace Sup -Name Dpi -MemberDefinition '[DllImport("user32")] public static extern IntPtr SetThreadDpiAwarenessContext(IntPtr c); [DllImport("user32")] public static extern IntPtr GetForegroundWindow(); [DllImport("user32")] public static extern IntPtr GetAncestor(IntPtr h,uint f); [DllImport("user32")] public static extern IntPtr WindowFromPoint(long p); [DllImport("user32")] public static extern IntPtr GetLastActivePopup(IntPtr h); [DllImport("user32")] public static extern bool SetForegroundWindow(IntPtr h); [DllImport("user32")] public static extern bool ShowWindowAsync(IntPtr h,int c); [DllImport("user32")] public static extern bool IsIconic(IntPtr h); [DllImport("user32")] public static extern bool IsWindowEnabled(IntPtr h); [DllImport("user32")] public static extern bool EnableWindow(IntPtr h,bool b); [DllImport("user32")] public static extern bool SystemParametersInfo(uint a,uint b,ref uint v,uint f);'
$W32=[Sup.Dpi]; $null=$W32::SetThreadDpiAwarenessContext([IntPtr](-4))
"""
# a form that writes "<handle> <middle x> <middle y>"; it enables itself when $Out.enable appears
FORM = r"""param([string]$Out)
$ErrorActionPreference='Stop'
Add-Type -AssemblyName System.Windows.Forms,System.Drawing
""" + NATIVE + r"""
$form=New-Object Windows.Forms.Form
$form.Text='@TITLE@'; $form.StartPosition='Manual'; $form.TopMost=@TOPMOST@
$form.Location=New-Object Drawing.Point(@LEFT@,@TOP@); $form.Size=New-Object Drawing.Size(360,260)
function Say($path,$text){ [IO.File]::WriteAllText($path+'.tmp',$text); [IO.File]::Move($path+'.tmp',$path) }
$timer=New-Object Windows.Forms.Timer; $timer.Interval=200
$timer.Add_Tick({ if(-not $W32::IsWindowEnabled($form.Handle) -and [IO.File]::Exists($Out+'.enable')){ $null=$W32::EnableWindow($form.Handle,$true); Say ($Out+'.enabled') 'true' } })
$dialog=New-Object Windows.Forms.Form
$dialog.Text='@TITLE@ dialog'; $dialog.StartPosition='Manual'; $dialog.Location=New-Object Drawing.Point(600,400); $dialog.Size=New-Object Drawing.Size(300,120)
$shown={ $b=$form.Bounds; Say $Out ([string]$form.Handle+' '+($b.X+($b.Width -shr 1))+' '+($b.Y+($b.Height -shr 1))+' '+[string]$dialog.Handle) }
$dialog.Add_Shown($shown)
$form.Add_Shown({ $form.Activate(); if(-not @ENABLED@){ $null=$W32::EnableWindow($form.Handle,$false) }; $timer.Start(); if(@MODAL@){ $null=$dialog.ShowDialog($form) }else{ & $shown } })
[Windows.Forms.Application]::Run($form)
"""
AT = r"""param([long]$x,[long]$y,[long]$a,[long]$b)
$ErrorActionPreference='Stop'
""" + NATIVE + r"""
$h=$W32::GetAncestor($W32::WindowFromPoint(($y -shl 32) -bor ($x -band 0xffffffffL)),2)
$pr=""; Add-Type -AssemblyName UIAutomationClient,UIAutomationTypes
try{$pr=[Diagnostics.Process]::GetProcessById([Windows.Automation.AutomationElement]::FromHandle($h).Current.ProcessId).ProcessName}catch{}
$is=if([long]$h -eq $a){"first"}elseif([long]$h -eq $b){"second"}else{"other"}
"is=$is process=$pr first_enabled=$($W32::IsWindowEnabled([IntPtr]$a)) second_enabled=$($W32::IsWindowEnabled([IntPtr]$b))"
"""
# the order of the design's activate, read back by root owner
RAISE = r"""param([long]$t,[int]$min)
$ErrorActionPreference='Stop'
""" + NATIVE + r"""
$hw=[IntPtr]$t
function Ro($h){ $W32::GetAncestor([IntPtr]$h,3) }
function Fg{ (Ro ($W32::GetForegroundWindow())) -eq (Ro $hw) }
function Back(){ $s=[Diagnostics.Stopwatch]::StartNew(); do{ if(Fg){return $true}; sleep -m 50 }while($s.ElapsedMilliseconds -lt 1000); $false }
$lock=[uint32]0; $null=$W32::SystemParametersInfo(0x2000,0,[ref]$lock,0)
if($min){ $null=$W32::ShowWindowAsync($hw,6); sleep -m 800 }
$before=Fg; $icon=$W32::IsIconic($hw)
if($icon){ $null=$W32::ShowWindowAsync($hw,9); sleep -m 300 }
$r1=$W32::SetForegroundWindow($W32::GetLastActivePopup($hw)); $ok1=Back
$ok2="not_tried"; $r2="not_tried"
if(-not $ok1){ $null=$W32::ShowWindowAsync($hw,6); sleep -m 300; $null=$W32::ShowWindowAsync($hw,9); sleep -m 300; $r2=$W32::SetForegroundWindow($W32::GetLastActivePopup($hw)); $ok2=Back }
"lock_timeout_ms=$lock in_front_before=$before was_minimized=$icon first_returned=$r1 first_in_front=$ok1 second_returned=$r2 second_in_front=$ok2"
"""


def form(title: str, left: int = 100, top: int = 100, topmost: bool = True, enabled: bool = True, modal: bool = False) -> str:
    out = FORM
    for k, v in (("@TITLE@", title), ("@LEFT@", str(left)), ("@TOP@", str(top)), ("@TOPMOST@", f"${topmost}"),
                 ("@ENABLED@", f"${enabled}"), ("@MODAL@", f"${modal}")):
        out = out.replace(k, v)
    return out


def run_ps(folder: Path, source: str, *args) -> str:
    path = folder / "one.ps1"
    path.write_text(source, encoding="ascii")
    p = powershell(path, *map(str, args))
    text = p.stdout.decode("utf-8", "replace").strip()
    return text.splitlines()[-1] if text else "no output: " + p.stderr.decode("utf-8", "replace")[-300:]


def facts(folder: Path) -> None:
    # (i) first = the disabled owner of a modal dialog (the dialog lies elsewhere), second = the dialog
    host, got = start_window(folder, "owner", form("probe owner", modal=True))
    try:
        hwnd, x, y, dialog = map(int, got.split())
        say("i", "owner of a modal dialog, at its middle", run_ps(folder, AT, x, y, hwnd, dialog))
    finally:
        stop(host)
    # (ii) first = the disabled window on top (another process), second = the enabled window under it
    under, got = start_window(folder, "under", form("probe under"))
    over = None
    try:
        low = int(got.split()[0])
        over, got = start_window(folder, "over", form("probe over", enabled=False))
        high, x, y, _ = map(int, got.split())
        say("ii", "disabled window of another process on top", run_ps(folder, AT, x, y, high, low))
        (folder / "over.ready.enable").write_text("x", encoding="ascii")
        wait_file(folder / "over.ready.enabled", over)
        say("ii", "control: the same window enabled", run_ps(folder, AT, x, y, high, low))
    finally:
        for h in (over, under):
            if h:
                stop(h)
    # (iii) a target behind another program's window that got the last click; the caller is a powershell.exe without a window
    target, got = start_window(folder, "target", form("probe target", topmost=False))
    other = None
    try:
        hwnd = int(got.split()[0])
        other, got = start_window(folder, "other", form("probe other", left=200, top=160, topmost=False))
        front, x, y, _ = map(int, got.split())
        clicker = folder / "click.py"
        clicker.write_text("import ctypes,sys,time\nu=ctypes.windll.user32\nu.SetCursorPos(int(sys.argv[1]),int(sys.argv[2]))\n"
                           "u.mouse_event(2,0,0,0,0)\nu.mouse_event(4,0,0,0,0)\ntime.sleep(0.5)\n", encoding="ascii")
        for n, minimized in enumerate((0, 0, 1, 1)):
            subprocess.run([sys.executable, str(clicker), str(x + 100), str(y + 50)], check=True, timeout=30)
            fg = ctypes.windll.user32.GetForegroundWindow()
            say("iii", {"run": n, "minimize": minimized, "other_in_front": fg == front}, run_ps(folder, RAISE, hwnd, minimized))
    finally:
        for h in (other, target):
            if h:
                stop(h)


def main() -> int:
    failed = []
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        folder = Path(tmp)
        say("sizes", {"A": uia.encoded_length(command("A", window="probe winforms")),
                      "B": uia.encoded_length(command("B", window="probe winforms"))})
        for part in (windows, edge, facts):
            try:
                part(folder)
            except Exception as e:  # the other parts still give their numbers
                say("broken", part.__name__, f"{type(e).__name__}: {e}"[:500])
                failed.append(part.__name__)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
