// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build windows

package helper

import (
	"context"
	"encoding/json"
	"net"
	"os"
	"runtime"
	"strconv"
	"strings"
	"testing"
	"time"
	"unicode/utf16"

	"github.com/abt-nz/it-support/daemon/core/link"
	"github.com/lxn/win"
)

// A restore that goes on while another process holds the clipboard (PROTOCOL.md "Entering text by paste"), on a real
// clipboard: the real runner over a pipe, the real paste window and the program `other` of paste_windows_test.go. No
// input is injected and no window of walk is made: these run without the common controls manifest.

// ptRestoreBackend is the platform's backend as far as a paste needs it, without the indicator and without ctrl+v. It
// is no DesktopFollower: the embedded interface is all of the platform's backend that shows.
type ptRestoreBackend struct {
	Backend
	targets []uint32       // who may be given the text
	begun   chan *winPaste // our text is on the clipboard
	goOn    chan struct{}  // and the restore may come
	never   chan struct{}
	lost    chan error
}

func (b *ptRestoreBackend) Hello() (int, string, []Monitor)                        { return os.Getpid(), "default", nil }
func (b *ptRestoreBackend) ShowIndicator([]IndicatorOperator) error                { return nil }
func (b *ptRestoreBackend) HideIndicator()                                         {}
func (b *ptRestoreBackend) AbortChan() <-chan struct{}                             { return b.never }
func (b *ptRestoreBackend) IndicatorLost() <-chan error                            { return b.lost }
func (b *ptRestoreBackend) Close()                                                 {}
func (b *ptRestoreBackend) ShowConsentDialog(ConsentRequestMsg, *ConsentCountdown) {}

func (b *ptRestoreBackend) CloseConsentDialog() <-chan struct{} {
	gone := make(chan struct{})
	close(gone)
	return gone
}

// BeginPaste puts the text on the clipboard as a paste does, and then waits for the test, on the desktop worker: so
// another program can take the clipboard after our text is on it and before any restore, without a race.
func (b *ptRestoreBackend) BeginPaste(text []uint16, _ time.Time, _ func(func() error) (bool, error)) (PasteRun, string) {
	p := newWinPaste(b.targets, text)
	if !p.show() {
		return nil, link.PasteClipboardFailed
	}
	changed, code := p.put()
	if !changed {
		p.End()
		return nil, code
	}
	if code != "" {
		return p, code
	}
	p.serving.Store(true)
	b.begun <- p
	select {
	case <-b.goOn:
	case <-time.After(30 * time.Second):
	}
	return p, ""
}

// ptRestoreRun is one run of the runner with that backend, its indicator shown. waitEvery 0: as the product has it.
func ptRestoreRun(t *testing.T, other *focusProgram, targets []uint32, waitEvery time.Duration) (*ptScene, *ptRestoreBackend) {
	t.Helper()
	b := &ptRestoreBackend{Backend: &windowsBackend{}, targets: targets, begun: make(chan *winPaste, 4),
		goOn: make(chan struct{}), never: make(chan struct{}), lost: make(chan error)}
	service, helper := net.Pipe()
	ctx, cancel := context.WithCancel(context.Background())
	r := &runner{conn: &safeConn{c: helper}, backend: b, sessionID: "paste-restore",
		pasteT: pasteTimes{read: 100 * time.Millisecond, settle: 10 * time.Millisecond, waitEvery: waitEvery}}
	done := make(chan struct{})
	go func() {
		defer close(done)
		t.Logf("the runner ended: %v", r.run(ctx))
	}()
	s := &ptScene{other: other, pipe: &ownPipe{conn: service}}
	p := s.pipe
	go func() {
		for {
			kind, payload, err := ReadFrame(service)
			if err != nil {
				return
			}
			var m map[string]any
			if kind == frameKindJSON && json.Unmarshal(payload, &m) == nil {
				p.mu.Lock()
				p.got = append(p.got, m)
				p.mu.Unlock()
			}
		}
	}()
	t.Cleanup(func() {
		cancel()
		_ = service.Close()
		select {
		case <-done:
		case <-time.After(10 * time.Second):
			t.Error("DEFECT: the runner does not end")
		}
	})
	p.await(t, 0, "hello", 10*time.Second)
	p.send(t, IndicatorShowMsg{T: "indicator_show", Operator: "Dana", Kind: "ai"})
	if m := p.await(t, 0, "indicator_state", 10*time.Second); m["shown"] != true {
		t.Fatalf("PRECONDITION: no indicator: %v", m)
	}
	// the lock goes first when the test ends, whatever became of it
	t.Cleanup(func() { s.tell(t, s.other, "unlock") })
	return s, b
}

