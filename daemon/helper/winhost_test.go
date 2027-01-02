// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package helper

import (
	"context"
	"errors"
	"io"
	"reflect"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/abt-nz/it-support/daemon/core/link"
)

// The helper's end of the window process, against a scripted process: the test writes its messages, says what the
// looks from outside find, and ticks by hand.

// whPeer is the scripted process.
type whPeer struct {
	t        *testing.T
	h        *windowHost
	toHost   *io.PipeWriter // what the process writes
	fromHost *io.PipeReader // what it reads
	got      chan any       // what the host sent
	done     chan struct{}  // closed: the process has exited
	exitOnce sync.Once
	kills    atomic.Int32
	mute     atomic.Bool // the process stops reading
	quit     chan struct{}
	ends     chan windowsEnd
	clock    atomic.Int64 // of the host's rate limit
	step     atomic.Int64 // it moves by this much at every reading

	mu      sync.Mutex
	windows map[uint32]standing
	screens displays
	hung    bool
}

var (
	whGood = standing{visible: true, topmost: true, monitors: 1, onMonitor: true, inside: true}
	whOps  = []IndicatorOperator{{Name: "Ann", Kind: "manual"}}
)

// whStart starts a host on a scripted process; first is what the process does at its start.
func whStart(t *testing.T, first func(p *whPeer), edit ...func(*hostTimes)) *whPeer {
	hostIn, toHost := io.Pipe()
	fromHost, hostOut := io.Pipe()
	p := &whPeer{t: t, toHost: toHost, fromHost: fromHost, got: make(chan any, 1024), done: make(chan struct{}),
		quit: make(chan struct{}), ends: make(chan windowsEnd, 8), windows: map[uint32]standing{},
		screens: displays{n: 1, w: 1920, h: 1080, dpi: 96}}
	p.step.Store(int64(time.Second))
	times := hostTimes{ready: 3 * time.Second, show: 3 * time.Second, look: time.Millisecond, gate: time.Millisecond,
		grace: 50 * time.Millisecond, exit: 300 * time.Millisecond, drain: 50 * time.Millisecond,
		now: func() time.Time { return time.Unix(1000, p.clock.Add(p.step.Load())) }}
	for _, e := range edit {
		e(&times)
	}
	proc := windowProc{in: hostIn, out: hostOut, kill: func() { p.kills.Add(1) }, done: p.done,
		exit: func() uint32 { return 3 },
		look: func(w uint32) (standing, displays, bool) {
			p.mu.Lock()
			defer p.mu.Unlock()
			st, ok := p.windows[w]
			if !ok {
				return standing{}, displays{}, false
			}
			return st, p.screens, true
		},
		othersVisible: func(except uint32) bool {
			p.mu.Lock()
			defer p.mu.Unlock()
			for w, st := range p.windows {
				if w != except && st.visible {
					return true
				}
			}
			return false
		},
		hung: func(uint32) bool {
			p.mu.Lock()
			defer p.mu.Unlock()
			return p.hung
		},
	}
	go func() {
		for {
			msg, err := readWindowMsg(fromHost, maxToWindows, toWindows)
			if err != nil {
				return
			}
			if p.mute.Load() {
				<-p.quit
				return
			}
			p.got <- msg
		}
	}()
	go first(p)
	p.h = startWindowHost(proc, times)
	t.Cleanup(func() {
		p.exited()
		p.h.Close()
		close(p.quit)
		_ = toHost.Close()
		_ = fromHost.Close()
	})
	return p
}

func whReady(p *whPeer) { p.send(&winReady{T: "ready"}) }

// newWhPeer is a host with its process ready.
func newWhPeer(t *testing.T, edit ...func(*hostTimes)) *whPeer {
	t.Helper()
	p := whStart(t, whReady, edit...)
	if err := p.h.Err(); err != nil {
		t.Fatal(err)
	}
	p.h.OnWindowsEnd(func(e windowsEnd) { p.ends <- e })
	return p
}

// send writes one message. It returns once the host has read it, or has closed its end.
func (p *whPeer) send(msg any) {
	frame, err := encodeWindowMsg(msg, maxFromWindows)
	if err != nil {
		p.t.Error(err)
		return
	}
	_, _ = p.toHost.Write(frame)
}

// settle returns once the host has handled what was sent before: the reader takes the next frame only then. The
// frame it sends may still be unhandled.
func (p *whPeer) settle() {
	p.send(&winRefused{T: "refused", Window: link.RefusedWindowPrompt, By: link.RefusedByAgent, Count: 1})
}

func (p *whPeer) next() any {
	p.t.Helper()
	select {
	case m := <-p.got:
		return m
	case <-time.After(3 * time.Second):
		p.t.Fatal("the host sent nothing")
	}
	return nil
}

