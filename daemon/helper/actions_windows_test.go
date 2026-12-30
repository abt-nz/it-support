// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build windows

package helper

import (
	"encoding/json"
	"strings"
	"sync"
	"sync/atomic"
	"syscall"
	"testing"
	"time"
	"unsafe"

	"github.com/lxn/win"
	"golang.org/x/sys/windows"
)

// The indicator's check (names and Abort, fail closed) holds while the action rows are updated as fast as the service
// could send them, over relabels and both languages. A real window: the test exe needs the common controls v6
// manifest, so CI runs it in a step of its own (docs/ci.md), not with the TestWindows tests.

// rowWrites counts the WM_SETTEXT of the windows it was put on.
var rowWrites struct {
	sync.Mutex
	old, n map[win.HWND]uintptr
}

var rowWritesProc = syscall.NewCallback(func(h, msg, wp, lp uintptr) uintptr {
	rowWrites.Lock()
	old := rowWrites.old[win.HWND(h)]
	if msg == win.WM_SETTEXT {
		rowWrites.n[win.HWND(h)]++
	}
	rowWrites.Unlock()
	return win.CallWindowProc(old, win.HWND(h), uint32(msg), wp, lp)
})

var procGetGuiResources = windows.NewLazySystemDLL("user32.dll").NewProc("GetGuiResources")

// guiObjects is how many GDI and USER objects the process holds.
func guiObjects() (gdi, user int) {
	g, _, _ := procGetGuiResources.Call(uintptr(windows.CurrentProcess()), 0)
	u, _, _ := procGetGuiResources.Call(uintptr(windows.CurrentProcess()), 1)
	return int(g), int(u)
}

// statics are the Static controls anywhere under h.
func statics(h win.HWND) []win.HWND {
	var out []win.HWND
	for c := win.GetWindow(h, win.GW_CHILD); c != 0; c = win.GetWindow(c, win.GW_HWNDNEXT) {
		var class [64]uint16
		win.GetClassName(c, (*uint16)(unsafe.Pointer(&class[0])), len(class))
		if strings.EqualFold(windows.UTF16ToString(class[:]), "Static") {
			out = append(out, c)
		}
		out = append(out, statics(c)...)
	}
	return out
}

func actionsFromJSON(t *testing.T, s string) IndicatorActionsMsg {
	t.Helper()
	var msg IndicatorActionsMsg
	if err := json.Unmarshal([]byte(s), &msg); err != nil {
		t.Fatal(err)
	}
	return msg
}