// ptHeldPaste is a paste whose clipboard `other` takes before the first restore, up to its paste_result.
type ptHeldPaste struct {
	req    string
	mark   int // where the frames of the runner about it begin
	window *winPaste
	locked string // what `other` read when it took the clipboard
	result map[string]any
}

// beforeTries runs while the clipboard is held and before the first restore.
func ptPasteHeld(t *testing.T, s *ptScene, b *ptRestoreBackend, beforeTries ...func(*winPaste)) (h ptHeldPaste) {
	t.Helper()
	s.setText(t, "set", ptOld)
	h.req, h.mark = s.send(t, ptTyped)
	select {
	case h.window = <-b.begun:
	case <-time.After(10 * time.Second):
		t.Fatalf("DEFECT: the text does not get on the clipboard: %v", s.pipe.since(h.mark))
	}
	lock := s.tell(t, s.other, "lock")
	h.locked = s.want(t, s.other, lock, "locked ")
	for _, f := range beforeTries {
		f(h.window)
	}
	select {
	case b.goOn <- struct{}{}:
	case <-time.After(5 * time.Second):
		t.Fatal("PRECONDITION: the paste does not wait")
	}
	h.result = s.pipe.await(t, h.mark, "paste_result", 20*time.Second)
	if h.result["req"] != h.req || h.result["clipboard"] != "not_restored" || h.result["clipboard_retry"] != "pending" {
		t.Fatalf("DEFECT: paste_result %v, want req %s, not_restored, clipboard_retry pending", h.result, h.req)
	}
	return h
}

// since are the frames of the runner from mark on.
func (p *ownPipe) since(mark int) []map[string]any {
	p.mu.Lock()
	defer p.mu.Unlock()
	return append([]map[string]any(nil), p.got[mark:]...)
}

// first is where the first frame of the type since mark stands, -1 when there is none.
func (p *ownPipe) first(mark int, typ string) int {
	for i, m := range p.since(mark) {
		if m["t"] == typ {
			return mark + i
		}
	}
	return -1
}

// ptRestored wants the next later result since mark to be this one, and the paste window to go with it.
func ptRestored(t *testing.T, s *ptScene, h ptHeldPaste, result string) {
	t.Helper()
	m := s.pipe.await(t, h.mark, "paste_restore", 10*time.Second)
	if m["req"] != h.req || m["result"] != result {
		t.Errorf("DEFECT: paste_restore %v, want req %s, result %q", m, h.req, result)
	}
	if v, ok := m["text_left"]; ok {
		t.Errorf("DEFECT: text_left = %v after %s: the clipboard was emptied", v, result)
	}
	if !waitFor(3*time.Second, func() bool { return ptPasteWindowStates() == "" }) {
		t.Errorf("DEFECT: the paste window stays after %s: %s\n%s", result, ptPasteWindowStates(), ptPasteStacks())
	}
}

// The other process holds the clipboard for longer than the 8 tries. While it does, the answer says that the restore
// goes on; once it lets go, the old text and its marks come back.
func TestWindowsPasteRestoreWaitsForTheClipboard(t *testing.T) {
	other := startPasteProgram(t, "other")
	for _, c := range []struct {
		name       string
		readBefore bool
		code       string
	}{
		{"not read", false, link.PasteNotRead},
		{"read before", true, ""},
	} {
		t.Run(c.name, func(t *testing.T) {
			var targets []uint32
			locked := "locked none"
			if c.readBefore {
				targets = []uint32{uint32(other.cmd.Process.Pid)}
				locked = "locked " + strconv.QuoteToASCII(ptTyped)
			}
			s, b := ptRestoreRun(t, other, targets, 0)
			h := ptPasteHeld(t, s, b)
			if h.locked != locked {
				t.Errorf("DEFECT: the program that takes the clipboard says %q, want %q", h.locked, locked)
			}
			if code, _ := h.result["error"].(string); code != c.code {
				t.Errorf("DEFECT: error %q, want %q", code, c.code)
			}
			if left, _ := h.result["text_left"].(bool); left != c.readBefore {
				t.Errorf("DEFECT: text_left = %v, want %v", h.result["text_left"], c.readBefore)
			}
			if h.window.text != nil {
				t.Error("DEFECT: the entered text is still held after the normal tries")
			}
			// longer than one more try: nothing to wait for but that nothing comes
			time.Sleep(1500 * time.Millisecond)
			if i := s.pipe.first(h.mark, "paste_restore"); i >= 0 {
				t.Fatalf("DEFECT: a later result while the clipboard is held: %v", s.pipe.since(i))
			}
			s.tell(t, s.other, "unlock")
			ptRestored(t, s, h, link.PasteRestored)
			wantClipboard(t, "after the release", ptOld, true)
			for _, m := range s.pipe.since(0) {
				frame, err := json.Marshal(m)
				if err != nil {
					t.Fatal(err)
				}
				if strings.Contains(string(frame), ptTyped) || strings.Contains(string(frame), "\u0441\u0442\u0430\u0440\u044b\u0439") {
					t.Errorf("DEFECT: a text in a message of the runner: %s", frame)
				}
			}
		})
	}
}