func whNext[M any](p *whPeer) *M {
	p.t.Helper()
	got := p.next()
	m, ok := got.(*M)
	if !ok {
		p.t.Fatalf("the host sent %#v", got)
	}
	return m
}

func (p *whPeer) exited() { p.exitOnce.Do(func() { close(p.done) }) }

func (p *whPeer) set(w uint32, st standing) {
	p.mu.Lock()
	defer p.mu.Unlock()
	p.windows[w] = st
}

func (p *whPeer) remove(w uint32) {
	p.mu.Lock()
	defer p.mu.Unlock()
	delete(p.windows, w)
}

func (p *whPeer) setHung() {
	p.mu.Lock()
	defer p.mu.Unlock()
	p.hung = true
}

func (p *whPeer) otherScreens() {
	p.mu.Lock()
	defer p.mu.Unlock()
	p.screens.n++
}

func (p *whPeer) showAsync() <-chan error {
	result := make(chan error, 1)
	go func() { result <- p.h.ShowIndicator(whOps) }()
	return result
}

func (p *whPeer) result(ch <-chan error) error {
	p.t.Helper()
	select {
	case err := <-ch:
		return err
	case <-time.After(5 * time.Second):
		p.t.Fatal("ShowIndicator did not return")
	}
	return nil
}

// show brings the indicator up as window and returns the number of the show.
func (p *whPeer) show(window uint32) uint32 {
	p.t.Helper()
	result := p.showAsync()
	m := whNext[winIndicatorShow](p)
	p.set(window, whGood)
	p.send(&winIndicatorShown{T: "indicator_shown", N: m.N, Window: window})
	if err := p.result(result); err != nil {
		p.t.Fatal(err)
	}
	return m.N
}

func (p *whPeer) shown(n, window uint32) {
	p.send(&winPromptShown{T: "prompt_shown", N: n, Window: window})
}

func (p *whPeer) answer(n uint32, allow bool) {
	p.send(&winPromptAnswer{T: "prompt_answer", N: n, Allow: allow})
}

func (p *whPeer) closed(n uint32) { p.send(&winPromptClosed{T: "prompt_closed", N: n}) }

// prompt opens a prompt; window is reported as shown, 0: nothing is.
func (p *whPeer) prompt(window uint32) (*ConsentCountdown, uint32) {
	p.t.Helper()
	countdown := NewConsentCountdown()
	p.h.ShowConsentDialog(wsRequest, countdown)
	m := whNext[winPromptOpen](p)
	if window != 0 {
		p.set(window, whGood)
		p.shown(m.N, window)
		p.settle()
	}
	return countdown, m.N
}

// round is one tick and the answers to its ping.
func (p *whPeer) round(held, beat bool) {
	p.t.Helper()
	p.h.tick()
	m := whNext[winPing](p)
	p.send(&winPong{T: "pong", N: m.N, Held: held})
	if beat {
		p.send(&winBeat{T: "beat", N: m.N})
	}
	p.settle()
}

func (p *whPeer) rounds(n int, held, beat bool) {
	p.t.Helper()
	for range n {
		p.round(held, beat)
	}
}

func (p *whPeer) running() {
	p.t.Helper()
	p.h.mu.Lock()
	stopped, end := p.h.stopped, p.h.end
	p.h.mu.Unlock()
	if stopped {
		p.t.Fatalf("the host stopped: %+v", end)
	}
}

// ended waits until the runner is told and the host has stopped.
func (p *whPeer) ended(byItself bool) windowsEnd {
	p.t.Helper()
	select {
	case e := <-p.ends:
		if e.ended != byItself {
			p.t.Fatalf("ended %t: %v", e.ended, e.err)
		}
		whClosed(p.t, p.h.dead)
		return e
	case <-time.After(3 * time.Second):
		p.t.Fatal("the host did not stop")
	}
	return windowsEnd{}
}

func (p *whPeer) dropped() int {
	p.h.mu.Lock()
	defer p.h.mu.Unlock()
	return p.h.dropped
}

func (p *whPeer) noLoss() {
	p.t.Helper()
	select {
	case err := <-p.h.IndicatorLost():
		p.t.Fatalf("a loss: %v", err)
	default:
	}
}

func (p *whPeer) loss() error {
	p.t.Helper()
	select {
	case err := <-p.h.IndicatorLost():
		return err
	default:
		p.t.Fatal("no loss was offered")
	}
	return nil
}

// whVerdict is what the countdown was resolved with, "" while it is not.
func whVerdict(c *ConsentCountdown) ConsentResult {
	select {
	case r := <-c.decision:
		c.decision <- r
		return r
	default:
		return ""
	}
}

