// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build !windows

package helper

import (
	"context"
	"encoding/json"
	"errors"
	"image"
	"net"
	"slices"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/abt-nz/it-support/daemon/core/link"
)

// A whole run of a helper of the service: the runner over a pipe, its windows in a scripted window process
// (winhost_test.go), and a desktop that records what is performed on it.
//
// What these tests hold: from the moment the window process is gone nothing new is performed, and no end of it is a
// permission.

// wrDesk is the part of a backend without windows. It records every call that does something on the PC, and can hold
// the desktop worker inside one of them, so that what is queued behind it runs only when the test says.
type wrDesk struct {
	Backend

	mu    sync.Mutex
	calls []string
	hold  string // the next call of this name waits for release

	held    chan struct{} // closed once the call is inside
	release chan struct{}
	once    sync.Once
}

func (d *wrDesk) note(call string) {
	d.mu.Lock()
	d.calls = append(d.calls, call)
	wait := call == d.hold
	if wait {
		d.hold = ""
	}
	d.mu.Unlock()
	if wait {
		close(d.held)
		<-d.release
	}
}

func (d *wrDesk) holdNext(call string) {
	d.mu.Lock()
	defer d.mu.Unlock()
	d.hold = call
}

func (d *wrDesk) letGo() { d.once.Do(func() { close(d.release) }) }

func (d *wrDesk) since(mark int) []string {
	d.mu.Lock()
	defer d.mu.Unlock()
	return slices.Clone(d.calls[mark:])
}

func (d *wrDesk) mark() int {
	d.mu.Lock()
	defer d.mu.Unlock()
	return len(d.calls)
}

func (d *wrDesk) count(call string) (n int) {
	for _, c := range d.since(0) {
		if c == call {
			n++
		}
	}
	return n
}

func (d *wrDesk) CaptureMonitor(m int) (*image.RGBA, error) {
	d.note("capture")
	return d.Backend.CaptureMonitor(m)
}

func (d *wrDesk) SendInputEvents(evs []ResolvedInputEvent) error {
	for _, ev := range evs {
		switch {
		case ev.Kind == "key" && ev.KeyDown:
			d.note("key-down")
		case ev.Kind == "key":
			d.note("key-up")
		default:
			d.note(ev.Kind)
		}
	}
	return nil
}

func (d *wrDesk) CursorPos() (int, int, error) {
	d.note("cursor")
	return 1, 2, nil
}

func (d *wrDesk) GetClipboardText() (string, error) {
	d.note("clip_get")
	return "from-pc", nil
}

func (d *wrDesk) SetClipboardText(string) error {
	d.note("clip_set")
	return nil
}

// BeginPaste stands for the real one: it notes what it would change, then asks for its ctrl+v.
func (d *wrDesk) BeginPaste(_ []uint16, _ time.Time, send func(func() error) (bool, error)) (PasteRun, string) {
	d.note("paste_begin")
	_, _ = send(func() error {
		d.note("ctrl+v")
		return nil
	})
	read := make(chan struct{})
	close(read)
	return &wrPaste{d: d, read: read}, ""
}

type wrPaste struct {
	d    *wrDesk
	read chan struct{}
}

func (p *wrPaste) Read() <-chan struct{} { return p.read }
func (p *wrPaste) Lost() <-chan struct{} { return nil }
func (p *wrPaste) Asked() string         { return "" }
func (p *wrPaste) Reader() string        { return "" }
func (p *wrPaste) Keep() bool            { return false }
func (p *wrPaste) Left() bool            { return false }
func (p *wrPaste) End()                  {}
func (p *wrPaste) PutBack() string {
	p.d.note("put_back")
	return link.PasteRestored
}

// wrDeskLevel puts the methods of the desk one level below the host's, so that the host's window methods are the
// backend's, as they are in the backend of the service.
type wrDeskLevel struct{ *wrDesk }

type wrBackend struct {
	wrDeskLevel
	*windowHost
}

var (
	_ Backend      = wrBackend{}
	_ Paster       = wrBackend{}
	_ WindowsEnder = wrBackend{}
)

func newWrDesk() *wrDesk {
	return &wrDesk{Backend: newBackend(), held: make(chan struct{}), release: make(chan struct{})}
}

