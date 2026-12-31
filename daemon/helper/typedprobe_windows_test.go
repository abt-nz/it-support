// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build windows

package helper

// Temporary probe (card led_459bfc945f8b), never merged: the live steps of a wrong character in typed text, replayed through the helper's
// own input path (dispatch, resolve, desktop worker, SendInput) against a WinForms text box in a fresh powershell.exe.

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"slices"
	"strconv"
	"strings"
	"syscall"
	"testing"
	"time"
	"unicode/utf16"
	"unsafe"

	"github.com/abt-nz/it-support/daemon/core/ops"
	"golang.org/x/sys/windows"
)

const (
	tpText = "typed-marker-42"
	tpAZ   = "abcdefghijklmnopqrstuvwxyz"
	tpForm = `Add-Type -AssemblyName System.Windows.Forms; $f=New-Object Windows.Forms.Form; $f.StartPosition='Manual'; $f.Location='600,200'; $f.Size='520,240'; $f.TopMost=$true; $b=New-Object Windows.Forms.TextBox; $b.Location='20,40'; $b.Size='460,30'; $f.Controls.Add($b); $t=New-Object Windows.Forms.Timer; $t.Interval=20000; $t.Add_Tick({ [Console]::Out.WriteLine('text='+$b.Text); $f.Close() }); $t.Start(); [void]$f.ShowDialog()`
	tpHook = `$f.Controls.Add($b); `
)

var (
	tpUser32           = windows.NewLazySystemDLL("user32.dll")
	tpKernel32         = windows.NewLazySystemDLL("kernel32.dll")
	tpEnumWindows      = tpUser32.NewProc("EnumWindows")
	tpEnumChildren     = tpUser32.NewProc("EnumChildWindows")
	tpClassName        = tpUser32.NewProc("GetClassNameW")
	tpVisible          = tpUser32.NewProc("IsWindowVisible")
	tpWindowRect       = tpUser32.NewProc("GetWindowRect")
	tpThreadPid        = tpUser32.NewProc("GetWindowThreadProcessId")
	tpForeground       = tpUser32.NewProc("GetForegroundWindow")
	tpGUIThread        = tpUser32.NewProc("GetGUIThreadInfo")
	tpMetrics          = tpUser32.NewProc("GetSystemMetrics")
	tpLayout           = tpUser32.NewProc("GetKeyboardLayout")
	tpLayoutList       = tpUser32.NewProc("GetKeyboardLayoutList")
	tpLoadLayout       = tpUser32.NewProc("LoadKeyboardLayoutW")
	tpMapKey           = tpUser32.NewProc("MapVirtualKeyExW")
	tpToUnicode        = tpUser32.NewProc("ToUnicodeEx")
	tpCounter          = tpKernel32.NewProc("QueryPerformanceCounter")
	tpFrequency        = tpKernel32.NewProc("QueryPerformanceFrequency")
	tpFoundTop         uintptr
	tpFoundEdit        uintptr
	tpCurrentTop       uintptr
	tpChildCallback    = syscall.NewCallback(tpChild)
	tpTopLevelCallback = syscall.NewCallback(tpTop)
)

func tpClass(h uintptr) string {
	var b [256]uint16
	n, _, _ := tpClassName.Call(h, uintptr(unsafe.Pointer(&b[0])), 256)
	return windows.UTF16ToString(b[:n])
}

func tpChild(h, _ uintptr) uintptr {
	if strings.Contains(tpClass(h), ".EDIT.") {
		tpFoundTop, tpFoundEdit = tpCurrentTop, h
		return 0
	}
	return 1
}

func tpTop(h, _ uintptr) uintptr {
	if v, _, _ := tpVisible.Call(h); v != 0 && strings.HasPrefix(tpClass(h), "WindowsForms10.Window") {
		tpCurrentTop = h
		tpEnumChildren.Call(h, tpChildCallback, 0)
	}
	if tpFoundEdit != 0 {
		return 0
	}
	return 1
}

func tpFindForm() (top, edit uintptr) {
	tpFoundTop, tpFoundEdit = 0, 0
	tpEnumWindows.Call(tpTopLevelCallback, 0)
	return tpFoundTop, tpFoundEdit
}

func tpNow() int64 {
	var v int64
	tpCounter.Call(uintptr(unsafe.Pointer(&v)))
	return v
}

type tpGUI struct {
	Size, Flags                                        uint32
	Active, Focus, Capture, MenuOwner, MoveSize, Caret uintptr
	Rect                                               [4]int32
}