func whWant(t *testing.T, c *ConsentCountdown, want ConsentResult) {
	t.Helper()
	for deadline := time.Now().Add(3 * time.Second); whVerdict(c) == "" && want != "" && time.Now().Before(deadline); {
		time.Sleep(time.Millisecond)
	}
	if got := whVerdict(c); got != want {
		t.Fatalf("verdict %q, want %q", got, want)
	}
}

func whClosed(t *testing.T, ch <-chan struct{}) {
	t.Helper()
	select {
	case <-ch:
	case <-time.After(3 * time.Second):
		t.Fatal("not closed")
	}
}

func whShut(t *testing.T, ch <-chan struct{}) {
	t.Helper()
	select {
	case <-ch:
		t.Fatal("closed")
	case <-time.After(50 * time.Millisecond):
	}
}

func TestWindowHostAllow(t *testing.T) {
	for name, c := range map[string]struct {
		at   *standing // nil: there is no such window
		want ConsentResult
	}{
		"standing":       {&whGood, ConsentGranted},
		"not there":      {nil, ConsentDenied},
		"hidden":         {&standing{monitors: 1, onMonitor: true}, ConsentDenied},
		"minimized":      {&standing{visible: true, iconic: true, monitors: 1, onMonitor: true}, ConsentDenied},
		"off the screen": {&standing{visible: true, monitors: 1}, ConsentDenied},
	} {
		t.Run(name, func(t *testing.T) {
			p := newWhPeer(t)
			countdown := NewConsentCountdown()
			p.h.ShowConsentDialog(wsRequest, countdown)
			m := whNext[winPromptOpen](p)
			if !reflect.DeepEqual(m.Request, wsRequest) {
				t.Fatalf("request %+v", m.Request)
			}
			if c.at != nil {
				p.set(10, *c.at)
			}
			p.shown(m.N, 10)
			p.answer(m.N, true)
			whWant(t, countdown, c.want)
			p.running()
		})
	}
}

func TestWindowHostAllowBeforeShown(t *testing.T) {
	p := newWhPeer(t)
	countdown, n := p.prompt(0)
	p.answer(n, false) // a refusal needs no shown prompt
	whWant(t, countdown, ConsentDenied)
	p.running()

	p = newWhPeer(t)
	countdown, n = p.prompt(0)
	p.answer(n, true)
	p.ended(hostBroken)
	whWant(t, countdown, ConsentDenied)
	if p.kills.Load() == 0 {
		t.Fatal("the process was not ended")
	}
}

func TestWindowHostWrongNumber(t *testing.T) {
	p := newWhPeer(t)
	_, old := p.prompt(10)
	p.h.CloseConsentDialog()
	whNext[winPromptClose](p)
	countdown, _ := p.prompt(11)
	p.answer(old, true)
	p.settle()
	whWant(t, countdown, "")
	if p.dropped() != 1 {
		t.Fatalf("dropped %d", p.dropped())
	}

	// an Abort of an indicator that was hidden since
	first := p.show(20)
	p.h.HideIndicator()
	whNext[IndicatorHideMsg](p)
	second := p.show(21)
	p.send(&winAbort{T: "abort", N: first})
	p.settle()
	select {
	case <-p.h.AbortChan():
		t.Fatal("an old Abort was taken")
	default:
	}
	p.send(&winAbort{T: "abort", N: second})
	p.settle()
	select {
	case <-p.h.AbortChan():
	default:
		t.Fatal("no Abort")
	}
	p.running()

	for _, n := range []uint32{0, 99} {
		p = newWhPeer(t)
		countdown, _ = p.prompt(10)
		p.answer(n, true)
		p.ended(hostBroken)
		whWant(t, countdown, ConsentDenied)
	}
}

func TestWindowHostLateAllow(t *testing.T) {
	p := newWhPeer(t)
	first, n1 := p.prompt(10)
	if got := first.Wait(context.Background(), 10*time.Millisecond); got != ConsentTimeout {
		t.Fatalf("%q", got)
	}
	p.answer(n1, true)
	p.settle()
	whWant(t, first, ConsentTimeout)
	p.h.CloseConsentDialog()
	whNext[winPromptClose](p)
	p.answer(n1, true)
	second, n2 := p.prompt(11)
	p.answer(n1, true)
	p.settle()
	whWant(t, second, "")
	p.answer(n2, false)
	p.answer(n2, true) // the first answer counts
	p.settle()
	whWant(t, second, ConsentDenied)
	p.running()
}