// wrRig is the service's side of one run.
type wrRig struct {
	t *testing.T
	d *wrDesk
	r *runner // nil when the run is the service's own entry (runService)

	svc net.Conn

	mu    sync.Mutex
	got   []map[string]any
	taken map[string]int // by type: how many await has given out

	closed chan struct{} // the helper closed the pipe
	done   chan struct{} // the run returned
	err    error         // of the run, read after done
}

// wrRun starts a run over host. With asService it goes through runService, as the helper of the service does.
func wrRun(t *testing.T, host *windowHost, asService bool) *wrRig {
	t.Helper()
	svc, helperEnd := net.Pipe()
	ctx, cancel := context.WithCancel(context.Background())
	g := &wrRig{t: t, d: newWrDesk(), svc: svc, taken: map[string]int{}, closed: make(chan struct{}),
		done: make(chan struct{})}
	backend := wrBackend{wrDeskLevel{g.d}, host}
	if !asService {
		g.r = &runner{conn: &safeConn{c: helperEnd}, backend: backend, sessionID: "t1",
			pasteT: pasteTimes{read: 50 * time.Millisecond, settle: time.Millisecond, unverified: time.Millisecond}}
	}
	go func() {
		defer close(g.done)
		if asService {
			g.err = runService(ctx, helperEnd, "t1", backend)
		} else {
			g.err = g.r.run(ctx)
		}
	}()
	go func() {
		defer close(g.closed)
		for {
			kind, payload, err := ReadFrame(svc)
			if err != nil {
				return
			}
			m := map[string]any{"t": "binary"}
			if kind == frameKindJSON {
				m = nil
				if json.Unmarshal(payload, &m) != nil {
					continue
				}
			}
			g.mu.Lock()
			g.got = append(g.got, m)
			g.mu.Unlock()
		}
	}()
	t.Cleanup(func() {
		g.d.letGo()
		cancel()
		_ = svc.Close()
		select {
		case <-g.done:
		case <-time.After(5 * time.Second):
			t.Error("the run did not end")
		}
	})
	g.await("hello")
	return g
}

// wrStart is a run with a ready window process.
func wrStart(t *testing.T, asService bool) (*wrRig, *whPeer) {
	t.Helper()
	p := whStart(t, whReady)
	if err := p.h.Err(); err != nil {
		t.Fatal(err)
	}
	return wrRun(t, p.h, asService), p
}

func (g *wrRig) send(v any) {
	g.t.Helper()
	_ = g.svc.SetWriteDeadline(time.Now().Add(3 * time.Second))
	if err := WriteJSON(g.svc, v); err != nil {
		g.t.Fatalf("send: %v", err)
	}
}

func (g *wrRig) frames(typ string) (out []map[string]any) {
	g.mu.Lock()
	defer g.mu.Unlock()
	for _, m := range g.got {
		if m["t"] == typ {
			out = append(out, m)
		}
	}
	return out
}

// await is the oldest frame of this type that it has not given out yet.
func (g *wrRig) await(typ string) map[string]any {
	g.t.Helper()
	var m map[string]any
	g.wait("a "+typ, func() bool {
		if all := g.frames(typ); len(all) > g.taken[typ] {
			m = all[g.taken[typ]]
			g.taken[typ]++
			return true
		}
		return false
	})
	return m
}

func (g *wrRig) wait(what string, cond func() bool) {
	g.t.Helper()
	if !wrUntil(3*time.Second, cond) {
		g.t.Fatalf("timed out waiting for %s; calls %q", what, g.d.since(0))
	}
}

// wrUntil polls cond until it holds or d has passed.
func wrUntil(d time.Duration, cond func() bool) bool {
	for end := time.Now().Add(d); time.Now().Before(end); time.Sleep(time.Millisecond) {
		if cond() {
			return true
		}
	}
	return cond()
}

// queued waits until n jobs stand behind the one that holds the desktop worker.
func (g *wrRig) queued(n int) {
	g.t.Helper()
	g.wait("jobs in the queue", func() bool { return len(g.r.desk.jobs) == n })
}