// tpState is the form's keyboard layout and whether the box has the keyboard focus of the foreground window.
func tpState(top, edit uintptr) (layout string, focused bool) {
	tid, _, _ := tpThreadPid.Call(top, 0)
	hkl, _, _ := tpLayout.Call(tid)
	gui := tpGUI{}
	gui.Size = uint32(unsafe.Sizeof(gui))
	ok, _, _ := tpGUIThread.Call(tid, uintptr(unsafe.Pointer(&gui)))
	fg, _, _ := tpForeground.Call()
	return fmt.Sprintf("%08x", uint32(hkl)), ok != 0 && gui.Focus == edit && fg == top
}

type tpCell struct {
	name           string
	check, corrupt bool
	sends, second  string // the first text as sent, the second text ("" none)
	expect         string // the first text as it should be
}

type tpEvent struct {
	Layer string `json:"l"`
	T     int64  `json:"t"`
	Msg   int    `json:"m"`
	A     int64  `json:"a"`
	B     int64  `json:"b"`
	Extra string `json:"x,omitempty"`
}

type tpRun struct {
	Rec      string            `json:"rec"`
	Cell     string            `json:"cell"`
	N        int               `json:"n"`
	Invalid  string            `json:"invalid,omitempty"`
	Want1    string            `json:"want1"`
	Got1     string            `json:"got1"`
	Want2    string            `json:"want2,omitempty"`
	Got2     string            `json:"got2,omitempty"`
	OK1      bool              `json:"ok1"`
	OK2      bool              `json:"ok2"`
	Before   string            `json:"check_before,omitempty"`
	After    string            `json:"check_after,omitempty"`
	Layout   string            `json:"layout"`
	Layers   map[string]string `json:"layers,omitempty"`
	FirstBad string            `json:"first_bad,omitempty"`
	Events   []tpEvent         `json:"events,omitempty"`
}

func tpUnits(s string) []int64 {
	var r []int64
	for _, u := range utf16.Encode([]rune(s)) {
		r = append(r, int64(u))
	}
	return r
}

// tpDiff is "ok" or where a recorded sequence first leaves the sent one.
func tpDiff(want, got []int64) string {
	for i := range max(len(want), len(got)) {
		if i >= len(want) || i >= len(got) || want[i] != got[i] {
			at := func(s []int64) string {
				if i < len(s) {
					return fmt.Sprintf("%#x", s[i])
				}
				return "end"
			}
			return fmt.Sprintf("diff at %d: sent %s got %s (lengths %d/%d)", i, at(want), at(got), len(want), len(got))
		}
	}
	return "ok"
}

func tpRead(path string) ([]tpEvent, error) {
	raw, err := os.ReadFile(path)
	if err != nil {
		return nil, err
	}
	var r []tpEvent
	ended := false
	for _, line := range strings.Split(strings.ReplaceAll(string(raw), "\r", ""), "\n") {
		p := strings.SplitN(line, "\t", 6)
		if len(p) != 6 {
			continue
		}
		if p[0] == "END" {
			ended = true
			continue
		}
		num := func(s string) int64 { v, _ := strconv.ParseInt(s, 10, 64); return v }
		r = append(r, tpEvent{Layer: p[0], T: num(p[1]), Msg: int(num(p[2])), A: num(p[3]), B: num(p[4]), Extra: p[5]})
	}
	if !ended {
		return r, fmt.Errorf("no end mark")
	}
	return r, nil
}

type tpProbe struct {
	t       *testing.T
	r       *runner
	rec     string
	recDir  string
	out     string
	monitor Monitor
}

func (p *tpProbe) input(evs ...InputEvent) {
	raw, err := json.Marshal(InputMsg{T: "input", Ev: evs})
	if err != nil {
		p.t.Fatal(err)
	}
	p.r.dispatch(context.Background(), raw)
}

func (p *tpProbe) flush() {
	if !p.r.deskDo(func() {}) {
		p.t.Fatal("the desktop worker stopped")
	}
}

func (p *tpProbe) exec(command string, timeout int) (ops.ExecResult, error) {
	return ops.Exec(context.Background(), ops.ExecRequest{Shell: "powershell", RunAs: "user", Self: true, Command: command, TimeoutS: timeout})
}

func (p *tpProbe) python(stdin string, args ...string) string {
	cmd := exec.Command("python", append([]string{filepath.Join("..", "..", ".github", "probe", "checkcmd.py")}, args...)...)
	cmd.Stdin = strings.NewReader(stdin)
	var errs bytes.Buffer
	cmd.Stderr = &errs
	out, err := cmd.Output()
	if err != nil {
		p.t.Fatalf("checkcmd %v: %v %s", args[0], err, errs.String())
	}
	return string(out)
}