func TestWindowHostPromptThatDisappears(t *testing.T) {
	t.Run("closed without being asked", func(t *testing.T) {
		p := newWhPeer(t)
		countdown, n := p.prompt(10)
		p.closed(n)
		p.answer(n, true)
		p.settle()
		whWant(t, countdown, ConsentDenied)
		p.running()
	})
	t.Run("gone from the screen", func(t *testing.T) {
		p := newWhPeer(t)
		countdown, _ := p.prompt(10)
		p.round(false, true)
		p.remove(10)
		p.rounds(lostTicks-1, false, true)
		whWant(t, countdown, "")
		p.round(false, true)
		whWant(t, countdown, ConsentDenied)
		p.running()
	})
}

func TestWindowHostOpeningTheGateMakesNoVerdict(t *testing.T) {
	for name, byExit := range map[string]bool{"by the look": false, "by the exit": true} {
		t.Run(name, func(t *testing.T) {
			p := newWhPeer(t)
			countdown, n := p.prompt(10)
			gone := p.h.CloseConsentDialog()
			whNext[winPromptClose](p)
			if byExit {
				p.exited()
			} else {
				p.remove(10)
				p.closed(n)
			}
			whClosed(t, gone)
			whWant(t, countdown, "")
			p.answer(n, true)
			p.settle()
			whWant(t, countdown, "")
		})
	}
}

func TestWindowHostGateNeedsTheOwnLook(t *testing.T) {
	p := newWhPeer(t)
	_, n := p.prompt(10)
	gone := p.h.CloseConsentDialog()
	whNext[winPromptClose](p)
	p.closed(n)
	p.settle()
	whShut(t, gone) // it says closed, the window is still there
	p.set(10, standing{})
	whClosed(t, gone)

	p = newWhPeer(t)
	p.prompt(10)
	gone = p.h.CloseConsentDialog()
	whNext[winPromptClose](p)
	p.remove(10)
	whShut(t, gone) // gone, and not said to be closed
	p.exited()
	whClosed(t, gone)
}

func TestWindowHostShownAfterTheClose(t *testing.T) {
	p := newWhPeer(t)
	countdown, n := p.prompt(0)
	gone := p.h.CloseConsentDialog()
	whNext[winPromptClose](p)
	p.set(10, whGood)
	p.shown(n, 10)
	p.closed(n)
	p.settle()
	whShut(t, gone)
	whWant(t, countdown, "")
	p.remove(10)
	whClosed(t, gone)
	p.running()

	p = newWhPeer(t)
	_, n = p.prompt(0)
	p.h.CloseConsentDialog()
	whNext[winPromptClose](p)
	p.closed(n)
	p.shown(n, 10)
	p.ended(hostBroken)
}

// The handle the process names is a claim: a prompt that is still visible beside the named window keeps the gate shut.
func TestWindowHostGateNeedsNoOtherWindow(t *testing.T) {
	p := newWhPeer(t)
	p.show(20)
	p.set(10, whGood)     // the prompt
	p.set(11, standing{}) // the hidden window that the process names for it
	p.h.ShowConsentDialog(wsRequest, NewConsentCountdown())
	n := whNext[winPromptOpen](p).N
	p.shown(n, 11)
	p.settle()
	gone := p.h.CloseConsentDialog()
	whNext[winPromptClose](p)
	p.closed(n)
	p.settle()
	whShut(t, gone)
	p.set(10, standing{}) // closed in truth: what is left is the indicator
	whClosed(t, gone)
	p.running()
}

// A broken process is waited for before the prompt is refused and the indicator is offered as lost.
func TestWindowHostBrokenWaitsForTheExit(t *testing.T) {
	// broken has a process with an indicator and an open prompt break the protocol, and returns once the runner is told.
	broken := func(t *testing.T, exit time.Duration) (*whPeer, *ConsentCountdown) {
		p := newWhPeer(t, func(ts *hostTimes) { ts.exit = exit })
		p.show(20)
		countdown, _ := p.prompt(10)
		p.answer(0, false) // a number that was never given
		select {
		case <-p.ends:
		case <-time.After(3 * time.Second):
			t.Fatal("the runner is not told")
		}
		return p, countdown
	}
	t.Run("it exits", func(t *testing.T) {
		p, countdown := broken(t, time.Minute)
		whShut(t, p.h.dead)
		if p.kills.Load() == 0 {
			t.Fatal("the process is waited for and was not ended")
		}
		whWant(t, countdown, "")
		p.noLoss()
		p.exited()
		whClosed(t, p.h.dead) // long before the limit
		whWant(t, countdown, ConsentDenied)
		p.loss()
	})
	t.Run("it never exits", func(t *testing.T) {
		const limit = 500 * time.Millisecond
		start := time.Now()
		p, countdown := broken(t, limit)
		whClosed(t, p.h.dead)
		if took := time.Since(start); took < limit {
			t.Fatalf("given up on after %v, before the limit", took)
		}
		whWant(t, countdown, ConsentDenied)
		p.loss()
		gone := p.h.CloseConsentDialog()
		whShut(t, gone)
		p.exited()
		whClosed(t, gone)
	})
}