// show confirms an indicator in the window of the number window.
func (g *wrRig) show(p *whPeer, window uint32) uint32 {
	g.t.Helper()
	g.send(IndicatorShowMsg{T: "indicator_show", Operator: "Ann", Kind: "manual"})
	m := whNext[winIndicatorShow](p)
	p.set(window, whGood)
	p.send(&winIndicatorShown{T: "indicator_shown", N: m.N, Window: window})
	if st := g.await("indicator_state"); st["shown"] != true {
		g.t.Fatalf("not shown: %v", st)
	}
	return m.N
}

func (g *wrRig) input(ev ...map[string]any) { g.send(map[string]any{"t": "input", "ev": ev}) }

// pipeClosed wants the helper to close the pipe.
func (g *wrRig) pipeClosed(within time.Duration) {
	g.t.Helper()
	select {
	case <-g.closed:
	case <-time.After(within):
		g.t.Fatalf("the helper does not close the pipe within %v", within)
	}
}

func (g *wrRig) returned() error {
	g.t.Helper()
	select {
	case <-g.done:
	case <-time.After(5 * time.Second):
		g.t.Fatal("the run does not return")
	}
	return g.err
}

// die is the window process ending by itself.
func (p *whPeer) die() {
	_ = p.toHost.Close()
	p.exited()
}

const wrTransfer = "00000000-0000-0000-0000-000000000001"

// heldJobs holds the desktop worker in a clipboard read and queues behind it everything that does something on the PC:
// a picture of a stream, input with a release of a held key among it, a screenshot, a clipboard read and, last, a
// clipboard write, which the reader of the pipe waits for. The run cannot end before all of them have had their turn.
func (g *wrRig) heldJobs() {
	g.t.Helper()
	g.input(map[string]any{"k": "key", "code": "ShiftLeft", "down": true})
	g.wait("the key to go down", func() bool { return g.d.count("key-down") == 1 })
	g.d.holdNext("clip_get")
	g.send(map[string]any{"t": "clip_get", "req": "held"})
	select {
	case <-g.d.held:
	case <-time.After(3 * time.Second):
		g.t.Fatal("the worker is not held")
	}
	g.send(map[string]any{"t": "stream_start", "monitor": 0, "fps_max": 15, "quality": 60})
	g.queued(1)
	g.input(moveMsg, downMsg, keyMsg("KeyA", true), map[string]any{"k": "text", "s": "x"}, keyMsg("ShiftLeft", false))
	g.queued(2)
	g.send(ScreenshotMsg{T: "screenshot", Monitor: 0, TransferID: wrTransfer})
	g.queued(3)
	g.send(map[string]any{"t": "clip_get", "req": "queued"})
	g.queued(4)
	g.send(map[string]any{"t": "clip_set", "req": "set", "text": "new"})
	g.queued(5)
}

// wrQueuedWork is what the queued jobs do when nothing stops them.
var wrQueuedWork = map[string]int{"capture": 2, "move": 1, "down": 1, "key-down": 1, "text": 1, "key-up": 1,
	"clip_get": 1, "clip_set": 1}

func wrDid(calls []string) bool {
	n := map[string]int{}
	for _, c := range calls {
		n[c]++
	}
	for call, want := range wrQueuedWork {
		if n[call] < want {
			return false
		}
	}
	return true
}