func TestActionRowsKeepTheGuard(t *testing.T) {
	useLocale(t, LocaleEN)
	b, ok := newBackend().(*windowsBackend)
	if !ok || b.uiErr != nil {
		t.Fatalf("no window thread: %v", b.uiErr)
	}
	shower, ok := Backend(b).(ActionShower)
	if !ok {
		t.Fatal("the service backend has no action rows")
	}
	three := []IndicatorOperator{{Name: "Alice Admin", Kind: "ai"}, {Name: "Борис", Kind: "manual"}, {Name: "Carol", Kind: "ai"}}
	two := three[:2]

	shower.ReserveActions(true)
	if err := b.ShowIndicator(three); err != nil {
		t.Fatal(err)
	}
	defer b.Close()
	b.indicator.mu.Lock()
	look := b.indicator.look
	b.indicator.mu.Unlock()
	onUI := func(f func()) bool {
		done := make(chan struct{})
		look.mw.Synchronize(func() { f(); close(done) })
		select {
		case <-done:
			return true
		case <-time.After(5 * time.Second):
			return false
		}
	}

	// the four rows: the Static controls that show a full state
	full := actionsFromJSON(t, `{"t":"indicator_actions","running":{"count":1,"shell":"powershell","run_as":"system","note":"Checks the disks"},
		"past":[{"code":"click","at":1767000000,"count":1},{"code":"type_text","at":1767000000,"count":1}]}`)
	shower.ShowActions(full)
	var rows []win.HWND
	texts := func() []string {
		var out []string
		onUI(func() {
			for _, h := range rows {
				out = append(out, readText(h))
			}
		})
		return out
	}
	for end := time.Now().Add(5 * time.Second); len(rows) != 4; time.Sleep(20 * time.Millisecond) {
		if time.Now().After(end) {
			t.Fatalf("%d action rows on screen", len(rows))
		}
		onUI(func() {
			rows = rows[:0]
			for _, h := range statics(look.mw.Handle()) {
				s := readText(h)
				if strings.Contains(s, "Runs a ") || strings.Contains(s, "AI's note") || strings.Contains(s, "Clicks the mouse") ||
					strings.Contains(s, "Types text") {
					rows = append(rows, h)
				}
			}
		})
	}
	rowWrites.Lock()
	rowWrites.old, rowWrites.n = map[win.HWND]uintptr{}, map[win.HWND]uintptr{}
	rowWrites.Unlock()
	onUI(func() {
		rowWrites.Lock()
		defer rowWrites.Unlock()
		for _, h := range rows {
			rowWrites.old[h] = win.SetWindowLongPtr(h, win.GWLP_WNDPROC, rowWritesProc)
		}
	})
	defer onUI(func() {
		for _, h := range rows {
			win.SetWindowLongPtr(h, win.GWLP_WNDPROC, rowWrites.old[h])
		}
	})

	long := strings.Repeat("Maximilian ", 7)
	updates := []IndicatorActionsMsg{
		actionsFromJSON(t, `{"past":[{"code":"click","at":1767000000,"count":1}]}`),
		actionsFromJSON(t, `{"running":{"count":1,"who":["`+long+`"],"shell":"cmd","run_as":"user","note":"`+strings.Repeat("y", 80)+`","note_who":"`+long+`"},
			"past":[{"code":"send_file","at":1767000000,"count":999,"who":"`+long+`","file":"quarterly-report-for-th…rtment-2026.xlsx"},
			{"code":"get_file","at":1767000000,"count":2,"who":"`+long+`","file":"a.txt"}]}`),
		full,
		actionsFromJSON(t, `{"running":{"count":3},"past":[{"code":"scroll","at":1767000000,"count":7},{"code":"screenshot","at":1767000000,"count":1}]}`),
	}

	foreground := win.GetForegroundWindow()
	start := time.Now()
	stop := make(chan struct{})
	var wg sync.WaitGroup
	wg.Add(2)
	var sent atomic.Int64
	go func() { // the runner: a state every millisecond
		defer wg.Done()
		tick := time.NewTicker(time.Millisecond)
		defer tick.Stop()
		for i := 0; ; i++ {
			select {
			case <-stop:
				return
			case <-tick.C:
			}
			shower.ShowActions(updates[i%len(updates)])
			sent.Add(1)
		}
	}()
	var gen atomic.Int64 // odd while a relabel is under way
	var probes, failed, moved int
	var failure error
	go func() { // the guard's check, at ten times its rate
		defer wg.Done()
		tick := time.NewTicker(50 * time.Millisecond)
		defer tick.Stop()
		var last win.RECT
		lastGen := int64(-1)
		for {
			select {
			case <-stop:
				return
			case <-tick.C:
			}
			before := gen.Load()
			var err error
			var rc win.RECT
			var showing bool
			if !onUI(func() {
				showing = look.showing
				err = look.check(false)
				win.GetWindowRect(look.mw.Handle(), &rc)
			}) {
				failed, failure = failed+1, syscall.ETIMEDOUT
				return
			}
			if before%2 != 0 || gen.Load() != before || showing {
				continue
			}
			probes++
			if err != nil {
				failed, failure = failed+1, err
			}
			if lastGen == before && rc != last {
				moved++
			}
			last, lastGen = rc, before
		}
	}()

	const relabels = 5
	var gdi, user int
	for i := 1; i <= relabels; i++ {
		time.Sleep(2 * time.Second)
		gen.Add(1)
		if i == 2 {
			UseLocale(LocaleRU)
		}
		ops := three
		if i%2 == 1 {
			ops = two
		}
		err := b.ShowIndicator(ops)
		gen.Add(1)
		if err != nil {
			t.Errorf("relabel %d: %v", i, err)
			break
		}
		if i == 3 { // both sizes, both languages and the note's font have been drawn
			gdi, user = guiObjects()
		}
	}
	close(stop)
	wg.Wait()
	elapsed := time.Since(start)

	select {
	case err := <-b.IndicatorLost():
		t.Errorf("the indicator was lost: %v", err)
	default:
	}
	if probes < 20 || failed != 0 || moved != 0 {
		t.Errorf("%d probes: %d failed (last: %v), the window moved %d times between relabels", probes, failed, failure, moved)
	}
	rowWrites.Lock()
	total := uintptr(0)
	limit := uintptr(4*elapsed.Seconds()) + 2 + 2*relabels // 4 redraws a second; a relabel may draw once more
	for h, n := range rowWrites.n {
		total += n
		if n > limit {
			t.Errorf("row %#x written %d times in %v, at most %d", h, n, elapsed, limit)
		}
	}
	rowWrites.Unlock()
	if total < 10 || sent.Load() < 500 {
		t.Errorf("%d row writes for %d states: the rows were not updated", total, sent.Load())
	}

	shower.ShowActions(actionsFromJSON(t, `{"past":[{"code":"write_clipboard","at":1767000000,"count":1}]}`))
	var got []string
	last := false
	for end := time.Now().Add(3 * time.Second); !last && time.Now().Before(end); time.Sleep(20 * time.Millisecond) {
		got = texts()
		joined := strings.Join(got, "\n")
		last = strings.Contains(joined, "Помещает текст в буфер обмена") && !strings.Contains(joined, "Прокручивает") &&
			!strings.Contains(joined, "Выполняет")
	}
	if !last {
		t.Errorf("the last state is not on screen: %q", got)
	}
	if now := win.GetForegroundWindow(); now != foreground {
		t.Errorf("the foreground window changed: %#x -> %#x", foreground, now)
	}
	if g, u := guiObjects(); g > gdi+10 || u > user+10 {
		t.Errorf("objects grow: GDI %d -> %d, USER %d -> %d", gdi, g, user, u)
	}
}