func (p *tpProbe) check(command, when string) (code, ident string) {
	res, err := p.exec(command, 30)
	if err != nil {
		return "exec_error", ""
	}
	code, ident, _ = strings.Cut(p.python(res.Stdout, "parse", when), "\n")
	return code, ident
}

func (p *tpProbe) run(c tpCell, n int) tpRun {
	t := p.t
	run := tpRun{Rec: p.rec, Cell: c.name, N: n, Want1: c.expect, Want2: c.second}
	base := filepath.Join(t.TempDir(), "r")
	var hook *exec.Cmd
	if p.rec != "R0" {
		hook = exec.Command(filepath.Join(p.recDir, "recorder.exe"), base+".w", base+".stop")
		if err := hook.Start(); err != nil {
			t.Fatal(err)
		}
		defer func() { _ = hook.Process.Kill() }() // our own child, gone already after a normal stop
		for end := time.Now().Add(15 * time.Second); ; time.Sleep(50 * time.Millisecond) {
			if _, err := os.Stat(base + ".w.ready"); err == nil {
				break
			}
			if time.Now().After(end) {
				t.Fatal("the hook did not come up")
			}
		}
	}
	command := tpForm
	if p.rec == "R2" {
		attach := fmt.Sprintf("Add-Type -Path '%s'; [Rec]::Attach($f,$b,'%s',$%t); ", filepath.Join(p.recDir, "recorder.dll"), base+".p", c.corrupt)
		command = strings.Replace(tpForm, tpHook, tpHook+attach, 1)
	}
	type done struct {
		res ops.ExecResult
		err error
	}
	form := make(chan done, 1)
	go func() {
		res, err := p.exec(command, 60)
		form <- done{res, err}
	}()

	var top, edit uintptr
	for end := time.Now().Add(15 * time.Second); edit == 0 && time.Now().Before(end); time.Sleep(100 * time.Millisecond) {
		top, edit = tpFindForm()
	}
	if edit == 0 {
		d := <-form
		t.Fatalf("%s %d: no form; error %v, stderr %.600s", c.name, n, d.err, d.res.Stderr)
	}
	time.Sleep(2 * time.Second) // the live click came some seconds after the job had started
	var rc [4]int32
	tpWindowRect.Call(edit, uintptr(unsafe.Pointer(&rc[0])))
	x, y := int(rc[0])+200, int(rc[1]+rc[3])/2
	move := InputEvent{K: "move", X: x - p.monitor.X, Y: y - p.monitor.Y}
	p.input(move, InputEvent{K: "down", B: "left"}, InputEvent{K: "up", B: "left"})

	var marks []tpEvent
	mark := func(name string) { marks = append(marks, tpEvent{Layer: "S", T: tpNow(), Extra: name}) }
	var ident string
	if c.check {
		p.flush()
		time.Sleep(2 * time.Second)
		vw, _, _ := tpMetrics.Call(78)
		run.Before, ident = p.check(p.python("", "before", strconv.Itoa(x), strconv.Itoa(y), strconv.Itoa(int(vw))), "before")
	}
	// without the check the text follows the click at once, as the steps of one call do
	mark("first")
	p.input(InputEvent{K: "text", S: c.sends})
	p.flush()
	mark("first sent")
	layout, focused := tpState(top, edit)
	run.Layout = layout
	if !focused {
		run.Invalid = "the box has no focus"
	}
	if c.check && ident != "" {
		run.After, _ = p.check(p.python(c.sends, "after", ident), "after")
	}
	if c.second != "" {
		time.Sleep(500 * time.Millisecond)
		mark("second")
		p.input(InputEvent{K: "text", S: c.second})
		p.flush()
		mark("second sent")
		if after, _ := tpState(top, edit); after != layout {
			run.Layout += ">" + after
		}
	}

	d := <-form
	printed, found := "", false
	for _, line := range strings.Split(d.res.Stdout, "\n") {
		if rest, ok := strings.CutPrefix(strings.TrimRight(line, "\r"), "text="); ok {
			printed, found = rest, true
		}
	}
	if !found {
		run.Invalid = fmt.Sprintf("the form printed nothing: %v %.300s", d.err, d.res.Stderr)
	}
	cut := min(len(c.expect), len(printed))
	run.Got1, run.Got2 = printed[:cut], printed[cut:]
	if c.second == "" {
		run.Got1, run.Got2 = printed, ""
	}
	run.OK1, run.OK2 = run.Got1 == run.Want1, run.Got2 == run.Want2

	run.Events = marks
	if hook != nil {
		if err := os.WriteFile(base+".stop", []byte("1"), 0o600); err != nil {
			t.Fatal(err)
		}
		if err := hook.Wait(); err != nil {
			run.Invalid = "the hook ended badly: " + err.Error()
		}
		run.Layers = map[string]string{}
		want := tpUnits(c.expect + c.second) // what should arrive; what was sent differs only in the sender control
		w, err := tpRead(base + ".w")
		if err != nil {
			run.Invalid = "hook record: " + err.Error()
		}
		var down []int64
		other := 0
		for _, e := range w {
			switch {
			case e.A != 0xE7:
				other++
			case e.Msg == 0x100 || e.Msg == 0x104:
				down = append(down, e.B)
			}
		}
		run.Events = append(run.Events, w...)
		run.Layers["W"] = tpDiff(want, down)
		if other != 0 {
			run.Layers["W_other"] = strconv.Itoa(other) + " key events that are not VK_PACKET"
		}
		order := []string{"W"}
		if p.rec == "R2" {
			in, err := tpRead(base + ".p")
			if err != nil {
				run.Invalid = "in-process record: " + err.Error()
			}
			var keys, qchars, tchars []int64
			for _, e := range in {
				switch {
				case e.Layer == "Q" && e.Msg == 0x100:
					keys = append(keys, e.A)
				case e.Layer == "Q" && e.Msg == 0x102:
					qchars = append(qchars, e.A)
				case e.Layer == "T" && e.Msg == 0x102:
					tchars = append(tchars, e.A)
				}
			}
			run.Events = append(run.Events, in...)
			run.Layers["Q_keydown"] = tpDiff(slices.Repeat([]int64{0xE7}, len(want)), keys)
			run.Layers["Q_char"] = tpDiff(want, qchars)
			run.Layers["T_char"] = tpDiff(want, tchars)
			order = append(order, "Q_keydown", "Q_char", "T_char")
		}
		for _, l := range order {
			if run.Layers[l] != "ok" {
				run.FirstBad = l
				break
			}
		}
	}
	if run.FirstBad == "" && !(run.OK1 && run.OK2) {
		run.FirstBad = "text"
	}
	return run
}