func TestNothingNewAfterTheWindowsEnded(t *testing.T) {
	// The control: the same queue does all of its work while the window process lives.
	t.Run("control: the windows stay", func(t *testing.T) {
		g, p := wrStart(t, false)
		g.show(p, 20)
		g.heldJobs()
		mark := g.d.mark()
		g.d.letGo()
		g.wait("the queued work", func() bool { return wrDid(g.d.since(mark)) })
	})

	t.Run("a stream, input, a screenshot and the clipboard", func(t *testing.T) {
		g, p := wrStart(t, false)
		g.show(p, 20)
		g.heldJobs()
		p.die()
		whClosed(t, p.h.dead) // the runner was told
		// the pipe is closed while the desktop worker is still busy: closing it waits for nothing
		g.pipeClosed(time.Second)
		mark := g.d.mark()
		g.d.letGo()
		g.returned()
		if got := g.d.since(mark); !slices.Equal(got, []string{"key-up"}) {
			t.Errorf("performed after the windows ended: %q, want the release of the held key alone", got)
		}
		if st := g.frames("indicator_state"); len(st) != 1 {
			t.Errorf("indicator_state %v: nothing is said about the indicator of windows that ended", st)
		}
		if res := g.frames("consent_result"); len(res) != 0 {
			t.Errorf("consent_result %v", res)
		}
	})

	paste := func(g *wrRig) {
		g.send(map[string]any{"t": "paste", "req": "p1", "text": "abc",
			"expires": time.Now().Add(time.Minute).UnixMilli()})
	}
	for _, c := range []struct {
		name   string
		holdIn string   // where the desktop worker is when the process ends
		want   []string // performed after that
	}{
		{"a queued paste", "clip_get", nil},
		{"a paste between its clipboard and its ctrl+v", "paste_begin", []string{"put_back"}},
	} {
		start := func(t *testing.T) (*wrRig, *whPeer) {
			g, p := wrStart(t, false)
			g.show(p, 20)
			g.d.holdNext(c.holdIn)
			if c.holdIn == "clip_get" {
				g.send(map[string]any{"t": "clip_get", "req": "held"})
			} else {
				paste(g)
			}
			select {
			case <-g.d.held:
			case <-time.After(3 * time.Second):
				t.Fatal("the worker is not held")
			}
			if c.holdIn == "clip_get" {
				paste(g)
				g.queued(1)
			}
			return g, p
		}
		t.Run("control: "+c.name, func(t *testing.T) {
			g, _ := start(t)
			g.d.letGo()
			g.wait("the ctrl+v", func() bool { return g.d.count("ctrl+v") == 1 })
			g.await("paste_result")
		})
		t.Run(c.name, func(t *testing.T) {
			g, p := start(t)
			p.die()
			whClosed(t, p.h.dead) // the runner was told
			g.pipeClosed(time.Second)
			mark := g.d.mark()
			g.d.letGo()
			g.returned()
			if got := g.d.since(mark); !slices.Equal(got, c.want) {
				t.Errorf("performed after the windows ended: %q, want %q", got, c.want)
			}
			if n := g.d.count("ctrl+v"); n != 0 {
				t.Errorf("%d ctrl+v", n)
			}
		})
	}
}

// A paste that was queued before the end of the windows may have its turn while the run's context still lives, as
// with broken windows until the loss of the indicator is told.
func TestNoPasteOnceTheRunIsOver(t *testing.T) {
	for name, c := range map[string]struct {
		over  bool
		calls []string
		error any
	}{
		"control":         {false, []string{"paste_begin", "ctrl+v", "put_back"}, nil},
		"the run is over": {true, nil, link.PasteBusy},
	} {
		t.Run(name, func(t *testing.T) {
			svc, helperEnd := net.Pipe()
			defer func() { _ = svc.Close() }()
			_ = svc.SetReadDeadline(time.Now().Add(3 * time.Second))
			d := newWrDesk()
			r := &runner{conn: &safeConn{c: helperEnd}, backend: wrDeskLevel{d},
				pasteT: pasteTimes{read: 50 * time.Millisecond, settle: time.Millisecond, unverified: time.Millisecond}}
			r.over.Store(c.over)
			go r.handlePaste(context.Background(), // no desktop worker: its jobs run here
				PasteMsg{Req: "p1", Text: "abc", Expires: time.Now().Add(time.Minute).UnixMilli()})
			_, payload, err := ReadFrame(svc)
			if err != nil {
				t.Fatal(err)
			}
			var res map[string]any
			if err := json.Unmarshal(payload, &res); err != nil {
				t.Fatal(err)
			}
			r.pasteWG.Wait()
			if res["t"] != "paste_result" || res["error"] != c.error {
				t.Errorf("%v, want the error %v", res, c.error)
			}
			if got := d.since(0); !slices.Equal(got, c.calls) {
				t.Errorf("performed: %q, want %q", got, c.calls)
			}
		})
	}
}

