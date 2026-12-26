// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package quick

import (
	"errors"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/abt-nz/it-support/daemon/helper"
)

// spyWindow counts the indicator calls the helper routes to the one window.
type spyWindow struct {
	*testWindow
	shows, hides atomic.Int32
}

func (w *spyWindow) ShowIndicator(ops []helper.IndicatorOperator) error {
	w.shows.Add(1)
	return w.testWindow.ShowIndicator(ops)
}
func (w *spyWindow) HideIndicator() { w.hides.Add(1); w.testWindow.HideIndicator() }

// windowCounter wires Options.NewWindow so the test sees every window the UI layer was asked for.
func windowCounter(created *atomic.Int32, spies chan *spyWindow) func(*Options) {
	return func(o *Options) {
		o.NewWindow = func(text string) (helper.QuickWindow, error) {
			created.Add(1)
			s := &spyWindow{testWindow: newTestWindow(text)}
			spies <- s
			return s, nil
		}
	}
}

// Quick mode asks the UI layer for exactly ONE window for the whole run; the session indicator is drawn
// on that window (ShowIndicator), not on a second one.
func TestQuickOneWindowOnly(t *testing.T) {
	r := newFakeRelay(t)
	var created atomic.Int32
	spies := make(chan *spyWindow, 4)
	h, rc := activeSession(t, r, windowCounter(&created, spies))
	var w *spyWindow
	select {
	case w = <-spies:
	case <-time.After(5 * time.Second):
		t.Fatal("no window")
	}
	waitUntil(t, 5*time.Second, "indicator on the one window", func() bool { return w.shows.Load() >= 1 })
	if n := created.Load(); n != 1 {
		t.Fatalf("%d windows requested during the session, want 1", n)
	}
	rc.revoke()
	if code := h.result(t, 10*time.Second); code != 0 {
		t.Fatalf("exit %d", code)
	}
	if n := created.Load(); n != 1 {
		t.Fatalf("%d windows requested over the whole run, want 1", n)
	}
	select {
	case <-spies:
		t.Fatal("a second window object was created")
	default:
	}
	select {
	case <-w.Closed():
	default:
		t.Fatal("the one window is still open after the run returned")
	}
}

// The window text goes connecting -> (operator names as the indicator) -> ended.
func TestWindowTextConnectingThenConnectedNames(t *testing.T) {
	r := newFakeRelay(t)
	h, rc := activeSession(t, r, nil)
	w := h.win(t)
	connecting := helper.QuickConnectingText("Anna Operator")
	connected := helper.IndicatorBody([]helper.IndicatorOperator{{Name: "Anna Operator"}})
	waitUntil(t, 5*time.Second, "connected text", func() bool { return w.sawText(connected) })
	hist := w.history()
	ic, in := -1, -1
	for i, s := range hist {
		if s == connecting && ic < 0 {
			ic = i
		}
		if s == connected && in < 0 {
			in = i
		}
	}
	if ic != 0 || in <= ic {
		t.Fatalf("want connecting first then names, history=%q", hist)
	}
	if !strings.Contains(connected, "Anna Operator") {
		t.Fatalf("connected text %q lacks the operator name", connected)
	}
	rc.revoke()
	h.result(t, 10*time.Second)
	if got := w.last(); got != helper.Current().QuickEndedText {
		t.Fatalf("final text %q", got)
	}
}

// The "Прервать" button of the one window (its AbortChan) ends the session, tells the relay
// client_abort and the run returns, closing the window.
func TestAbortFromWindowEndsSessionAndReturns(t *testing.T) {
	r := newFakeRelay(t)
	h, rc := activeSession(t, r, nil)
	w := h.win(t)
	waitUntil(t, 5*time.Second, "indicator up", func() bool {
		return w.sawText(helper.IndicatorBody([]helper.IndicatorOperator{{Name: "Anna Operator"}}))
	})
	start := time.Now()
	w.abort <- struct{}{}
	ended := rc.wait(t, 10*time.Second, "session_ended", func(m map[string]any) bool { return m["t"] == "session_ended" })
	if ended["by"] != "client_abort" {
		t.Fatalf("session_ended = %v", ended)
	}
	if code := h.result(t, 10*time.Second); code != 0 {
		t.Fatalf("exit %d\n%s", code, strings.Join(h.log.Lines(), "\n"))
	}
	if d := time.Since(start); d > 5*time.Second {
		t.Fatalf("run took %s after the abort", d)
	}
	select {
	case <-w.Closed():
	default:
		t.Fatal("the window stayed after the abort")
	}
}