func TestWindowHostGateWithoutAHandle(t *testing.T) {
	p := newWhPeer(t)
	p.show(20)
	_, n := p.prompt(0)
	gone := p.h.CloseConsentDialog()
	whNext[winPromptClose](p)
	p.set(11, whGood)
	p.closed(n)
	p.settle()
	whShut(t, gone)
	p.remove(11) // what is left is the indicator
	whClosed(t, gone)
}

func TestWindowHostSecondPrompt(t *testing.T) {
	p := newWhPeer(t)
	first, n := p.prompt(10)
	second := NewConsentCountdown()
	p.h.ShowConsentDialog(wsRequest, second)
	whWant(t, second, ConsentDenied)
	whWant(t, first, "")
	p.h.HideIndicator()
	whNext[IndicatorHideMsg](p) // and no second prompt_open before it
	p.answer(n, true)
	whWant(t, first, ConsentGranted)
}

func TestWindowHostEndedByItself(t *testing.T) {
	for name, end := range map[string]func(p *whPeer){
		"end of the channel": func(p *whPeer) { _ = p.toHost.Close() },
		"cut frame": func(p *whPeer) {
			_, _ = p.toHost.Write([]byte{0, 0, 0, 9, frameKindJSON, '{'})
			_ = p.toHost.Close()
		},
		"write error": func(p *whPeer) {
			_ = p.fromHost.Close()
			p.h.ShowActions(IndicatorActionsMsg{})
		},
		"the process exits": func(p *whPeer) { p.exited() },
	} {
		t.Run(name, func(t *testing.T) {
			p := newWhPeer(t)
			p.show(20)
			countdown, _ := p.prompt(10)
			var relabel <-chan error
			early := make(chan string, 8) // what was done before the runner was told
			p.h.OnWindowsEnd(func(e windowsEnd) {
				if len(countdown.decision) != 0 {
					early <- "the prompt was refused"
				}
				if len(relabel) != 0 {
					early <- "ShowIndicator returned"
				}
				select {
				case <-p.h.dead:
					early <- "waiters were woken"
				default:
				}
				p.ends <- e
			})
			relabel = p.showAsync()
			whNext[winIndicatorShow](p)
			end(p)
			if e := p.ended(hostEnded); e.aborted {
				t.Fatal("aborted")
			}
			whWant(t, countdown, ConsentDenied)
			if err := p.result(relabel); !errors.Is(err, errWindowsEnded) {
				t.Fatalf("ShowIndicator: %v", err)
			}
			if len(early) != 0 {
				t.Fatalf("before the runner was told: %s", <-early)
			}
			p.noLoss()
			p.h.stop(hostBroken, errors.New("late"))
			if len(p.ends) != 0 {
				t.Fatal("told twice")
			}
			p.exited()
			var we *WindowsError
			if err := p.h.Err(); !errors.As(err, &we) || !strings.Contains(err.Error(), "exit code 0x3") {
				t.Fatalf("Err: %v", err)
			}
		})
	}
}

func TestWindowHostAbortRightBeforeTheEnd(t *testing.T) {
	p := newWhPeer(t)
	n := p.show(20)
	p.send(&winAbort{T: "abort", N: n})
	_ = p.toHost.Close()
	if e := p.ended(hostEnded); !e.aborted {
		t.Fatal("the Abort is not in the end")
	}
	select {
	case <-p.h.AbortChan():
	default:
		t.Fatal("no Abort")
	}
}

// A write that fails first must not lose an Abort that is still in the channel.
func TestWindowHostAbortBehindAFailedWrite(t *testing.T) {
	p := newWhPeer(t, func(ts *hostTimes) { ts.drain = 3 * time.Second })
	n := p.show(20)
	_ = p.fromHost.Close() // only the way to the process breaks
	p.h.ShowActions(IndicatorActionsMsg{})
	time.Sleep(100 * time.Millisecond) // the write has failed by now
	p.send(&winAbort{T: "abort", N: n})
	_ = p.toHost.Close()
	if e := p.ended(hostEnded); !e.aborted {
		t.Fatal("the Abort is not in the end")
	}
}