func TestWindowsThatEndDuringAShow(t *testing.T) {
	// The control: the same show, with the process alive, is confirmed.
	t.Run("control", func(t *testing.T) {
		g, p := wrStart(t, false)
		g.show(p, 20)
		g.wait("the indicator to be up", func() bool { return g.r.indicatorUp.Load() })
	})
	for name, claimed := range map[string]bool{"before an answer": false, "claimed, not yet seen standing": true} {
		t.Run(name, func(t *testing.T) {
			g, p := wrStart(t, false)
			g.send(IndicatorShowMsg{T: "indicator_show", Operator: "Ann", Kind: "manual"})
			m := whNext[winIndicatorShow](p)
			if claimed {
				p.send(&winIndicatorShown{T: "indicator_shown", N: m.N, Window: 20})
				p.settle()
			}
			p.die()
			g.pipeClosed(3 * time.Second)
			g.returned()
			if st := g.frames("indicator_state"); len(st) != 0 {
				t.Errorf("indicator_state %v: neither shown nor not shown is to be said", st)
			}
			if g.r.indicatorUp.Load() {
				t.Error("the indicator counts as up")
			}
		})
	}
}

var wrConsent = map[string]any{"t": "consent_request", "operator": "Bob", "mode": "ask", "kind": "manual",
	"timeout_s": 60, "join": true}

func TestWindowsThatEndDuringAPrompt(t *testing.T) {
	// ask puts a prompt up during a session and returns its number.
	ask := func(t *testing.T) (*wrRig, *whPeer, uint32) {
		g, p := wrStart(t, false)
		g.show(p, 20)
		g.send(wrConsent)
		return g, p, whNext[winPromptOpen](p).N
	}
	t.Run("control: an answered prompt is granted", func(t *testing.T) {
		g, p, n := ask(t)
		p.set(10, whGood)
		p.shown(n, 10)
		p.answer(n, true)
		if res := g.await("consent_result"); res["result"] != "granted" {
			t.Fatalf("consent_result %v", res)
		}
	})
	t.Run("before an answer", func(t *testing.T) {
		g, p, n := ask(t)
		p.set(10, whGood)
		p.shown(n, 10)
		p.settle()
		p.die()
		g.pipeClosed(3 * time.Second)
		g.returned()
		if res := g.frames("consent_result"); len(res) != 0 {
			t.Errorf("consent_result %v: a prompt whose windows ended gets none", res)
		}
		if st := g.frames("indicator_state"); len(st) != 1 {
			t.Errorf("indicator_state %v", st)
		}
	})
	t.Run("an Allow of a window that is gone", func(t *testing.T) {
		g, p, n := ask(t)
		p.set(10, whGood)
		p.shown(n, 10)
		p.settle()
		p.remove(10)
		p.answer(n, true)
		p.die()
		g.pipeClosed(3 * time.Second)
		g.returned()
		for _, res := range g.frames("consent_result") {
			if res["result"] == "granted" {
				t.Errorf("consent_result %v", res)
			}
		}
	})
}

// The PC user's Abort, read just before the windows ended, reaches the service: it is written before the pipe closes.
// The two come close together, hence the repeats.
func TestAbortBeforeTheWindowsEnded(t *testing.T) {
	for range 20 {
		g, p := wrStart(t, false)
		n := g.show(p, 20)
		p.send(&winAbort{T: "abort", N: n})
		p.die()
		g.pipeClosed(3 * time.Second)
		g.returned()
		if len(g.frames("abort")) == 0 {
			t.Fatal("the pipe closed without the abort")
		}
		if st := g.frames("indicator_state"); len(st) != 1 {
			t.Fatalf("indicator_state %v", st)
		}
	}
}

// wrNotShown wants the indicator reported lost with the reason of the window process, and no abort.
func wrNotShown(t *testing.T, g *wrRig) {
	t.Helper()
	st := g.await("indicator_state")
	if why, _ := st["error"].(string); st["shown"] != false || !strings.Contains(why, "window process: ") {
		t.Errorf("indicator_state %v, want shown:false with why", st)
	}
	if a := g.frames("abort"); len(a) != 0 {
		t.Errorf("abort %v: the PC user did not end the session", a)
	}
}

