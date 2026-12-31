// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build windows

package helper

// Temporary probe (card led_459bfc945f8b), never merged: does a keyboard layout change DURING the typing of a text make characters typed
// with KEYEVENTF_UNICODE arrive wrong? The text goes through the helper's own input path (dispatch, desktop worker, SendInput) into a
// WinForms text box in a fresh powershell.exe per run; .github/probe/layout.cs changes the layout and records what the form got.

import (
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
	"github.com/lxn/win"
	"golang.org/x/sys/windows"
)

const (
	tpText = "typed-marker-42"
	tpEN   = uintptr(0x04090409)
	tpRU   = uintptr(0x04190419)
	tpForm = `Add-Type -AssemblyName System.Windows.Forms; $f=New-Object Windows.Forms.Form; $f.StartPosition='Manual'; $f.Location='600,200'; $f.Size='520,240'; $f.TopMost=$true; $b=New-Object Windows.Forms.TextBox; $b.Location='20,40'; $b.Size='460,30'; $f.Controls.Add($b); ` +
		`/*ATTACH*/` +
		`$f.Add_FormClosing({ [Console]::Out.WriteLine('hex=' + (($b.Text.ToCharArray() | ForEach-Object { '{0:x4}' -f [int]$_ }) -join '')) }); $t=New-Object Windows.Forms.Timer; $t.Interval=20000; $t.Add_Tick({ $f.Close() }); $t.Start(); [void]$f.ShowDialog()`
	// a job stops by itself after this long, so that its records are still uploaded
	tpBudget = 50 * time.Minute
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
	tpLayout           = tpUser32.NewProc("GetKeyboardLayout")
	tpLayoutList       = tpUser32.NewProc("GetKeyboardLayoutList")
	tpLoadLayout       = tpUser32.NewProc("LoadKeyboardLayoutW")
	tpPost             = tpUser32.NewProc("PostMessageW")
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

type tpGUI struct {
	Size, Flags                                        uint32
	Active, Focus, Capture, MenuOwner, MoveSize, Caret uintptr
	Rect                                               [4]int32
}

// tpState is the form's keyboard layout and whether the box has the keyboard focus of the foreground window.
func tpState(top, edit uintptr) (layout uint32, focused bool) {
	tid, _, _ := tpThreadPid.Call(top, 0)
	hkl, _, _ := tpLayout.Call(tid)
	gui := tpGUI{}
	gui.Size = uint32(unsafe.Sizeof(gui))
	ok, _, _ := tpGUIThread.Call(tid, uintptr(unsafe.Pointer(&gui)))
	fg, _, _ := tpForeground.Call()
	return uint32(hkl), ok != 0 && gui.Focus == edit && fg == top
}

// tpCond is one condition. way: none; request (WM_INPUTLANGCHANGEREQUEST posted to the box), app (a private message posted to the box,
// whose handler calls ActivateKeyboardLayout), hotkey (injected Alt+Shift), all three from the second process, param = ms after the first
// typed key. hook-down, filter-down, filter-char: the form's thread changes it itself, param = the number of the key or character.
type tpCond struct {
	Way   string `json:"way"`
	Dir   string `json:"dir"`
	Param int    `json:"param"`
	Bare  bool   `json:"bare,omitempty"` // no recorder inside the form
	Send  string `json:"send"`           // plain (our code), array (one SendInput), pause (5 ms after each unit)

	sends   string // control: another text is sent
	corrupt bool   // control: a character is changed inside the box
}

func (c tpCond) inForm() bool {
	return c.Way == "hook-down" || c.Way == "filter-down" || c.Way == "filter-char"
}

func (c tpCond) String() string {
	s := fmt.Sprintf("%s %s %d %s", c.Way, c.Dir, c.Param, c.Send)
	if c.Bare {
		s += " bare"
	}
	return s
}

type tpEvent struct {
	Layer string `json:"l"`
	T     int64  `json:"t"` // us after the first typed key seen by the hook
	Msg   int    `json:"m"`
	A     int64  `json:"a"`
	B     int64  `json:"b"`
	Extra string `json:"x,omitempty"`
}

type tpRun struct {
	tpCond
	N         int    `json:"n"`
	Invalid   string `json:"invalid,omitempty"`
	Got       string `json:"got"`
	OK        bool   `json:"ok"`
	LayoutEnd string `json:"layout_end"`
	// where WM_INPUTLANGCHANGE stands among what the form's thread handled: none, before (no typed key retrieved yet), untranslated
	// (after the first key was retrieved, before the first character was handled), between (between the first and the last character),
	// after (after the last character), unknown (no recorder in the form)
	Pos      string            `json:"pos"`
	Keys     int               `json:"keys_before"`  // typed keys retrieved before the change
	Chars    int               `json:"chars_before"` // characters handled before the change
	Total    int               `json:"chars"`
	ChangeUS int64             `json:"change_us"`
	ReadFrom int64             `json:"read_from_us"`
	ReadTo   int64             `json:"read_to_us"`
	CharsAt  string            `json:"char_layouts,omitempty"` // one letter per character: e en-US, r ru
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

// tpRead reads a record; the times stay in performance counter ticks.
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
	recDir  string
	tmp     string
	monitor Monitor
	hz      int64
	seq     int
	invalid int // in a row
	start   time.Time
	file    *json.Encoder
	all     []tpRun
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

// send types s. plain is the helper's own path; array and pause are the two other ways, on the same desktop worker thread.
func (p *tpProbe) send(how, s string) {
	units := utf16.Encode([]rune(s))
	key := func(u uint16, flags uint32) win.KEYBD_INPUT {
		return win.KEYBD_INPUT{Type: win.INPUT_KEYBOARD, Ki: win.KEYBDINPUT{WScan: u, DwFlags: win.KEYEVENTF_UNICODE | flags}}
	}
	var sendErr error
	switch how {
	case "array":
		p.r.deskPost(func() {
			var all []win.KEYBD_INPUT
			for _, u := range units {
				all = append(all, key(u, 0), key(u, win.KEYEVENTF_KEYUP))
			}
			if n := win.SendInput(uint32(len(all)), unsafe.Pointer(&all[0]), int32(unsafe.Sizeof(all[0]))); int(n) != len(all) {
				sendErr = fmt.Errorf("SendInput took %d of %d", n, len(all))
			}
		})
	case "pause":
		p.r.deskPost(func() {
			for _, u := range units {
				for _, in := range []win.KEYBD_INPUT{key(u, 0), key(u, win.KEYEVENTF_KEYUP)} {
					if err := sendOneInput(unsafe.Pointer(&in), unsafe.Sizeof(in), "probe"); err != nil {
						sendErr = err
					}
				}
				time.Sleep(5 * time.Millisecond)
			}
		})
	default:
		p.input(InputEvent{K: "text", S: s})
	}
	p.flush()
	if sendErr != nil {
		p.t.Fatal(sendErr)
	}
}

func (p *tpProbe) exec(command string, timeout int) (ops.ExecResult, error) {
	return ops.Exec(context.Background(), ops.ExecRequest{Shell: "powershell", RunAs: "user", Self: true, Command: command, TimeoutS: timeout})
}

func (p *tpProbe) run(c tpCond, n int) tpRun {
	t := p.t
	p.seq++
	sends := tpText
	if c.sends != "" {
		sends = c.sends
	}
	run := tpRun{tpCond: c, N: n, Pos: "unknown"}
	from, to := tpRU, tpEN
	if c.Dir == "en2ru" {
		from, to = tpEN, tpRU
	}
	base := filepath.Join(p.tmp, strconv.Itoa(p.seq))
	attach := ""
	if !c.Bare {
		at, nth := "", 0
		if c.inForm() {
			at, nth = c.Way, c.Param
		}
		attach = fmt.Sprintf("Add-Type -Path '%s'; [Lay]::Attach($f,$b,'%s',$%t,'%s',%d,%d); ",
			filepath.Join(p.recDir, "layout.dll"), base+".p", c.corrupt, at, to, nth)
	}
	type done struct {
		res ops.ExecResult
		err error
	}
	form := make(chan done, 1)
	go func() {
		res, err := p.exec(strings.Replace(tpForm, "/*ATTACH*/", attach, 1), 40)
		form <- done{res, err}
	}()

	var top, edit uintptr
	for end := time.Now().Add(20 * time.Second); edit == 0 && time.Now().Before(end); time.Sleep(50 * time.Millisecond) {
		top, edit = tpFindForm()
	}
	if edit == 0 {
		d := <-form
		run.Invalid = fmt.Sprintf("no form: %v %.400s", d.err, d.res.Stderr)
		return run
	}
	abort := func(why string) tpRun {
		run.Invalid = why
		tpPost.Call(top, 0x10, 0, 0) // WM_CLOSE
		<-form
		return run
	}
	tpPost.Call(edit, 0x50, 0, from) // WM_INPUTLANGCHANGEREQUEST
	var layout uint32
	for end := time.Now().Add(5 * time.Second); layout != uint32(from) && time.Now().Before(end); time.Sleep(50 * time.Millisecond) {
		layout, _ = tpState(top, edit)
	}
	if layout != uint32(from) {
		return abort(fmt.Sprintf("the start layout was not set: %08x", layout))
	}
	time.Sleep(300 * time.Millisecond)

	way := c.Way
	if c.inForm() {
		way = "none"
	}
	other := exec.Command(filepath.Join(p.recDir, "layout.exe"), base+".w", base+".stop", strconv.FormatUint(uint64(edit), 10), way,
		strconv.Itoa(c.Param*1000), strconv.FormatUint(uint64(to), 10))
	if err := other.Start(); err != nil {
		t.Fatal(err)
	}
	defer func() { _ = other.Process.Kill() }() // our own child, gone already after a normal stop
	for end := time.Now().Add(15 * time.Second); ; time.Sleep(20 * time.Millisecond) {
		if _, err := os.Stat(base + ".w.ready"); err == nil {
			break
		}
		if time.Now().After(end) {
			t.Fatal("the hook did not come up")
		}
	}

	var rc [4]int32
	tpWindowRect.Call(edit, uintptr(unsafe.Pointer(&rc[0])))
	x, y := int(rc[0])+200, int(rc[1]+rc[3])/2
	// the text follows the click at once, as the steps of one call do
	p.input(InputEvent{K: "move", X: x - p.monitor.X, Y: y - p.monitor.Y}, InputEvent{K: "down", B: "left"}, InputEvent{K: "up", B: "left"})
	p.send(c.Send, sends)
	time.Sleep(400 * time.Millisecond)
	end, focused := tpState(top, edit)
	run.LayoutEnd = fmt.Sprintf("%08x", end)
	if !focused {
		run.Invalid = "the box has no focus"
	}
	tpPost.Call(top, 0x10, 0, 0) // WM_CLOSE
	d := <-form
	printed := false
	for _, line := range strings.Split(d.res.Stdout, "\n") {
		if rest, ok := strings.CutPrefix(strings.TrimRight(line, "\r"), "hex="); ok {
			var units []uint16
			for i := 0; i+4 <= len(rest); i += 4 {
				v, err := strconv.ParseUint(rest[i:i+4], 16, 16)
				if err != nil {
					t.Fatal(err)
				}
				units = append(units, uint16(v))
			}
			run.Got, printed = string(utf16.Decode(units)), true
		}
	}
	if !printed {
		run.Invalid = fmt.Sprintf("the form printed nothing: %v %.400s", d.err, d.res.Stderr)
	}
	run.OK = run.Got == tpText

	if err := os.WriteFile(base+".stop", []byte("1"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := other.Wait(); err != nil {
		run.Invalid = "the second process ended badly: " + err.Error()
	}
	p.analyze(&run, base)
	return run
}

// analyze fills the layers and the place of the layout change from the two records.
func (p *tpProbe) analyze(run *tpRun, base string) {
	w, err := tpRead(base + ".w")
	if err != nil {
		run.Invalid = "hook record: " + err.Error()
	}
	var t0 int64
	for _, e := range w {
		if e.Layer == "W" && e.Msg == 0x100 && e.A == 0xE7 {
			t0 = e.T
			break
		}
	}
	if t0 == 0 {
		run.Invalid = "the hook saw no typed key"
		return
	}
	var in []tpEvent
	if !run.Bare {
		if in, err = tpRead(base + ".p"); err != nil {
			run.Invalid = "in-process record: " + err.Error()
		}
	}
	us := func(evs []tpEvent) {
		for i := range evs {
			evs[i].T = (evs[i].T - t0) * 1_000_000 / p.hz
		}
	}
	us(w)
	us(in)

	want := tpUnits(tpText)
	run.Layers = map[string]string{}
	var down []int64
	other := 0
	for _, e := range w {
		switch {
		case e.Layer != "W":
		case e.A != 0xE7:
			other++
		case e.Msg == 0x100 || e.Msg == 0x104:
			down = append(down, e.B)
		}
	}
	run.Layers["W"] = tpDiff(want, down)
	if other != 0 {
		run.Layers["W_other"] = strconv.Itoa(other) + " key events that are not VK_PACKET"
	}
	run.Events = append(w, in...)
	slices.SortStableFunc(run.Events, func(a, b tpEvent) int {
		if a.T < b.T {
			return -1
		}
		if a.T > b.T {
			return 1
		}
		return 0
	})
	order := []string{"W"}
	if !run.Bare {
		var keys, qchars, tchars []int64
		changed := false
		nkeys := 0
		var layouts strings.Builder
		for _, e := range in {
			switch {
			case e.Layer == "Q" && e.Msg == 0x100:
				keys = append(keys, e.A&0xFFFF)
				if e.A&0xFFFF == 0xE7 && e.T >= 0 {
					if nkeys == 0 {
						run.ReadFrom = e.T
					}
					nkeys++
				}
			case e.Layer == "Q" && e.Msg == 0x102:
				qchars = append(qchars, e.A)
			case e.Layer == "T" && e.Msg == 0x102:
				tchars = append(tchars, e.A)
				run.ReadTo = e.T
				switch {
				case strings.HasPrefix(e.Extra, "04090409"):
					layouts.WriteByte('e')
				case strings.HasPrefix(e.Extra, "04190419"):
					layouts.WriteByte('r')
				default:
					layouts.WriteByte('?')
				}
			// the setup of the start layout is before the first key
			case (e.Layer == "T" || e.Layer == "F") && e.Msg == 0x51 && e.T >= 0 && !changed:
				changed = true
				run.Keys, run.Chars, run.ChangeUS = nkeys, len(tchars), e.T
			}
		}
		run.Total, run.CharsAt = len(tchars), layouts.String()
		switch {
		case !changed:
			run.Pos = "none"
		case run.Chars == 0 && run.Keys == 0:
			run.Pos = "before"
		case run.Chars == 0:
			run.Pos = "untranslated"
		case run.Chars < run.Total:
			run.Pos = "between"
		default:
			run.Pos = "after"
		}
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
	if run.FirstBad == "" && !run.OK {
		run.FirstBad = "text"
	}
}

// do runs a condition once, writes it down and logs it when the text is wrong.
func (p *tpProbe) do(c tpCond, n int) tpRun {
	run := p.run(c, n)
	p.all = append(p.all, run)
	if err := p.file.Encode(run); err != nil {
		p.t.Fatal(err)
	}
	if run.Invalid != "" {
		p.invalid++
		p.t.Logf("PROBE_INVALID %s n=%d: %s", c, n, run.Invalid)
		if p.invalid >= 8 {
			p.t.Fatal("8 invalid runs in a row")
		}
		return run
	}
	p.invalid = 0
	if !run.OK && c.sends == "" && !c.corrupt {
		short := run
		short.Events = nil
		line, _ := json.Marshal(short)
		p.t.Logf("PROBE_WRONG %s", line)
	}
	return run
}

// sweep runs every condition once per round, so that drift of the machine is spread over all of them. The first wrong text of a way and
// direction starts the comparison of the three sending ways under that very condition.
func (p *tpProbe) sweep(conds []tpCond, rounds int) {
	compared := map[string]bool{}
	for n := 1; n <= rounds; n++ {
		for _, c := range conds {
			if time.Since(p.start) > tpBudget {
				p.t.Logf("PROBE_TRUNCATED out of time in round %d of %d", n, rounds)
				return
			}
			run := p.do(c, n)
			key := c.Way + " " + c.Dir
			if run.Invalid == "" && !run.OK && !compared[key] && len(compared) < 4 {
				compared[key] = true
				p.t.Logf("PROBE_COMPARE_START %s", c)
				for k := 1; k <= 24 && time.Since(p.start) < tpBudget+5*time.Minute; k++ {
					for _, how := range []string{"plain", "array", "pause"} {
						cc := c
						cc.Send = how
						p.do(cc, 1000+k)
					}
				}
			}
		}
	}
}

func (p *tpProbe) summary() {
	type sum struct {
		Runs, Valid, OK, Wrong, Changed, Before, Untranslated, Between, After, None, Mixed int
		kMin, kMax                                                                         int
		change, readFrom, readTo                                                           []int64
		texts                                                                              map[string]int
	}
	var order []string
	sums := map[string]*sum{}
	add := func(key string, run tpRun) {
		s := sums[key]
		if s == nil {
			s = &sum{kMin: -1, kMax: -1, texts: map[string]int{}}
			sums[key] = s
			order = append(order, key)
		}
		s.Runs++
		if run.Invalid != "" {
			return
		}
		s.Valid++
		if strings.Contains(run.CharsAt, "e") && strings.Contains(run.CharsAt, "r") {
			s.Mixed++
		}
		if run.OK {
			s.OK++
		} else {
			s.Wrong++
			s.texts[fmt.Sprintf("%q first_bad=%s pos=%s k=%d", run.Got, run.FirstBad, run.Pos, run.Chars)]++
		}
		switch run.Pos {
		case "none":
			s.None++
		case "before":
			s.Before++
		case "untranslated":
			s.Untranslated++
		case "between":
			s.Between++
			if s.kMin < 0 || run.Chars < s.kMin {
				s.kMin = run.Chars
			}
			s.kMax = max(s.kMax, run.Chars)
		case "after":
			s.After++
		}
		end := tpRU
		if run.Dir == "ru2en" {
			end = tpEN
		}
		if run.LayoutEnd == fmt.Sprintf("%08x", uint32(end)) {
			s.Changed++
		}
		if !run.Bare {
			s.readFrom, s.readTo = append(s.readFrom, run.ReadFrom), append(s.readTo, run.ReadTo)
			if run.Pos != "none" {
				s.change = append(s.change, run.ChangeUS)
			}
		}
	}
	for _, run := range p.all {
		if run.sends != "" || run.corrupt {
			continue
		}
		c := run.tpCond
		add("COND "+c.String(), run)
		c.Param = -1
		add("ALL "+c.String(), run)
	}
	spread := func(v []int64) string {
		if len(v) == 0 {
			return "-"
		}
		s := slices.Clone(v)
		slices.Sort(s)
		return fmt.Sprintf("%d/%d/%d", s[0], s[len(s)/2], s[len(s)-1])
	}
	for _, key := range order {
		s := sums[key]
		p.t.Logf("PROBE_SUMMARY %s: runs=%d valid=%d wrong=%d end_layout_changed=%d pos before=%d untranslated=%d between=%d(k %d..%d) after=%d none=%d chars_in_both_layouts=%d; "+
			"us after first key min/median/max: change=%s first_read=%s last_char=%s", key, s.Runs, s.Valid, s.Wrong, s.Changed,
			s.Before, s.Untranslated, s.Between, s.kMin, s.kMax, s.After, s.None, s.Mixed, spread(s.change), spread(s.readFrom), spread(s.readTo))
		if strings.HasPrefix(key, "ALL ") {
			for text, count := range s.texts {
				p.t.Logf("PROBE_TEXT %s: %d x %s", key, count, text)
			}
		}
	}
}

func (p *tpProbe) facts(out string) {
	for _, id := range []string{"00000409", "00000419"} {
		w, _ := windows.UTF16PtrFromString(id)
		tpLoadLayout.Call(uintptr(unsafe.Pointer(w)), 0x82) // KLF_NOTELLSHELL | KLF_SUBSTITUTE_OK, not activated
	}
	var list [32]uintptr
	n, _, _ := tpLayoutList.Call(32, uintptr(unsafe.Pointer(&list[0])))
	var layouts []string
	for _, hkl := range list[:n] {
		layouts = append(layouts, fmt.Sprintf("%08x", uint32(hkl)))
	}
	res, err := p.exec("$v=[Environment]::OSVersion.Version; 'os '+(Get-CimInstance Win32_OperatingSystem).Caption+' '+$v; "+
		"'ctfmon '+@(Get-Process ctfmon -ErrorAction SilentlyContinue).Count; "+
		"'hotkey '+(Get-ItemProperty 'HKCU:\\Keyboard Layout\\Toggle' -ErrorAction SilentlyContinue).'Language Hotkey'", 60)
	if err != nil {
		p.t.Fatal(err)
	}
	tpFrequency.Call(uintptr(unsafe.Pointer(&p.hz)))
	raw, _ := json.Marshal(map[string]any{"machine": strings.Fields(strings.ReplaceAll(res.Stdout, "\n", " ")), "layouts": layouts, "qpc_hz": p.hz})
	p.t.Logf("PROBE_FACTS %s", raw)
	if err := os.WriteFile(filepath.Join(out, "facts.json"), raw, 0o600); err != nil {
		p.t.Fatal(err)
	}
	if !slices.Contains(layouts, "04090409") || !slices.Contains(layouts, "04190419") {
		p.t.Fatal("INVALID: the wanted layouts are not loaded")
	}
}

func TestTypedTextProbe(t *testing.T) {
	group := os.Getenv("IT_SUPPORT_TYPE_PROBE")
	if group == "" {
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
	p := &tpProbe{t: t, r: r, recDir: os.Getenv("PROBE_REC_DIR"), tmp: t.TempDir(), monitor: monitors[0]}
	out := os.Getenv("PROBE_OUT")
	p.facts(out)
	file, err := os.Create(filepath.Join(out, "runs.jsonl"))
	if err != nil {
		t.Fatal(err)
	}
	defer file.Close()
	p.file, p.start = json.NewEncoder(file), time.Now()

	// the controls first: a wrong text sent on purpose and a character changed inside the box must both be seen
	c1 := p.do(tpCond{Way: "none", Dir: "ru2en", Send: "plain", sends: "typed-markexx42"}, 1)
	if c1.Invalid != "" || c1.Got != "typed-markexx42" || c1.FirstBad != "W" {
		t.Fatalf("control 1 failed: %q, first bad %q, invalid %q", c1.Got, c1.FirstBad, c1.Invalid)
	}
	c2 := p.do(tpCond{Way: "none", Dir: "ru2en", Send: "plain", corrupt: true}, 1)
	if c2.Invalid != "" || c2.Got != "typedxmarkerx42" || c2.FirstBad != "T_char" {
		t.Fatalf("control 2 failed: %q, first bad %q, invalid %q", c2.Got, c2.FirstBad, c2.Invalid)
	}
	defer p.summary()

	// no change
	p.sweep([]tpCond{{Way: "none", Dir: "ru2en", Send: "plain"}, {Way: "none", Dir: "en2ru", Send: "plain"}}, 8)

	timed := func(way, dir string, bare bool, step int) []tpCond {
		var r []tpCond
		for ms := 0; ms <= 15; ms += step {
			r = append(r, tpCond{Way: way, Dir: dir, Param: ms, Bare: bare, Send: "plain"})
		}
		return r
	}
	inForm := func(dir string) []tpCond {
		var r []tpCond
		for _, way := range []string{"hook-down", "filter-down", "filter-char"} {
			for k := 1; k <= len(tpText); k++ {
				r = append(r, tpCond{Way: way, Dir: dir, Param: k, Send: "plain"})
			}
		}
		return r
	}
	switch group {
	case "request", "app", "hotkey":
		p.sweep(timed(group, "ru2en", false, 1), 22)
	case "inform":
		p.sweep(inForm("ru2en"), 8)
	case "reverse":
		p.sweep(timed("request", "en2ru", false, 2), 6)
		p.sweep(timed("app", "en2ru", false, 2), 6)
		p.sweep(timed("hotkey", "en2ru", false, 2), 6)
		p.sweep(inForm("en2ru"), 3)
	case "bare":
		p.sweep(timed("request", "ru2en", true, 1), 10)
		p.sweep(timed("request", "en2ru", true, 2), 4)
	default:
		t.Fatalf("unknown group %q", group)
	}
}