// Any program may post WM_DESTROYCLIPBOARD to the paste window, the message filter lets it through: the clipboard is
// still ours by its owner, so the old text comes back, and the log is not told that the text is gone.
func TestWindowsPasteRestoreAfterAForgedDestroyClipboard(t *testing.T) {
	other := startPasteProgram(t, "other")
	forge := func(t *testing.T, p *winPaste) {
		t.Helper()
		if win.PostMessage(p.hwnd, win.WM_DESTROYCLIPBOARD, 0, 0) == 0 {
			t.Fatal("PRECONDITION: the message is not posted")
		}
		select {
		case <-p.Lost():
		case <-time.After(2 * time.Second):
			t.Fatal("PRECONDITION: the forged message does not arrive")
		}
	}
	for _, c := range []struct {
		name   string
		before bool
	}{{"before the tries", true}, {"while it waits", false}} {
		t.Run(c.name, func(t *testing.T) {
			s, b := ptRestoreRun(t, other, []uint32{uint32(other.cmd.Process.Pid)}, 100*time.Millisecond)
			var early []func(*winPaste)
			if c.before {
				early = append(early, func(p *winPaste) { forge(t, p) })
			}
			h := ptPasteHeld(t, s, b, early...)
			if left, _ := h.result["text_left"].(bool); !left {
				t.Errorf("DEFECT: text_left = %v, want true: the text was read and is still there", h.result["text_left"])
			}
			if !c.before {
				forge(t, h.window)
			}
			// some tries: nothing to wait for but that nothing comes
			time.Sleep(500 * time.Millisecond)
			if i := s.pipe.first(h.mark, "paste_restore"); i >= 0 {
				t.Fatalf("DEFECT: a later result while the clipboard is held: %v", s.pipe.since(i))
			}
			if !h.window.Left() {
				t.Error("DEFECT: Left is false and the text is on the clipboard")
			}
			s.tell(t, s.other, "unlock")
			ptRestored(t, s, h, link.PasteRestored)
			wantClipboard(t, "after the release", ptOld, true)
		})
	}
}

