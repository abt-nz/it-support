# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""The field check of uia/uia.ps1 in Windows PowerShell 5.1 against a real WinForms window, as uia.py sends it and reads it (the CI job
`windows`, see docs/ci.md). It needs an interactive desktop, where it clicks and types: only for a throwaway machine.

Then find and act of the same script against a second, WPF window: each run prints one result line and its process ends with exit code 0,
also an invoke that opens a modal dialog, which answers pending."""
import base64
import ctypes
import json
import os
import subprocess
import sys
import tempfile
import time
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
# the window of find and act: a text box, a button Send and a button Open, which shows a modal dialog with an owner.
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
$window=New-Window 'act check' 40 260
$null=Add-Control $window (New-Object Windows.Controls.TextBox) 'plain'
$send=Add-Control $window (New-Object Windows.Controls.Button) 'send'; $send.Content='Send'
$open=Add-Control $window (New-Object ModalButton) 'open'; $open.Content='Open'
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


def run_ui(folder: Path, op: str, holds, **args) -> None:
    """One run of find or act as uia.py sends and reads it: the process ends by itself, with exit code 0 and one result line, and
    ``holds`` accepts the result."""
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


def run_act_checks(folder: Path, host: subprocess.Popen) -> None:
    run_ui(folder, "find", lambda got: any(e["name"] == "Send" and e["type"] == "Button" for e in got["elements"]))
    run_ui(folder, "act", lambda got: not got.get("pending"), action="invoke", name="Send", control_type="Button")
    run_ui(folder, "act", lambda got: True, action="focus", automation_id="plain", control_type="Edit")
    # last: the dialog stays until the host is killed. read_points waits for the file that the shown dialog writes
    run_ui(folder, "act", lambda got: got.get("pending") is True and read_points(folder / "act.json.dialog", host),
           action="invoke", name="Open", control_type="Button")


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
    with_window(ACT_FORM, "act", lambda folder, _, host: run_act_checks(folder, host))
    print("find and act hold against a real window")


if __name__ == "__main__":
    main()
