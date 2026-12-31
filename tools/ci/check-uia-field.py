# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""The field check of uia/uia.ps1 in Windows PowerShell 5.1 against a real WinForms window, as uia.py sends it and reads it (the CI job
`windows`, see docs/ci.md). It needs an interactive desktop, where it clicks and types: only for a throwaway machine.

The field check also runs against a WPF window whose controls are of the types of containers: only one with a sign that its text can be
edited is taken for a field.

Then find and act of the same script against a second, WPF window: each run prints one result line and its process ends with exit code 0,
also an invoke that opens a modal dialog, which answers pending. A hidden control of that window is counted by find, and listed with
hidden=true or by its name.

Then, against a third, WinForms window and windows of a second process over it: its buttons come as buttons and its own Close stays the only
one; a control under another program's window is said to be covered and is still invoked by name; activate brings the window from behind
another one and out of the taskbar.

Last the window check against a fourth, WinForms window over a window of a second process: which window is at a point (also under a window
of another program, a dialog it owns and an untitled form of its process, and when it is minimised) and in front, also after a wait."""
import base64
import ctypes
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from ctypes import wintypes
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "server" / "src"))

from it_support import uia  # noqa: E402

TEXT = "sample text one"
SHELL = ["powershell.exe", "-NoLogo", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass"]
# a plain, a password and a multiline text box and two buttons; once shown, it writes the screen point of each to $Out. The second button
# opens a modal dialog with an owner (the form) and a text box, whose point goes to $Out.dialog
FORM = r"""param([string]$Out)
$ErrorActionPreference='Stop'
Add-Type -AssemblyName System.Windows.Forms,System.Drawing
$form=New-Object Windows.Forms.Form
$form.Text='field check'; $form.StartPosition='Manual'; $form.TopMost=$true
$form.Location=New-Object Drawing.Point(40,40); $form.ClientSize=New-Object Drawing.Size(420,300)
function New-Control($type,$y){ $c=New-Object "Windows.Forms.$type"; $c.Location=New-Object Drawing.Point(20,$y); $c.Width=300; $form.Controls.Add($c); $c }
$plain=New-Control 'TextBox' 20
$secret=New-Control 'TextBox' 70; $secret.UseSystemPasswordChar=$true
$multi=New-Control 'TextBox' 120; $multi.Multiline=$true; $multi.Height=60
$button=New-Control 'Button' 210; $button.Text='Send'
$open=New-Control 'Button' 250; $open.Text='Open'
$dialog=New-Object Windows.Forms.Form
$dialog.Text='field check dialog'; $dialog.StartPosition='Manual'
$dialog.Location=New-Object Drawing.Point(120,120); $dialog.ClientSize=New-Object Drawing.Size(340,80)
$inner=New-Object Windows.Forms.TextBox; $inner.Location=New-Object Drawing.Point(20,20); $inner.Width=300; $dialog.Controls.Add($inner)
$dialog.Add_Shown({
  $p=$inner.PointToScreen((New-Object Drawing.Point([int]($inner.Width/2),[int]($inner.Height/2))))
  [IO.File]::WriteAllText($Out+'.dialog.tmp',(ConvertTo-Json -InputObject @($p.X,$p.Y) -Compress))
  [IO.File]::Move($Out+'.dialog.tmp',$Out+'.dialog')
})
$open.Add_Click({ $null=$dialog.ShowDialog($form) })
$form.Add_Shown({
  $form.Activate()
  $at=@{}
  foreach($n in 'plain','secret','multi','button','open'){
    $c=Get-Variable -Name $n -ValueOnly
    $p=$c.PointToScreen((New-Object Drawing.Point([int]($c.Width/2),[int]($c.Height/2))))
    $at[$n]=@($p.X,$p.Y)
  }
  [IO.File]::WriteAllText($Out+'.tmp',(ConvertTo-Json -InputObject $at -Compress)); [IO.File]::Move($Out+'.tmp',$Out)
})
[Windows.Forms.Application]::Run($form)
"""
# a second window of the field check: a rich text box, a read-only one and a focusable control with a text block only. Their types
# (Document, Custom) are those of containers too, so they are taken only with a sign that the text can be edited. WPF: the Text pattern and
# its read-only flag come from providers of its own, and Windows PowerShell 5.1 reads them, which the fake UI Automation cannot show
RICH_FORM = r"""param([string]$Out)
$ErrorActionPreference='Stop'
Add-Type -AssemblyName PresentationFramework,PresentationCore,WindowsBase,System.Xaml
$window=New-Object Windows.Window
$window.Title='rich check'; $window.WindowStartupLocation='Manual'; $window.Topmost=$true
$window.Left=40; $window.Top=40; $window.Width=360; $window.Height=320
$window.Content=New-Object Windows.Controls.StackPanel
function Add-Control($c){ $c.Height=60; $c.Margin='10'; $null=$window.Content.Children.Add($c); $c }
$rich=Add-Control (New-Object Windows.Controls.RichTextBox)
$locked=Add-Control (New-Object Windows.Controls.RichTextBox); $locked.IsReadOnly=$true
$card=Add-Control (New-Object Windows.Controls.UserControl); $card.Focusable=$true; $card.Background=[Windows.Media.Brushes]::LightGray
$block=New-Object Windows.Controls.TextBlock; $block.Text='a plain block of text'; $card.Content=$block
$card.Add_MouseLeftButtonDown({ $null=$this.Focus() })
$window.Add_ContentRendered({
  $null=$window.Activate()
  $at=@{}
  foreach($n in 'rich','locked','card'){
    $c=Get-Variable -Name $n -ValueOnly
    $p=$c.PointToScreen((New-Object Windows.Point(($c.ActualWidth/2),($c.ActualHeight/2))))
    $at[$n]=@([int]$p.X,[int]$p.Y)
  }
  [IO.File]::WriteAllText($Out+'.tmp',(ConvertTo-Json -InputObject $at -Compress)); [IO.File]::Move($Out+'.tmp',$Out)
})
$null=$window.ShowDialog()
"""
# the window of find and act: a text box, a button Send, a button Open, which shows a modal dialog with an owner, and a button Away, which
# tells UI Automation that it is offscreen (as a scrolled away control does, without depending on a layout).
# WPF: its controls have UI Automation providers of their own, so what is checked here does not depend on the client-side ones. Open has its
# own peer because WPF's Invoke only posts the click and returns, so it would never be pending
ACT_FORM = r"""param([string]$Out)
$ErrorActionPreference='Stop'
Add-Type -AssemblyName PresentationFramework,PresentationCore,WindowsBase,System.Xaml,UIAutomationProvider,UIAutomationTypes
$refs=[Windows.Window],[Windows.UIElement],[Windows.DependencyObject],[Windows.Markup.IQueryAmbient],
  [Windows.Automation.Provider.IInvokeProvider],[Windows.Automation.AutomationIdentifier] | ForEach-Object { $_.Assembly.Location }