// What anybody else does with the clipboard while a restore waits. No timer try comes in between: an hour apart.
func TestWindowsPasteRestoreAndTheOtherUsers(t *testing.T) {
	other := startPasteProgram(t, "other")

	// `other` may be given the text and reads it when it takes the clipboard: the text is left there until it is emptied,
	// and ptRestored wants no text_left after that.
	targets := []uint32{uint32(other.cmd.Process.Pid)}
	held := func(t *testing.T) (*ptScene, ptHeldPaste) {
		t.Helper()
		s, b := ptRestoreRun(t, other, targets, time.Hour)
		h := ptPasteHeld(t, s, b)
		if left, _ := h.result["text_left"].(bool); !left {
			t.Errorf("DEFECT: text_left = %v, want true: the text was read", h.result["text_left"])
		}
		return s, h
	}

	t.Run("another program sets the same string", func(t *testing.T) {
		s, h := held(t)
		s.tell(t, s.other, "unlock")
		s.setText(t, "set", ptTyped)
		ptRestored(t, s, h, link.PasteChangedByOther)
		wantClipboard(t, "after the change of another", ptTyped, false)
	})

	t.Run("the clipboard is read", func(t *testing.T) {
		s, b := ptRestoreRun(t, other, nil, time.Hour)
		h := ptPasteHeld(t, s, b)
		get := func() (map[string]any, int) {
			mark := s.pipe.mark()
			s.pipe.send(t, map[string]any{"t": "clip_get"})
			s.pipe.await(t, mark, "clip", 10*time.Second)
			at := s.pipe.first(mark, "clip")
			return s.pipe.since(at)[0], at
		}
		if m, _ := get(); m["error"] != link.PasteBusy {
			t.Errorf("DEFECT: clip_get while it is held: %v, want busy", m)
		}
		if i := s.pipe.first(h.mark, "paste_restore"); i >= 0 {
			t.Fatalf("DEFECT: a later result while the clipboard is held: %v", s.pipe.since(i))
		}
		s.tell(t, s.other, "unlock")
		var clip map[string]any
		at := 0
		// a program that watches the clipboard may have it open right after the restore
		if !waitFor(5*time.Second, func() bool { clip, at = get(); return clip["error"] != link.PasteBusy }) {
			t.Fatalf("DEFECT: clip_get stays busy: %v", clip)
		}
		if clip["text"] != ptOld {
			t.Errorf("DEFECT: clip_get after the release: %v, want the old text", clip)
		}
		if i := s.pipe.first(h.mark, "paste_restore"); i < 0 || i > at {
			t.Errorf("DEFECT: the later result is at %d, the clip at %d: want the restore first", i, at)
		}
		ptRestored(t, s, h, link.PasteRestored)
		wantClipboard(t, "after clip_get", ptOld, true)
	})

	t.Run("the clipboard is set", func(t *testing.T) {
		const text = "invented replacement"
		s, h := held(t)
		s.tell(t, s.other, "unlock")
		// a set that a watcher of the clipboard keeps out replaces nothing and is sent again
		var res map[string]any
		mark := 0
		for i := 0; i < 5; i++ {
			mark = s.pipe.mark()
			s.pipe.send(t, map[string]any{"t": "clip_set", "req": "set-" + strconv.Itoa(i), "text": text})
			res = s.pipe.await(t, mark, "clip_set_result", 10*time.Second)
			if res["error"] != link.PasteClipboardBusy {
				break
			}
		}
		if res["error"] != nil {
			t.Fatalf("DEFECT: clip_set after the release: %v", res)
		}
		if at, i := s.pipe.first(mark, "clip_set_result"), s.pipe.first(h.mark, "paste_restore"); i < 0 || i > at {
			t.Errorf("DEFECT: the later result is at %d, the clip_set_result at %d: want the restore first", i, at)
		}
		ptRestored(t, s, h, link.PasteRestoreReplaced)
		wantClipboard(t, "after clip_set", text, false)
	})
}

// A WM_DESTROY that somebody posts ends the window's loop while a restore waits. The restore gives up, and the window
// does not stay as an owner that answers nothing: the desktop worker answers afterwards.
func TestWindowsPasteRestoreAfterAPostedDestroy(t *testing.T) {
	other := startPasteProgram(t, "other")
	s, b := ptRestoreRun(t, other, nil, time.Hour)
	h := ptPasteHeld(t, s, b)
	if win.PostMessage(h.window.hwnd, win.WM_DESTROY, 0, 0) == 0 {
		t.Fatal("PRECONDITION: the message is not posted")
	}
	ptRestored(t, s, h, link.PasteChangedByOther)
	s.tell(t, s.other, "unlock")
	mark := s.pipe.mark()
	s.pipe.send(t, map[string]any{"t": "clip_get"})
	s.pipe.await(t, mark, "clip", 10*time.Second)
}

// ptOwnPaste is a paste window of the test's own with the text on the clipboard, as BeginPaste leaves it after ctrl+v.
// The caller keeps its goroutine on one thread.
func ptOwnPaste(t *testing.T, targets []uint32) *winPaste {
	t.Helper()
	p := newWinPaste(targets, utf16.Encode([]rune(ptTyped)))
	if !p.show() {
		t.Fatal("no paste window")
	}
	t.Cleanup(p.End)
	if changed, code := p.put(); !changed || code != "" {
		t.Fatalf("PRECONDITION: put = %v, %q", changed, code)
	}
	p.serving.Store(true)
	p.sending.Store(true)
	return p
}

// ptPutBackKept is PutBack after Keep: a try does not wait for a clipboard that a watcher has open for a moment.
func ptPutBackKept(p *winPaste) (word string) {
	waitFor(3*time.Second, func() bool { word = p.PutBack(); return word != link.PasteNotRestored })
	return word
}