func TestWindowHostBroken(t *testing.T) {
	stopped := func(ts *hostTimes) { // the rate limit gets nothing back
		ts.now = func() time.Time { return time.Unix(1000, 0) }
	}
	for name, c := range map[string]struct {
		edit    []func(*hostTimes)
		trigger func(p *whPeer, show uint32)
	}{
		"bad frame": {nil, func(p *whPeer, _ uint32) {
			_, _ = p.toHost.Write(wmFrame(frameKindJSON, `{"t":"nope"}`))
		}},
		"flood": {[]func(*hostTimes){stopped}, func(p *whPeer, _ uint32) {
			for range windowFrameBurst {
				p.settle()
			}
		}},
		"full queue": {nil, func(p *whPeer, _ uint32) {
			p.mute.Store(true)
			for range 2 * windowQueue {
				p.h.ShowActions(IndicatorActionsMsg{})
			}
		}},
		"lost window": {nil, func(p *whPeer, show uint32) {
			p.send(&winIndicatorLost{T: "indicator_lost", N: show, Error: "gone"})
		}},
	} {
		t.Run(name, func(t *testing.T) {
			p := newWhPeer(t, c.edit...)
			n := p.show(20)
			countdown, _ := p.prompt(10)
			c.trigger(p, n)
			p.ended(hostBroken)
			if err := p.loss(); !strings.HasPrefix(err.Error(), "helper: indicator lost: window process: ") {
				t.Fatalf("loss: %v", err)
			}
			p.noLoss()
			whWant(t, countdown, ConsentDenied)
			p.h.stop(hostEnded, errors.New("late"))
			if len(p.ends) != 0 {
				t.Fatal("told twice")
			}
			if p.kills.Load() == 0 {
				t.Fatal("the process was not ended")
			}
			gone := p.h.CloseConsentDialog()
			whShut(t, gone) // until the exit
			p.exited()
			whClosed(t, gone)
		})
	}
	t.Run("the prompt is not taken away", func(t *testing.T) {
		p := newWhPeer(t)
		p.show(20)
		p.round(true, true)
		p.prompt(10)
		gone := p.h.CloseConsentDialog()
		whNext[winPromptClose](p)
		p.rounds(2*goneTicks, true, true) // the person holds a window
		p.running()
		p.round(false, true) // its tick still goes by the hold
		p.rounds(goneTicks-1, false, true)
		p.running()
		p.h.tick()
		p.ended(hostBroken)
		p.loss()
		whShut(t, gone)
		p.exited()
		whClosed(t, gone)
	})
}

func TestWindowHostHungProcess(t *testing.T) {
	p := newWhPeer(t)
	p.h.tick() // the ping
	whNext[winPing](p)
	for range pongTicks - 1 {
		p.h.tick()
	}
	p.running()
	p.h.tick()
	p.ended(hostBroken)
}

func TestWindowHostHungWindowThread(t *testing.T) {
	for name, c := range map[string]struct {
		hung  bool
		ticks int
	}{"Windows says hung": {true, hungTicks}, "Windows does not": {false, beatTicks}} {
		t.Run(name, func(t *testing.T) {
			p := newWhPeer(t)
			p.show(20)
			p.round(false, true)
			if c.hung {
				p.setHung()
			}
			// the first of these ticks still has the beat of the round before
			p.rounds(c.ticks, false, false)
			p.running()
			p.h.tick()
			p.ended(hostBroken)
		})
	}
}

func TestWindowHostAHoldIsNoHang(t *testing.T) {
	p := newWhPeer(t)
	p.show(20)
	p.round(true, true)
	p.set(20, standing{}) // a bad look does not count without a beat
	p.rounds(200, true, false)
	p.running()
	p.noLoss()
	p.set(20, whGood)
	p.rounds(beatTicks-1, false, false) // the count starts when the hold ends
	p.running()
}

// A PC that wakes has one late tick. tick reads no clock, so the hour here reaches only the rate limit of the frames:
// what is checked is that one late tick makes no hang and that frames are taken after a long gap.
func TestWindowHostSleepIsNoHang(t *testing.T) {
	p := newWhPeer(t)
	p.round(false, true)
	p.h.tick()
	ping := whNext[winPing](p)
	p.clock.Add(int64(time.Hour)) // one tick is due after it, however long it was
	p.h.tick()
	p.running()
	p.send(&winPong{T: "pong", N: ping.N})
	p.send(&winBeat{T: "beat", N: ping.N})
	p.settle()
	p.round(false, true)
	p.running()
}