func TestBrokenWindowsEndTheSession(t *testing.T) {
	wantWindowsError := func(t *testing.T, err error) {
		t.Helper()
		var w *WindowsError
		if !errors.As(err, &w) {
			t.Errorf("the run returns %v, want a *WindowsError", err)
		}
	}
	for name, breaks := range map[string]func(p *whPeer){
		"a number that was never given": func(p *whPeer) { p.answer(99, false) },
		"a frame that is none":          func(p *whPeer) { _, _ = p.toHost.Write([]byte("this is not a frame")) },
	} {
		t.Run(name, func(t *testing.T) {
			g, p := wrStart(t, true)
			g.show(p, 20)
			breaks(p)
			wrNotShown(t, g)
			g.pipeClosed(3 * time.Second)
			wantWindowsError(t, g.returned())
			if p.kills.Load() == 0 {
				t.Error("the process was not ended")
			}
		})
	}

	t.Run("during a prompt", func(t *testing.T) {
		g, p := wrStart(t, true)
		g.show(p, 20)
		g.send(wrConsent)
		n := whNext[winPromptOpen](p).N
		p.answer(n, true) // an Allow of a prompt that was never shown
		wrNotShown(t, g)
		g.pipeClosed(3 * time.Second)
		wantWindowsError(t, g.returned())
		for _, res := range g.frames("consent_result") {
			if res["result"] != "denied" {
				t.Errorf("consent_result %v", res)
			}
		}
	})

	t.Run("with work queued", func(t *testing.T) {
		g, p := wrStart(t, false)
		g.show(p, 20)
		g.heldJobs()
		p.answer(99, false)
		whClosed(t, p.h.dead)
		wrNotShown(t, g)
		mark := g.d.mark()
		g.d.letGo()
		g.returned()
		if got := g.d.since(mark); !slices.Equal(got, []string{"key-up"}) {
			t.Errorf("performed after the windows broke: %q, want the release of the held key alone", got)
		}
	})
}

// A window process that did not start: the helper still says hello and refuses what is asked of it, with the reason.
func TestFailedWindowStart(t *testing.T) {
	const why = "CreateProcess: win32 error 5"
	g := wrRun(t, failedWindowHost(errors.New(why)), true) // wrRun wants the hello
	g.send(wrConsent)
	if res := g.await("consent_result"); res["result"] != "denied" {
		t.Fatalf("consent_result %v", res)
	}
	g.send(IndicatorShowMsg{T: "indicator_show", Operator: "Ann", Kind: "manual"})
	st := g.await("indicator_state")
	if msg, _ := st["error"].(string); st["shown"] != false || !strings.Contains(msg, why) {
		t.Errorf("indicator_state %v, want shown:false with %q", st, why)
	}
	err := g.returned()
	var w *WindowsError
	if !errors.As(err, &w) || !strings.Contains(err.Error(), why) {
		t.Errorf("the run returns %v, want a *WindowsError with %q", err, why)
	}
	if got := g.d.since(0); len(got) != 0 {
		t.Errorf("performed: %q", got)
	}
}

// The answer of a prompt is not held up by a prompt that is still on the screen; remote input is, until the helper
// itself sees it gone.
func TestConsentResultComesBeforeTheGateOpens(t *testing.T) {
	g, p := wrStart(t, false)
	g.show(p, 20)
	g.send(wrConsent)
	n := whNext[winPromptOpen](p).N
	p.set(10, whGood)
	p.shown(n, 10)
	p.answer(n, true)
	if res := g.await("consent_result"); res["result"] != "granted" {
		t.Fatalf("consent_result %v", res)
	}
	whNext[winPromptClose](p)
	// pressed sends a click and returns once the desktop worker is through with it: the clipboard is read behind it.
	pressed := func() bool {
		before := g.d.count("down")
		g.input(downMsg, upMsg)
		g.send(map[string]any{"t": "clip_get", "req": "after"})
		g.await("clip")
		return g.d.count("down") > before
	}
	if pressed() {
		t.Fatal("input reaches the PC while the prompt is visible")
	}
	p.closed(n) // its word alone does not open the gate
	p.settle()
	for range 20 { // many looks of the helper go by; the end of the test shows that an open gate is seen
		if pressed() {
			t.Fatal("input reaches the PC while the prompt is visible, after prompt_closed")
		}
	}
	p.remove(10)
	g.wait("input to come back", pressed)
}