func TestWindowsPasteKeepGivesTheTextToNobody(t *testing.T) {
	s := &ptScene{other: startPasteProgram(t, "other")}
	targets := []uint32{uint32(s.other.cmd.Process.Pid)} // who could read it before Keep
	take := func(how ...string) string {
		t.Helper()
		mark := s.tell(t, s.other, "take", how...)
		return s.want(t, s.other, mark, "got take ")
	}

	t.Run("not read before", func(t *testing.T) {
		runtime.LockOSThread() // the clipboard is opened and closed by one thread
		defer runtime.UnlockOSThread()
		s.setText(t, "set", ptOld)
		p := ptOwnPaste(t, targets)
		if !p.Keep() {
			t.Fatal("DEFECT: Keep of a living window is false")
		}
		for _, how := range [][]string{{"window"}, nil} {
			if got := take(how...); got != "got take none" {
				t.Errorf("DEFECT: after Keep a reader %v gets %q", how, got)
			}
		}
		if signalled(p.Read()) || p.Left() || p.text != nil {
			t.Errorf("DEFECT: after Keep: read %v, left %v, text held %v", signalled(p.Read()), p.Left(), p.text != nil)
		}
		if got := ptPutBackKept(p); got != link.PasteRestored {
			t.Fatalf("DEFECT: PutBack = %q", got)
		}
		wantClipboard(t, "after the restore", ptOld, true)
	})

	t.Run("read before", func(t *testing.T) {
		runtime.LockOSThread()
		defer runtime.UnlockOSThread()
		s.setText(t, "set", ptOld)
		p := ptOwnPaste(t, targets)
		if got, want := take("window"), "got take "+strconv.QuoteToASCII(ptTyped); got != want {
			t.Fatalf("PRECONDITION: before Keep the reader gets %q, want %q", got, want)
		}
		select {
		case <-p.Read():
		case <-time.After(2 * time.Second):
			t.Fatal("DEFECT: a read is not signalled")
		}
		if !p.Keep() {
			t.Fatal("DEFECT: Keep of a living window is false")
		}
		if !p.Left() {
			t.Error("DEFECT: rendered text is on the clipboard and Left is false")
		}
		if got := ptPutBackKept(p); got != link.PasteRestored {
			t.Fatalf("DEFECT: PutBack = %q", got)
		}
		if p.Left() {
			t.Error("DEFECT: Left is true after the clipboard was emptied")
		}
		wantClipboard(t, "after the restore", ptOld, true)
	})
}

func TestWindowsPasteKeepOfAWindowThatIsGone(t *testing.T) {
	t.Run("before Keep", func(t *testing.T) {
		p := newWinPaste(nil, utf16.Encode([]rune(ptTyped)))
		if !p.show() {
			t.Fatal("no paste window")
		}
		defer p.End()
		win.SendMessage(p.hwnd, win.WM_CLOSE, 0, 0)
		began := time.Now()
		if p.Keep() {
			t.Error("DEFECT: Keep of a window that is gone is true")
		}
		if d := time.Since(began); d > time.Second {
			t.Errorf("DEFECT: Keep of a window that is gone took %v", d)
		}
	})

	t.Run("after Keep", func(t *testing.T) {
		runtime.LockOSThread() // the clipboard is opened and closed by one thread
		defer runtime.UnlockOSThread()
		ptClipboard(t, pasteUnicode(utf16.Encode([]rune("old text"))))
		defer ptClipboard(t, 0)
		p := ptOwnPaste(t, nil)
		if !p.Keep() {
			t.Fatal("DEFECT: Keep of a living window is false")
		}
		win.SendMessage(p.hwnd, win.WM_CLOSE, 0, 0)
		select {
		case <-p.Lost():
		case <-time.After(2 * time.Second):
			t.Fatal("DEFECT: a destroyed window does not count as lost")
		}
		if got := p.PutBack(); got != link.PasteChangedByOther {
			t.Errorf("DEFECT: PutBack = %q, want changed_by_other", got)
		}
	})
}

// A try of a restore that waits is on the one thread that also does input and capture: it does not sleep there.
func TestWindowsPasteWaitingTryDoesNotSleep(t *testing.T) {
	runtime.LockOSThread()
	defer runtime.UnlockOSThread()
	s := &ptScene{other: startPasteProgram(t, "other")}
	s.setText(t, "set", ptOld)
	p := ptOwnPaste(t, nil)
	if !p.Keep() {
		t.Fatal("DEFECT: Keep of a living window is false")
	}
	mark := s.tell(t, s.other, "lock")
	s.want(t, s.other, mark, "locked ")
	defer s.tell(t, s.other, "unlock")
	fastest := time.Hour
	for range 10 {
		began := time.Now()
		word := p.PutBack()
		fastest = min(fastest, time.Since(began))
		if word != link.PasteNotRestored {
			t.Fatalf("DEFECT: PutBack = %q while the clipboard is held", word)
		}
	}
	if fastest >= 60*time.Millisecond {
		t.Errorf("DEFECT: the fastest of 10 tries took %v", fastest)
	}
}