// tpFacts records the machine and loads the two layouts; false when they are not both there.
func (p *tpProbe) facts() (map[string]any, bool) {
	for _, id := range []string{"00000409", "00000419"} {
		w, _ := windows.UTF16PtrFromString(id)
		tpLoadLayout.Call(uintptr(unsafe.Pointer(w)), 0x82) // KLF_NOTELLSHELL | KLF_SUBSTITUTE_OK, not activated
	}
	var list [32]uintptr
	n, _, _ := tpLayoutList.Call(32, uintptr(unsafe.Pointer(&list[0])))
	var layouts []string
	var keys []string
	have := map[uint16]bool{}
	for _, hkl := range list[:n] {
		layouts = append(layouts, fmt.Sprintf("%08x", uint32(hkl)))
		have[uint16(hkl)] = true
		for _, sc := range []uintptr{0x2D, 0x72} {
			vk, _, _ := tpMapKey.Call(sc, 3, hkl) // MAPVK_VSC_TO_VK_EX
			var state [256]byte
			var buf [8]uint16
			got, _, _ := tpToUnicode.Call(vk, sc, uintptr(unsafe.Pointer(&state[0])), uintptr(unsafe.Pointer(&buf[0])), 8, 4, hkl)
			s := ""
			if int32(got) > 0 {
				s = windows.UTF16ToString(buf[:got])
			}
			keys = append(keys, fmt.Sprintf("layout %08x scan %#x: vk %#x char %q", uint32(hkl), sc, vk, s))
		}
	}
	res, err := p.exec("Add-Type -AssemblyName System.Windows.Forms; $v=[Environment]::OSVersion.Version; "+
		"'os '+(Get-CimInstance Win32_OperatingSystem).Caption+' '+$v; 'ps '+$PSVersionTable.PSVersion; "+
		"'net release '+(Get-ItemProperty 'HKLM:\\SOFTWARE\\Microsoft\\NET Framework Setup\\NDP\\v4\\Full').Release; "+
		"'screen '+[System.Windows.Forms.SystemInformation]::VirtualScreen; 'session '+(Get-Process -Id $PID).SessionId; "+
		"'installed '+(([System.Windows.Forms.InputLanguage]::InstalledInputLanguages | % { $_.Culture.Name }) -join ',')", 60)
	if err != nil {
		p.t.Fatal(err)
	}
	var freq int64
	tpFrequency.Call(uintptr(unsafe.Pointer(&freq)))
	machine := strings.Split(strings.TrimSpace(strings.ReplaceAll(res.Stdout, "\r", "")), "\n")
	return map[string]any{"machine": machine, "layouts": layouts, "scan_codes": keys, "qpc_hz": freq}, have[0x409] && have[0x419]
}