func TestWindowHostShownNeedsClaimAndLook(t *testing.T) {
	short := func(ts *hostTimes) { ts.show = 500 * time.Millisecond }
	try := func(t *testing.T, claim bool, at *standing, want string) {
		t.Helper()
		p := newWhPeer(t, short)
		result := p.showAsync()
		m := whNext[winIndicatorShow](p)
		if at != nil {
			p.set(20, *at)
		}
		if claim {
			p.send(&winIndicatorShown{T: "indicator_shown", N: m.N, Window: 20})
		}
		if err := p.result(result); err == nil || !strings.Contains(err.Error(), want) {
			t.Fatalf("%v, want %q", err, want)
		}
		p.running()
	}
	t.Run("claim without a window", func(t *testing.T) { try(t, true, nil, "not found") })
	t.Run("claim of a hidden window", func(t *testing.T) { try(t, true, &standing{}, "not visible") })
	t.Run("window without a claim", func(t *testing.T) { try(t, false, &whGood, "did not answer") })
	t.Run("the window comes after the claim", func(t *testing.T) {
		p := newWhPeer(t)
		result := p.showAsync()
		m := whNext[winIndicatorShow](p)
		p.send(&winIndicatorShown{T: "indicator_shown", N: m.N, Window: 20})
		time.Sleep(20 * time.Millisecond)
		p.set(20, whGood)
		if err := p.result(result); err != nil {
			t.Fatal(err)
		}
	})
	t.Run("refused by the process", func(t *testing.T) {
		p := newWhPeer(t)
		result := p.showAsync()
		m := whNext[winIndicatorShow](p)
		p.send(&winIndicatorShown{T: "indicator_shown", N: m.N, Error: "helper: no room"})
		if err := p.result(result); err == nil || err.Error() != "helper: no room" {
			t.Fatal(err)
		}
		p.running()
	})
	t.Run("one limit for both", func(t *testing.T) {
		p := newWhPeer(t, func(ts *hostTimes) { ts.show = time.Second })
		start := time.Now()
		result := p.showAsync()
		m := whNext[winIndicatorShow](p)
		time.Sleep(700 * time.Millisecond)
		p.send(&winIndicatorShown{T: "indicator_shown", N: m.N, Window: 20})
		if err := p.result(result); err == nil {
			t.Fatal("shown without a window")
		}
		if took := time.Since(start); took > 1600*time.Millisecond {
			t.Fatalf("%v: the looks had a limit of their own", took)
		}
	})
}

func TestWindowHostOwnLook(t *testing.T) {
	up := func(t *testing.T) *whPeer {
		p := newWhPeer(t)
		p.show(20)
		p.round(false, true)
		p.set(20, standing{})
		return p
	}
	t.Run("lost", func(t *testing.T) {
		p := up(t)
		p.rounds(lostTicks-1, false, true)
		p.running()
		p.noLoss()
		p.h.tick()
		p.ended(hostBroken)
		p.loss()
	})
	t.Run("a good look starts the count again", func(t *testing.T) {
		p := up(t)
		p.rounds(lostTicks-1, false, true)
		p.set(20, whGood)
		p.round(false, true)
		p.set(20, standing{})
		p.rounds(lostTicks-1, false, true)
		p.running()
	})
	t.Run("other screens start the count again", func(t *testing.T) {
		p := up(t)
		p.rounds(lostTicks-2, false, true)
		p.otherScreens()
		p.rounds(lostTicks, false, true) // the first of these sees the change
		p.running()
		p.h.tick()
		p.ended(hostBroken)
	})
}

// place asks for a move and gives what came back.
func (p *whPeer) place(within time.Duration) (<-chan [2]string, *winIndicatorPlace) {
	p.t.Helper()
	answer := make(chan [2]string, 1)
	until := time.Now().Add(within)
	go func() {
		result, reason := p.h.PlaceIndicator("top_left", 3, until)
		answer <- [2]string{result, reason}
	}()
	m := whNext[winIndicatorPlace](p)
	if m.Corner != "top_left" || m.WaitS != 3 || m.Expires != until.UnixMilli() {
		p.t.Fatalf("%+v", m)
	}
	return answer, m
}

func TestWindowHostPlace(t *testing.T) {
	want := func(t *testing.T, ch <-chan [2]string, result, reason string) {
		t.Helper()
		select {
		case got := <-ch:
			if got != [2]string{result, reason} {
				t.Fatalf("%q", got)
			}
		case <-time.After(3 * time.Second):
			t.Fatal("no result")
		}
	}
	p := newWhPeer(t)
	answer, m := p.place(5 * time.Second)
	p.send(&winPlaceResult{T: "place_result", N: m.N, Result: "refused", Reason: "pointer_near"})
	want(t, answer, "refused", "pointer_near")

	answer, m = p.place(50 * time.Millisecond)
	want(t, answer, "busy", "")
	before := p.dropped()
	p.send(&winPlaceResult{T: "place_result", N: m.N, Result: "moved"})
	p.settle()
	if p.dropped() != before+1 {
		t.Fatal("a late result was not dropped")
	}
	p.running()

	for _, bad := range []winPlaceResult{{Result: "gone"}, {Result: "moved", Reason: "too_soon"}, {Result: "refused"},
		{Result: "refused", Reason: "other"}} {
		p = newWhPeer(t)
		answer, m = p.place(5 * time.Second)
		bad.T, bad.N = "place_result", m.N
		p.send(&bad)
		p.ended(hostBroken)
		want(t, answer, "busy", "")
	}
}