// An indicator that cannot be kept on screen ends the session: the relay is told helper_lost, the window shows
// the end text and the run returns.
func TestLostIndicatorEndsTheRun(t *testing.T) {
	r := newFakeRelay(t)
	h, rc := activeSession(t, r, nil) // the start is answered only once the indicator is confirmed
	w := h.win(t)
	w.lost <- errors.New("window is gone")
	ended := rc.wait(t, 10*time.Second, "session_ended", func(m map[string]any) bool { return m["t"] == "session_ended" })
	if ended["by"] != "helper_lost" || ended["session_id"] != sid {
		t.Fatalf("session_ended = %v", ended)
	}
	if code := h.result(t, 10*time.Second); code != 0 {
		t.Fatalf("exit %d\n%s", code, strings.Join(h.log.Lines(), "\n"))
	}
	if got := w.last(); got != helper.Current().QuickEndedText {
		t.Fatalf("final text %q", got)
	}
	select {
	case <-w.Closed():
	default:
		t.Fatal("the window stayed after the run returned")
	}
}

// Every way a run can end returns within a bound and leaves no window behind.
func TestRunReturnsWithinBoundOnEveryEnd(t *testing.T) {
	const bound = 5 * time.Second // EndGrace 400ms + EndLinger/Linger 300ms + slack
	cases := []struct {
		name     string
		wantCode int
		drive    func(t *testing.T, r *fakeRelay, h **runHandle)
	}{
		{"relay_revoke", 0, func(t *testing.T, r *fakeRelay, h **runHandle) {
			hh, rc := activeSession(t, r, nil)
			*h = hh
			rc.revoke()
		}},
		{"session_stop_no_revoke", 0, func(t *testing.T, r *fakeRelay, h **runHandle) {
			hh, rc := activeSession(t, r, nil)
			*h = hh
			rc.send(map[string]any{"t": "session_stop", "session_id": sid, "reason": "close"})
		}},
		{"revoke_reject_before_session", 0, func(t *testing.T, r *fakeRelay, h **runHandle) {
			*h = r.startRun(t, nil)
			r.nextConn().revoke()
		}},
		{"revoked_at_handshake", 0, func(t *testing.T, r *fakeRelay, h **runHandle) {
			r.revokeNow = true
			*h = r.startRun(t, nil)
		}},
		{"bad_ticket", 1, func(t *testing.T, r *fakeRelay, h **runHandle) {
			tr := r.trailer("Anna")
			tr.Ticket = "qk_wrong"
			*h = r.startRunTrailer(t, tr, nil)
		}},
		{"window_abort", 0, func(t *testing.T, r *fakeRelay, h **runHandle) {
			hh, _ := activeSession(t, r, nil)
			*h = hh
			hh.win(t).abort <- struct{}{}
		}},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			r := newFakeRelay(t)
			var h *runHandle
			start := time.Now()
			c.drive(t, r, &h)
			if code := h.result(t, bound); code != c.wantCode {
				t.Fatalf("exit %d, want %d\n%s", code, c.wantCode, strings.Join(h.log.Lines(), "\n"))
			}
			if d := time.Since(start); d > bound {
				t.Fatalf("took %s", d)
			}
			select {
			case <-h.win(t).Closed():
			default:
				t.Fatal("window still open after the run returned")
			}
		})
	}
}

// failWindow cannot show the indicator (fail closed: the session start is refused).
type failWindow struct{ *testWindow }

func (w *failWindow) ShowIndicator([]helper.IndicatorOperator) error { return errors.New("no window") }

// A refused start is not a normal end: the client sees the error text (new link needed) and exit 1.
func TestRefusedStartShowsFailedTextAndExits1(t *testing.T) {
	r := newFakeRelay(t)
	var tw *testWindow
	h := r.startRun(t, func(o *Options) {
		o.NewWindow = func(text string) (helper.QuickWindow, error) {
			tw = newTestWindow(text)
			return &failWindow{tw}, nil
		}
	})
	rc := r.nextConn()
	res := rc.startSession(t, "r1", sid, "no_prompt")
	if res["ok"] != false {
		t.Fatalf("session_start res = %v", res)
	}
	if code := h.result(t, 15*time.Second); code != 1 {
		t.Fatalf("exit %d, want 1\n%s", code, strings.Join(h.log.Lines(), "\n"))
	}
	if !tw.sawText(helper.Current().QuickFailedText) {
		t.Fatalf("the failed text was not shown: %v", tw.history())
	}
}