func TestTypedTextProbe(t *testing.T) {
	rec := os.Getenv("IT_SUPPORT_TYPE_PROBE")
	if rec == "" {
		t.Skip("a probe for a CI runner with a desktop")
	}
	back := &windowsBackend{} // not newBackend(), which starts the UI
	r := &runner{conn: &safeConn{}, backend: back, sessionID: "t1"}
	r.desk = newDeskWorker(back, "default", func(string) {}, deskPollEvery)
	t.Cleanup(r.desk.Stop)
	r.indicatorUp.Store(true)
	monitors, err := enumMonitors()
	if err != nil || len(monitors) == 0 {
		t.Fatalf("no monitor (%d listed, error %v)", len(monitors), err)
	}
	monitors = MarkPrimary(monitors)
	r.setMonitors(monitors)
	p := &tpProbe{t: t, r: r, rec: rec, recDir: os.Getenv("PROBE_REC_DIR"), out: os.Getenv("PROBE_OUT"), monitor: monitors[0]}

	facts, both := p.facts()
	raw, _ := json.Marshal(facts)
	t.Logf("PROBE_FACTS %s", raw)
	if err := os.WriteFile(filepath.Join(p.out, "facts.json"), raw, 0o600); err != nil {
		t.Fatal(err)
	}
	if !both {
		t.Fatal("INVALID: en-US and ru are not both loaded")
	}
	file, err := os.Create(filepath.Join(p.out, "runs.jsonl"))
	if err != nil {
		t.Fatal(err)
	}
	defer file.Close()

	var all []tpRun
	do := func(c tpCell, n int) tpRun {
		run := p.run(c, n)
		all = append(all, run)
		if err := json.NewEncoder(file).Encode(run); err != nil {
			t.Fatal(err)
		}
		short := run
		short.Events = nil
		line, _ := json.Marshal(short)
		t.Logf("PROBE_RUN %s", line)
		return run
	}

	// the control first: a wrong text is sent on purpose, so the desktop takes input and a wrong character is seen
	c1 := do(tpCell{name: "C1-wrong-sent", sends: "typed-markexx42", expect: tpText}, 1)
	if c1.Invalid != "" || c1.Got1 != "typed-markexx42" || c1.OK1 || (rec != "R0" && c1.FirstBad != "W") {
		t.Fatalf("control C1 failed: %q, first bad %q, invalid %q", c1.Got1, c1.FirstBad, c1.Invalid)
	}
	if rec == "R2" {
		c2 := do(tpCell{name: "C2-wrong-made-in-the-box", sends: tpText, expect: tpText, corrupt: true}, 1)
		if c2.Invalid != "" || c2.Got1 != "typedxmarkerx42" || c2.FirstBad != "T_char" {
			t.Fatalf("control C2 failed: %q, first bad %q, invalid %q", c2.Got1, c2.FirstBad, c2.Invalid)
		}
	}
	for n := 1; n <= 10; n++ {
		do(tpCell{name: "A1-check", check: true, sends: tpText, expect: tpText}, n)
		second := tpAZ
		if n%2 == 0 {
			second = tpText
		}
		do(tpCell{name: "A2-nocheck", sends: tpText + " ", expect: tpText + " ", second: second}, n)
		if rec == "R0" {
			three := strings.Repeat(tpText+" ", 2) + tpText
			do(tpCell{name: "A3-three-check", check: true, sends: three, expect: three}, n)
		}
	}

	type sum struct{ Runs, Valid, FirstOK, SecondOK, Seconds int }
	sums := map[string]*sum{}
	for _, run := range all {
		s := sums[run.Cell]
		if s == nil {
			s = &sum{}
			sums[run.Cell] = s
		}
		s.Runs++
		if run.Invalid != "" {
			continue
		}
		s.Valid++
		if run.OK1 {
			s.FirstOK++
		}
		if run.Want2 != "" {
			s.Seconds++
			if run.OK2 {
				s.SecondOK++
			}
		}
	}
	line, _ := json.Marshal(sums)
	t.Logf("PROBE_SUMMARY %s %s", rec, line)
}