Add-Type -ReferencedAssemblies $refs -TypeDefinition @'
using System.Windows.Automation.Peers;
using System.Windows.Automation.Provider;
using System.Windows.Controls;
public class ModalButton : Button {
  public System.Action Run;
  protected override AutomationPeer OnCreateAutomationPeer() { return new ModalPeer(this); }
}
public class ModalPeer : ButtonAutomationPeer, IInvokeProvider {
  public ModalPeer(ModalButton owner) : base(owner) {}
  void IInvokeProvider.Invoke() { ((ModalButton)Owner).Run(); }
}
'@
function New-Window($title,$left,$height){
  $w=New-Object Windows.Window
  $w.Title=$title; $w.WindowStartupLocation='Manual'; $w.Left=$left; $w.Top=$left; $w.Width=360; $w.Height=$height; $w.Topmost=$true
  $w.Content=New-Object Windows.Controls.StackPanel
  $w
}
function Add-Control($w,$c,$name){ $c.Name=$name; $c.Margin='10'; $null=$w.Content.Children.Add($c); $c }
$window=New-Window 'act check' 40 300
$null=Add-Control $window (New-Object Windows.Controls.TextBox) 'plain'
$send=Add-Control $window (New-Object Windows.Controls.Button) 'send'; $send.Content='Send'
$open=Add-Control $window (New-Object ModalButton) 'open'; $open.Content='Open'
$away=Add-Control $window (New-Object Windows.Controls.Button) 'away'; $away.Content='Away'
[Windows.Automation.AutomationProperties]::SetIsOffscreenBehavior($away,'Offscreen')
$dialog=New-Window 'act check dialog' 120 120
$null=Add-Control $dialog (New-Object Windows.Controls.TextBox) 'inner'
$dialog.Add_ContentRendered({ [IO.File]::WriteAllText($Out+'.dialog.tmp','true'); [IO.File]::Move($Out+'.dialog.tmp',$Out+'.dialog') })
$open.Run=[Action]{ $dialog.Owner=$window; $null=$dialog.ShowDialog() }
$window.Add_ContentRendered({
  $null=$window.Activate()
  [IO.File]::WriteAllText($Out+'.tmp','true'); [IO.File]::Move($Out+'.tmp',$Out)
})
$null=$window.ShowDialog()
"""


# the window of the covered and activate checks: not topmost, so that another window can lie over it. A click on a button writes
# $Out.<name of the button>; once shown, the form writes the screen point of Send to $Out
UI_FORM = r"""param([string]$Out)
$ErrorActionPreference='Stop'
Add-Type -AssemblyName System.Windows.Forms,System.Drawing
$form=New-Object Windows.Forms.Form
$form.Text='ui check'; $form.StartPosition='Manual'
$form.Location=New-Object Drawing.Point(40,40); $form.ClientSize=New-Object Drawing.Size(360,200)
function New-Button($name,$text,$y){
  $b=New-Object Windows.Forms.Button; $b.Name=$name; $b.Text=$text
  $b.Location=New-Object Drawing.Point(20,$y); $b.Width=100; $form.Controls.Add($b)
  $b.Add_Click({ [IO.File]::WriteAllText($Out+'.'+$this.Name,'true') })
  $b
}
$send=New-Button 'send' 'Send' 20
$null=New-Button 'close' 'Close' 150
$form.Add_Shown({
  # above the windows the machine already has; not topmost in the end
  $form.TopMost=$true; $form.TopMost=$false
  $form.Activate()
  $p=$send.PointToScreen((New-Object Drawing.Point([int]($send.Width/2),[int]($send.Height/2))))
  [IO.File]::WriteAllText($Out+'.tmp',(ConvertTo-Json -InputObject @{send=@($p.X,$p.Y)} -Compress)); [IO.File]::Move($Out+'.tmp',$Out)
})
[Windows.Forms.Application]::Run($form)
"""
# a window of another process without a frame. Shown, it is raised above the other windows (also without the foreground), and stays
# topmost or not
OVER_FORM = r"""param([string]$Out)
$ErrorActionPreference='Stop'
Add-Type -AssemblyName System.Windows.Forms,System.Drawing
$form=New-Object Windows.Forms.Form
$form.Text='TITLE'; $form.StartPosition='Manual'; $form.FormBorderStyle='None'
$form.Location=New-Object Drawing.Point(LEFT,TOP); $form.Size=New-Object Drawing.Size(WIDTH,HEIGHT)
$form.Add_Shown({
  $form.TopMost=$true; $form.TopMost=$TOPMOST
  [IO.File]::WriteAllText($Out+'.tmp','true'); [IO.File]::Move($Out+'.tmp',$Out)
})
[Windows.Forms.Application]::Run($form)
"""


# the window of the window check: a button Middle, whose screen point goes to $Out, and at its left edge, which the window behind it
# leaves free, two buttons that show and hide what lies over Middle: a dialog the form owns, and a form without a frame, a title and an owner
TOP_FORM = r"""param([string]$Out)
$ErrorActionPreference='Stop'
Add-Type -AssemblyName System.Windows.Forms,System.Drawing
$form=New-Object Windows.Forms.Form
$form.Text='window check'; $form.StartPosition='Manual'
$form.Location=New-Object Drawing.Point(40,40); $form.ClientSize=New-Object Drawing.Size(420,300)
function New-Button($text,$x,$y){
  $b=New-Object Windows.Forms.Button; $b.Text=$text; $b.Location=New-Object Drawing.Point($x,$y); $b.Width=100; $form.Controls.Add($b); $b
}
$middle=New-Button 'Middle' 240 100
$dialogButton=New-Button 'Dialog' 10 40
$popupButton=New-Button 'Popup' 10 90
function New-Over($title,$border){
  $f=New-Object Windows.Forms.Form
  $f.Text=$title; $f.StartPosition='Manual'; $f.FormBorderStyle=$border; $f.ShowInTaskbar=$false
  $p=$middle.PointToScreen((New-Object Drawing.Point([int]($middle.Width/2),[int]($middle.Height/2))))
  $f.Size=New-Object Drawing.Size(160,100); $f.Location=New-Object Drawing.Point(($p.X-80),($p.Y-50))
  $f
}
$script:dialog=$null; $script:popup=$null
$dialogButton.Add_Click({
  if($script:dialog){ $script:dialog.Close(); $script:dialog=$null; return }
  $script:dialog=New-Over 'detail box' 'FixedDialog'
  $script:dialog.Add_Shown({ [IO.File]::WriteAllText($Out+'.dialog.tmp','true'); [IO.File]::Move($Out+'.dialog.tmp',$Out+'.dialog') })
  $script:dialog.Show($form)
})
$popupButton.Add_Click({
  if($script:popup){ $script:popup.Close(); $script:popup=$null; return }
  $script:popup=New-Over '' 'None'
  $script:popup.TopMost=$true
  $script:popup.Add_Shown({ [IO.File]::WriteAllText($Out+'.popup.tmp','true'); [IO.File]::Move($Out+'.popup.tmp',$Out+'.popup') })
  $script:popup.Show()
})
$form.Add_Shown({
  # above the windows the machine already has; not topmost in the end
  $form.TopMost=$true; $form.TopMost=$false
  $form.Activate()
  $at=@{}
  foreach($n in 'middle','dialogButton','popupButton'){
    $c=Get-Variable -Name $n -ValueOnly
    $p=$c.PointToScreen((New-Object Drawing.Point([int]($c.Width/2),[int]($c.Height/2))))
    $at[$n]=@($p.X,$p.Y)
  }
  [IO.File]::WriteAllText($Out+'.tmp',(ConvertTo-Json -InputObject $at -Compress)); [IO.File]::Move($Out+'.tmp',$Out)
})
[Windows.Forms.Application]::Run($form)
"""


def over_form(title: str, left: int, top: int, width: int, height: int, topmost: bool) -> str:
    source = OVER_FORM.replace("$TOPMOST", "$true" if topmost else "$false")  # before TOP, which it holds
    for word, value in (("TITLE", title), ("LEFT", left), ("TOP", top), ("WIDTH", width), ("HEIGHT", height)):
        source = source.replace(word, str(value))
    return source


def click(point) -> None:
    user32 = ctypes.windll.user32
    user32.SetCursorPos(*point)
    user32.mouse_event(0x0002, 0, 0, 0, 0)  # left button down, up
    user32.mouse_event(0x0004, 0, 0, 0, 0)
    time.sleep(0.5)


def type_text(text: str) -> None:
    """Lower-case letters and spaces, as keys."""
    user32 = ctypes.windll.user32
    for ch in text:
        key = 0x20 if ch == " " else ord(ch.upper())
        user32.keybd_event(key, 0, 0, 0)
        user32.keybd_event(key, 0, 0x0002, 0)
        time.sleep(0.02)
    time.sleep(0.3)


def check(folder: Path, when: str, args: dict) -> tuple[str, str]:
    path = folder / "check.ps1"
    path.write_text(uia.check_command(when, args), encoding="ascii")
    p = subprocess.run([*SHELL, "-File", str(path)], capture_output=True, timeout=90, stdin=subprocess.DEVNULL,
                       creationflags=subprocess.CREATE_NO_WINDOW)
    out, errors = p.stdout.decode("utf-8", "replace"), p.stderr.decode("utf-8", "replace")
    got = uia.parse_check(out, errors, when)
    print(f"{when}: {got[0]}", flush=True)
    assert "sample" not in out, "the script printed the value of a field"
    if got[0] == "failed":
        print(out[-2000:], errors[-2000:], sep="\n", flush=True)
    return got


def before(folder: Path, point, **more) -> tuple[str, str]:
    click(point)
    width = ctypes.windll.user32.GetSystemMetrics(78)  # of the virtual screen
    return check(folder, "before", {"x": point[0], "y": point[1], "vw": width, "wait": 2.0, **more})


def after(folder: Path, ident: str, text: str) -> str:
    salt = os.urandom(16)
    return check(folder, "after", {"id": ident, "salt": base64.b64encode(salt).decode("ascii"), "rounds": uia.CHECK_ROUNDS,
                                   "hash": uia.slow_hash(text, salt, uia.CHECK_ROUNDS), "spaces": uia.CHECK_SPACES, "wait": 2.5})[0]


def expect(got: str, want: str, what: str) -> None:
    assert got == want, f"{what}: {got}, expected {want}"


def read_points(path: Path, host: subprocess.Popen):
    """What a window of the form wrote once it was shown."""
    end = time.monotonic() + 60
    while not path.exists():
        assert host.poll() is None and time.monotonic() < end, f"{path.name}: the window did not come up"
        time.sleep(0.2)
    time.sleep(1.0)
    return json.loads(path.read_text(encoding="utf-8-sig"))


def run_checks(folder: Path, at: dict, host: subprocess.Popen) -> None:
    for _ in range(3):  # the first click may only bring the window to the front
        code, plain = before(folder, at["plain"])
        if code == "field":
            break
    expect(code, "field", "the text box")
    type_text(TEXT)
    expect(after(folder, plain, TEXT), "yes", "the text box holds the text")
    expect(after(folder, plain, "sample text two"), "no", "the text box holds another text")

    code, secret = before(folder, at["secret"])
    expect(code, "password", "the password box")
    type_text(TEXT)
    expect(after(folder, secret, TEXT), "password", "the password box after typing")
    expect(after(folder, plain, TEXT), "changed", "another box than before")

    code, multi = before(folder, at["multi"])
    expect(code, "field", "the multiline box")
    type_text(TEXT)
    expect(after(folder, multi, TEXT), "no_value", "the multiline box")

    expect(before(folder, at["plain"], name="no such label")[0], "wrong_field", "a box with another name")
    expect(before(folder, at["button"])[0], "elsewhere", "the button")
    expect(after(folder, plain, TEXT), "elsewhere", "the button after typing")

    click(at["open"])  # UI Automation shows the dialog as a child of the form, the foreground window is the dialog
    code, inner = before(folder, read_points(folder / "points.json.dialog", host))
    expect(code, "field", "the text box of a dialog with an owner")
    type_text(TEXT)
    expect(after(folder, inner, TEXT), "yes", "the text box of the dialog holds the text")


def run_rich_checks(folder: Path, at: dict, host: subprocess.Popen) -> None:
    for _ in range(3):  # the first click may only bring the window to the front
        code, rich = before(folder, at["rich"])
        if code == "field":
            break
    expect(code, "field", "the rich text box")
    type_text(TEXT)
    expect(after(folder, rich, TEXT), "no_value", "the rich text box")
    expect(before(folder, at["locked"])[0], "not_a_text_field", "the read-only rich text box")
    expect(before(folder, at["card"])[0], "not_a_text_field", "a focusable control with text only")
    expect(after(folder, rich, TEXT), "changed", "that control after typing into the rich text box")


def run_ui(folder: Path, op: str, holds, **args) -> dict:
    """One run of find or act as uia.py sends and reads it: the process ends by itself, with exit code 0 and one result line, and
    ``holds`` accepts the result, which is returned."""
    path = folder / "ui.ps1"
    path.write_text(uia.build_command(op, {"window": "act check", "limit": 100, "timeout_s": 20, **args}), encoding="ascii")
    out = errors = b""
    try:
        try:  # generous: this is for a process that does not end, not a measure of its speed
            p = subprocess.run([*SHELL, "-File", str(path)], capture_output=True, timeout=60, stdin=subprocess.DEVNULL,
                               creationflags=subprocess.CREATE_NO_WINDOW)
        except subprocess.TimeoutExpired as e:
            out, errors = e.stdout or b"", e.stderr or b""
            raise AssertionError(f"{op}: the process did not end") from None
        out, errors = p.stdout, p.stderr
        text = out.decode("utf-8", "replace")
        assert p.returncode == 0, f"{op}: exit code {p.returncode}"
        assert text.count(uia.MARKER) == 1, f"{op}: {text.count(uia.MARKER)} result lines, expected 1"
        got = uia.parse_output(text)
        assert got.get("ok") is True and holds(got), f"{op} {args}: not the expected result"
    except (AssertionError, uia.UiaError):
        print(out.decode("utf-8", "replace")[-2000:], errors.decode("utf-8", "replace")[-2000:], sep="\n", flush=True)
        raise
    print(f"{op} {args}: ok", flush=True)
    return got


def run_hidden_checks(folder: Path) -> None:
    def find(**args) -> dict:
        return run_ui(folder, "find", lambda got: True, **args)

    shown, every = find(control_type="Button"), find(control_type="Button", hidden=True)
    assert "Away" not in [e["name"] for e in shown["elements"]], "a hidden control is listed"
    assert control(every, "Away")["offscreen"] is True and control(every, "Send")["offscreen"] is False
    hidden = sum(e["offscreen"] for e in every["elements"])
    assert (shown["hidden"], every["hidden"]) == (hidden, 0), f"hidden: {shown['hidden']}, {every['hidden']}, expected {hidden}, 0"
    named = find(name="Away", control_type="Button")
    assert control(named, "Away")["offscreen"] is True and named["hidden"] == 0, "a name does not list a hidden control"


def run_act_checks(folder: Path, host: subprocess.Popen) -> None:
    run_ui(folder, "find", lambda got: any(e["name"] == "Send" and e["type"] == "Button" for e in got["elements"]))
    run_hidden_checks(folder)
    run_ui(folder, "act", lambda got: not got.get("pending"), action="invoke", name="Send", control_type="Button")
    run_ui(folder, "act", lambda got: True, action="focus", automation_id="plain", control_type="Edit")
    # last: the dialog stays until the host is killed. read_points waits for the file that the shown dialog writes
    run_ui(folder, "act", lambda got: got.get("pending") is True and read_points(folder / "act.json.dialog", host),
           action="invoke", name="Open", control_type="Button")


def wait_for(holds, what: str) -> None:
    end = time.monotonic() + 30
    while not holds():
        assert time.monotonic() < end, what
        time.sleep(0.2)


def handle(title: str) -> int:
    find = ctypes.windll.user32.FindWindowW
    find.restype = ctypes.c_void_p
    got = find(None, title)
    assert got, f"no window {title}"
    return got


def in_front(title: str) -> bool:
    front = ctypes.windll.user32.GetForegroundWindow
    front.restype = ctypes.c_void_p
    return front() == handle(title)


def control(got: dict, name: str) -> dict:
    (found,) = [e for e in got["elements"] if e["name"] == name]
    return found


def covered(got: dict, part: dict) -> bool:
    """What the relay would say as `covered` (mcp_tools): the script's word, taken from a per-monitor aware script and only about the
    very point that would be the click."""
    at = uia.to_monitor(part["rect"], [{"i": 0, **got["desktop"]}])
    assert got["dpi"] == "per_monitor_v2" and at and at["middle"], f"{part.get('name')}: no word about the click point can be taken"
    assert isinstance(part.get("cv"), bool), f"{part.get('name')}: not said whether it is covered"
    return part["cv"]


def run_window_checks(folder: Path, at: dict, host: subprocess.Popen) -> None:
    def find(**args) -> dict:
        return run_ui(folder, "find", lambda got: True, window="ui check", **args)

    def act(holds, **args) -> dict:
        return run_ui(folder, "act", holds, window="ui check", **args)

    def invoke(name: str, mark: str) -> None:
        act(lambda got: not got.get("pending"), action="invoke", name=name)  # by name alone: one control has it
        wait_for((folder / f"ui.json.{mark}").exists, f"{name}: the button was not pressed")

    # WinForms controls are buttons, named by the control's name; the only Close is the program's own, not one of a title bar
    buttons = find(control_type="Button")
    for name, ident in (("Send", "send"), ("Close", "close")):
        assert control(buttons, name)["automation_id"] == ident, f"{name}: not the button of the program"

    # a topmost window of another process over Send, and over nothing else of the window
    x, y = at["send"]

    def under_a_cover(_folder, _points, cover: subprocess.Popen) -> None:
        got = find(control_type="Button")
        assert covered(got, control(got, "Send")), "the covered button is not said to be covered"
        assert not covered(got, control(got, "Close")) and not covered(got, got["window"]), "covered where nothing lies over it"
        over = [(w["pid"], w["process"], w["title"]) for w in got["over"].values() if w]
        assert over == [(cover.pid, "powershell", "cover check")], f"the covering window: {over}"
        assert got["over"][control(got, "Send")["by"]]["pid"] == cover.pid, "the covered button does not point at the covering window"
        invoke("Send", "send")

    with_window(over_form("cover check", x - 80, y - 25, 160, 50, True), "cover", under_a_cover)
    invoke("Close", "close")

    def behind(_folder, _points, _host) -> None:
        click((270, 195))  # the middle of the window in front
        wait_for(lambda: in_front("front check"), "the other window did not come to the front")
        got = find(control_type="Button")
        assert got["window"]["foreground"] is False and covered(got, control(got, "Send")), "a window behind another one"
        got = act(lambda got: got.get("how") in ("raised", "minimized_and_restored"), action="activate")
        assert got["window"]["foreground"] is True and in_front("ui check"), "activate did not bring the window to the front"
        got = find(control_type="Button")
        assert got["window"]["foreground"] is True and not covered(got, control(got, "Send")), "in front, and still said to be behind"

    with_window(over_form("front check", 20, 20, 500, 350, False), "front", behind)

    user32, main_window = ctypes.windll.user32, ctypes.c_void_p(handle("ui check"))
    user32.ShowWindow(main_window, 6)  # SW_MINIMIZE
    wait_for(lambda: user32.IsIconic(main_window), "the window was not minimized")
    got = act(lambda got: got.get("how") in ("restored", "minimized_and_restored"), action="activate")
    assert got["window"]["foreground"] is True and got["window"]["state"] != "minimized", "activate of a minimized window"
    assert not user32.IsIconic(main_window) and in_front("ui check"), "the window is not back"


def window_run(folder: Path, when: str, title: str, **args) -> tuple[str, str, str]:
    """One run of the window check as uia.py sends and reads it."""
    path = folder / "window.ps1"
    path.write_text(uia.window_command({"when": when, "window": title, "own": "it-support", **args}), encoding="ascii")
    p = subprocess.run([*SHELL, "-File", str(path)], capture_output=True, timeout=90, stdin=subprocess.DEVNULL,
                       creationflags=subprocess.CREATE_NO_WINDOW)
    out, errors = p.stdout.decode("utf-8", "replace"), p.stderr.decode("utf-8", "replace")
    got = uia.parse_window(out, errors)
    print(f"window {when} {title!r}: {got}", flush=True)
    if p.returncode != 0 or out.count(uia.MARKER) != 1 or got[0] == "failed":
        print(out[-2000:], errors[-2000:], sep="\n", flush=True)
    assert p.returncode == 0 and out.count(uia.MARKER) == 1, f"window: exit code {p.returncode}"
    return got


def top_at(point) -> int:
    """The top window at a screen point."""
    user32 = ctypes.windll.user32
    user32.WindowFromPoint.argtypes, user32.WindowFromPoint.restype = [wintypes.POINT], ctypes.c_void_p
    user32.GetAncestor.argtypes, user32.GetAncestor.restype = [ctypes.c_void_p, ctypes.c_uint], ctypes.c_void_p
    return user32.GetAncestor(user32.WindowFromPoint(wintypes.POINT(*point)), 2)


def run_top_checks(folder: Path, at: dict, host: subprocess.Popen) -> None:
    x, y = at["middle"]
    behind_at, form_at = (640, 400), (60, 300)  # a point of the window behind only, and one of the form only

    def point(title: str) -> tuple[str, str, str]:
        return window_run(folder, "point", title, x=x, y=y)

    def front(title: str, wait: float = 0.0) -> tuple[str, str, str]:
        return window_run(folder, "front", title, wait=wait)

    def bring(where, title: str) -> None:
        click(where)
        wait_for(lambda: in_front(title), f"{title} did not come to the front")

    bring(form_at, "window check")
    main_window = handle("window check")
    expect(point("Window Check")[0], "yes", "a point on the form")
    assert point("no such title") == ("no", "powershell", "window check"), "another title at a point of the form"

    def under_a_cover(_folder, _points, _cover) -> None:
        got = point("window check")
        assert got == ("no", "powershell", "cover window"), f"a window of another process over the point: {got}"

    with_window(over_form("cover window", x - 80, y - 25, 160, 50, True), "cover", under_a_cover)

    for button, mark in (("dialogButton", "dialog"), ("popupButton", "popup")):
        click(at[button])
        read_points(folder / f"points.json.{mark}", host)
        assert top_at((x, y)) != main_window, f"the {mark} is not over the point"
        expect(point("window check")[0], "yes", f"the {mark} of the form over the point")
        click(at[button])
        wait_for(lambda: top_at((x, y)) == main_window, f"the {mark} did not close")

    bring(form_at, "window check")
    expect(front("window check")[0], "yes", "the form in front")
    assert front("behind check") == ("no", "powershell", "window check"), "the form in front, another title asked"
    bring(behind_at, "behind check")
    assert front("window check") == ("no", "powershell", "behind check"), "another window in front"
    expect(front("behind check")[0], "yes", "that window in front")

    later = threading.Timer(4.0, click, (form_at,))
    later.start()
    try:
        got = front("window check", wait=30.0)
    finally:
        later.join()
    expect(got[0], "yes", "the form that comes to the front during the wait")

    user32 = ctypes.windll.user32
    user32.ShowWindow(ctypes.c_void_p(main_window), 6)  # SW_MINIMIZE
    wait_for(lambda: user32.IsIconic(ctypes.c_void_p(main_window)), "the window was not minimized")
    time.sleep(1.0)
    assert point("window check") == ("no", "powershell", "behind check"), "a minimised window at its former point"


def with_window(source: str, name: str, run) -> None:
    """The form of ``source`` in a process and a folder of its own; ``run`` gets the folder, what the form wrote and the process."""
    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp)
        form, points = folder / "form.ps1", folder / f"{name}.json"
        form.write_text(source, encoding="ascii")
        host = subprocess.Popen([*SHELL, "-STA", "-File", str(form), str(points)], stdin=subprocess.DEVNULL,
                                creationflags=subprocess.CREATE_NO_WINDOW)
        try:
            run(folder, read_points(points, host), host)
        finally:
            host.kill()
            host.wait()


def main() -> None:
    with_window(FORM, "points", run_checks)
    print("the field check holds against a real window")
    with_window(RICH_FORM, "rich", run_rich_checks)
    print("only a control with a sign that its text can be edited is taken for a field")
    with_window(ACT_FORM, "act", lambda folder, _, host: run_act_checks(folder, host))
    print("find and act hold against a real window")
    with_window(UI_FORM, "ui", run_window_checks)
    print("covered and activate hold against real windows")

    def over_another(*_behind) -> None:  # the window behind is there first, so the form comes above it
        with_window(TOP_FORM, "points", run_top_checks)

    with_window(over_form("behind check", 200, 40, 500, 420, False), "behind", over_another)
    print("the window check holds against real windows")


if __name__ == "__main__":
    main()