func TestWindowHostRefusedCounts(t *testing.T) {
	counts := newRefusals(func(InputRefusedMsg) {})
	hookRefusals.Store(counts)
	defer hookRefusals.CompareAndSwap(counts, nil)
	p := newWhPeer(t)
	p.h.tick()
	ping := whNext[winPing](p)
	p.send(&winRefused{T: "refused", Window: "prompt", By: "viewer", Count: 2})
	p.send(&winRefused{T: "refused", Window: "indicator", By: "agent", Count: 3})
	p.send(&winPong{T: "pong", N: ping.N}) // once it is read, what was before it is counted
	want := []InputRefusedMsg{report("prompt", "viewer", 2), report("indicator", "agent", 3)}
	if got := counts.take(); !reflect.DeepEqual(got, want) {
		t.Fatalf("%+v", got)
	}
	for _, bad := range []winRefused{{Window: "tray", By: "agent", Count: 1}, {Window: "prompt", By: "x", Count: 1},
		{Window: "prompt", By: "agent"}, {Window: "prompt", By: "agent", Count: link.RefusedCountMax + 1}} {
		p = newWhPeer(t)
		bad.T = "refused"
		p.send(&bad)
		p.ended(hostBroken)
	}
}

// whDead checks a host that never had its process.
func whDead(t *testing.T, h *windowHost, why string) {
	t.Helper()
	var told atomic.Bool
	h.OnWindowsEnd(func(windowsEnd) { told.Store(true) })
	var we *WindowsError
	if err := h.Err(); !errors.As(err, &we) || !strings.Contains(err.Error(), why) {
		t.Fatalf("Err: %v, want %q", err, why)
	}
	countdown := NewConsentCountdown()
	h.ShowConsentDialog(wsRequest, countdown)
	if got := whVerdict(countdown); got != ConsentDenied {
		t.Fatalf("prompt: %q", got)
	}
	if err := h.ShowIndicator(whOps); !errors.As(err, &we) || !strings.Contains(err.Error(), why) {
		t.Fatalf("ShowIndicator: %v", err)
	}
	if result, _ := h.PlaceIndicator("top_left", 0, time.Now().Add(time.Second)); result != "busy" {
		t.Fatalf("place: %q", result)
	}
	h.ShowActions(IndicatorActionsMsg{})
	h.HideIndicator()
	select {
	case <-h.CloseConsentDialog():
	default:
		t.Fatal("the gate waits")
	}
	h.Close()
	if told.Load() {
		t.Fatal("a dead host told of an end")
	}
}

func TestWindowHostFailedStart(t *testing.T) {
	t.Run("never started", func(t *testing.T) {
		whDead(t, failedWindowHost(errors.New("CreateProcess: win32 error 5")), "window process: CreateProcess: win32 error 5")
	})
	for name, c := range map[string]struct {
		first func(p *whPeer)
		why   string
	}{
		"ready with an error": {func(p *whPeer) {
			p.send(&winReady{T: "ready", Error: "helper: input guard: nope"})
		}, "input guard: nope"},
		"ended before ready": {func(p *whPeer) {
			p.exited()
			_ = p.toHost.Close()
		}, "exit code 0x3"},
		"not ready in time":     {func(*whPeer) {}, "not ready in time"},
		"another first message": {func(p *whPeer) { p.send(&winPong{T: "pong", N: 1}) }, "not ready"},
		"garbage": {func(p *whPeer) {
			_, _ = p.toHost.Write(wmFrame(frameKindJSON, "nope"))
		}, "window message"},
	} {
		t.Run(name, func(t *testing.T) {
			p := whStart(t, c.first, func(ts *hostTimes) {
				if name == "not ready in time" {
					ts.ready = 100 * time.Millisecond
				}
			})
			whDead(t, p.h, c.why)
			if p.kills.Load() == 0 {
				t.Fatal("the process was not ended")
			}
		})
	}
}

func TestWindowHostClose(t *testing.T) {
	p := newWhPeer(t)
	p.show(20)
	start := time.Now()
	p.h.Close() // the process does not exit: it is waited for no longer than the limit
	if took := time.Since(start); took > 2*time.Second {
		t.Fatalf("Close took %v", took)
	}
	if p.kills.Load() != 1 {
		t.Fatalf("ended %d times", p.kills.Load())
	}
	_ = p.toHost.Close()
	p.exited()
	time.Sleep(100 * time.Millisecond)
	if len(p.ends) != 0 {
		t.Fatal("an end was reported")
	}
	p.noLoss()
	if err := p.h.Err(); err != nil {
		t.Fatalf("Err: %v", err)
	}
	if err := p.h.ShowIndicator(whOps); !errors.Is(err, errWindowsClosed) {
		t.Fatalf("ShowIndicator: %v", err)
	}
}
