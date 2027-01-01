// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package session

import (
	"bytes"
	"context"
	"encoding/json"
	"io"
	"reflect"
	"runtime"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/abt-nz/it-support/daemon/core/ipc"
	"github.com/abt-nz/it-support/daemon/core/winusers"
)

// The replacement of a session's helper (a respawn, or a move with the console): a helper that never got through its
// hello is closed; settings and the operator list that change meanwhile reach the new helper; a retry of a move does
// not wait again for a Windows session to go away. A test marked "guard" holds before the change it belongs to, and
// has to go on holding with it.

// ---- launchers whose launches a test can fail or rewrap ----

// launchHooks apply to the launches of a wrapped launcher, counted from 0 (the start's).
type launchHooks struct {
	hmu  sync.Mutex
	n    int
	fail map[int]func()                   // the launch fails, after this has run
	wrap map[int]func(*fakeHelper) Helper // the launched helper is handed out as this
}

func (k *launchHooks) launch(do func() (Helper, error)) (Helper, error) {
	k.hmu.Lock()
	fail, wrap := k.fail[k.n], k.wrap[k.n]
	k.n++
	k.hmu.Unlock()
	if fail != nil {
		fail()
		return nil, io.ErrUnexpectedEOF
	}
	h, err := do()
	if err != nil || wrap == nil {
		return h, err
	}
	return wrap(h.(*fakeHelper)), nil
}

// attempts counts the launches asked for, the failed ones too.
func (k *launchHooks) attempts() int {
	k.hmu.Lock()
	defer k.hmu.Unlock()
	return k.n
}

type plainHooked struct {
	*fakeLauncher
	launchHooks
}

func (l *plainHooked) Launch(ctx context.Context, id string) (Helper, error) {
	return l.launch(func() (Helper, error) { return l.fakeLauncher.Launch(ctx, id) })
}

type consoleHooked struct {
	*fakeConsoleTL
	launchHooks
	tried []uint32 // the Windows session of every launch asked for, guarded by hmu
}

func (l *consoleHooked) LaunchIn(ctx context.Context, id string, win uint32) (Helper, error) {
	l.hmu.Lock()
	l.tried = append(l.tried, win)
	l.hmu.Unlock()
	return l.launch(func() (Helper, error) { return l.fakeConsoleTL.LaunchIn(ctx, id, win) })
}

func (l *consoleHooked) triedWins() []uint32 {
	l.hmu.Lock()
	defer l.hmu.Unlock()
	return append([]uint32(nil), l.tried...)
}

var _ ConsoleLauncher = (*consoleHooked)(nil)

// newConsoleHooked is newLogonTest's launcher, without a manager.
func newConsoleHooked(sc ...script) *consoleHooked {
	tl := &fakeTL{fakeLauncher: &fakeLauncher{scripts: sc}, gone: map[uint32]bool{}, tokens: map[uint32]string{}}
	return &consoleHooked{fakeConsoleTL: &fakeConsoleTL{fakeTL: tl, console: 3, consoleOK: true}}
}

// helloHelper is a fake helper whose hello is held back, rewritten or never delivered.
type helloHelper struct {
	*fakeHelper
	gate <-chan struct{}           // when set, the hello is delivered once it is closed
	edit func(map[string]any) bool // when set, it changes the hello; false: the hello is not delivered
}

func (h *helloHelper) Recv() (ipc.Frame, error) {
	for {
		f, err := h.fakeHelper.Recv()
		var m map[string]any
		if err != nil || f.Kind != ipc.KindJSON || json.Unmarshal(f.Payload, &m) != nil || m["t"] != "hello" {
			return f, err
		}
		if h.gate != nil {
			select {
			case <-h.gate:
			case <-h.closed:
				return ipc.Frame{}, io.EOF
			}
		}
		if h.edit != nil {
			if !h.edit(m) {
				continue
			}
			f.Payload, _ = json.Marshal(m)
		}
		return f, nil
	}
}

// ---- waits ----

// replaceTimeouts: nothing runs out while a test holds a helper or the uplink, the console is looked at only on an
// event, and a full picture is not asked for again (the fake helpers send no tiles).
func replaceTimeouts() Timeouts {
	to := slowTimeouts()
	to.Hello, to.FollowPoll, to.FollowWait, to.KeyWait = 10*time.Second, time.Hour, 30*time.Second, time.Hour
	return to
}

func newReplaceManager(t *testing.T, up Uplink, l Launcher, to Timeouts, logf func(string, ...any)) *Manager {
	t.Helper()
	m := New(up, l, to, logf)
	t.Cleanup(m.Close)
	return m
}

var shownMsg = map[string]any{"t": "indicator_state", "shown": true}

// heldShow is a script whose first indicator_show is not answered: shown receives the helper and the test confirms
// it. Every later one is confirmed at once.
func heldShow() (script, <-chan *fakeHelper) {
	shown := make(chan *fakeHelper, 1)
	var seen atomic.Bool
	return script{consent: "granted", onShow: func(h *fakeHelper) {
		if seen.CompareAndSwap(false, true) {
			shown <- h
			return
		}
		h.push(shownMsg)
	}}, shown
}

func recvWithin[T any](t *testing.T, ch <-chan T, what string) T {
	t.Helper()
	var v T
	select {
	case v = <-ch:
	case <-time.After(5 * time.Second):
		t.Fatalf("timed out waiting for %s", what)
	}
	return v
}

// waitActiveWith waits until the session is active with h as its helper.
func waitActiveWith(t *testing.T, m *Manager, h Helper) {
	t.Helper()
	waitFor(t, 5*time.Second, "active with the new helper", func() bool {
		m.mu.Lock()
		defer m.mu.Unlock()
		return sessActive(m) && !curSess(m).moving && curSess(m).hc.h == h
	})
}

// inside reports whether some goroutine is in the function fn.
func inside(fn string) bool {
	buf := make([]byte, 4<<20)
	return bytes.Contains(buf[:runtime.Stack(buf, true)], []byte(fn))
}

// holdUp holds the sender of one chosen message inside Send.
type holdUp struct {
	*fakeUp
	hmu             sync.Mutex
	match           func(map[string]any) bool
	entered, resume chan struct{}
}

// arm holds the next message that match accepts; entered is closed when its sender is there, release lets it go on.
func (u *holdUp) arm(t *testing.T, match func(map[string]any) bool) (entered <-chan struct{}, release func()) {
	t.Helper()
	in, out := make(chan struct{}), make(chan struct{})
	u.hmu.Lock()
	u.match, u.entered, u.resume = match, in, out
	u.hmu.Unlock()
	var once sync.Once
	release = func() { once.Do(func() { close(out) }) }
	t.Cleanup(release) // runs before the Manager's Close
	return in, release
}

func (u *holdUp) Send(v any) error {
	if err := u.fakeUp.Send(v); err != nil {
		return err
	}
	b, _ := json.Marshal(v)
	var m map[string]any
	_ = json.Unmarshal(b, &m)
	u.hmu.Lock()
	hold := u.match != nil && u.match(m)
	in, out := u.entered, u.resume
	if hold {
		u.match = nil
	}
	u.hmu.Unlock()
	if hold {
		close(in)
		<-out
	}
	return nil
}

// ---- a session whose helper is about to be replaced ----

type replaceRig struct {
	m       *Manager
	up      *holdUp
	old     *fakeHelper
	next    func() *helloHelper // the replacement; nil until it is launched
	shown   <-chan *fakeHelper  // the replacement, once it was sent its indicator, which the test confirms
	replace func()
}

var replaceKinds = []string{"respawn", "move"}

// newReplaceRig opens an active session of "Ivan Petrov" (pid p1) with the helper script first. For "respawn" replace
// ends that helper; for "move" (a logon session at the logon screen) a user takes the console. The replacement's
// hello waits for hello when that is not nil.
func newReplaceRig(t *testing.T, kind string, first script, hello <-chan struct{}, logf func(string, ...any)) *replaceRig {
	t.Helper()
	second, shown := heldShow()
	up := &holdUp{fakeUp: newFakeUp()}
	var next atomic.Pointer[helloHelper]
	wrap := map[int]func(*fakeHelper) Helper{1: func(h *fakeHelper) Helper {
		n := &helloHelper{fakeHelper: h, gate: hello}
		next.Store(n)
		return n
	}}
	r := &replaceRig{up: up, shown: shown, next: next.Load}
	switch kind {
	case "respawn":
		l := &plainHooked{fakeLauncher: &fakeLauncher{scripts: []script{first, second}}}
		l.wrap = wrap
		r.m = newReplaceManager(t, up, l, replaceTimeouts(), logf)
		r.old = activeMulti(t, r.m, up.fakeUp, l.fakeLauncher, "s_1")
		r.replace = func() { _ = r.old.Close() }
	case "move":
		l := newConsoleHooked(first, second)
		l.wrap = wrap
		r.m = newReplaceManager(t, up, l, replaceTimeouts(), logf)
		l.setUsers(lw(2, "1003", `EXAMPLE\bob`, winusers.StateDisconnected, false))
		startLogon(t, r.m, "r1", "s_1", "no_prompt", nil)
		if res := up.waitRes(t, "r1"); res["ok"] != true {
			t.Fatalf("start res = %v", res)
		}
		waitTarget(t, up.fakeUp, 3, "logon")
		r.old = l.helper(0)
		r.replace = func() {
			l.setUsers(lw(2, "1003", `EXAMPLE\bob`, winusers.StateActive, false))
			l.setConsole(2, true)
			r.m.SessionEvent(EvConnect, 2)
		}
	default:
		t.Fatalf("unknown kind %q", kind)
	}
	return r
}

// ---- a helper that fails before its hello is accepted ----

var badHellos = []struct {
	name string
	edit func(map[string]any) bool
}{
	{"no hello", func(map[string]any) bool { return false }},
	{"wrong session id", func(m map[string]any) bool { m["session_id"] = "s_other"; return true }},
	{"wrong pid", func(m map[string]any) bool { pid, _ := m["pid"].(float64); m["pid"] = pid + 1; return true }},
}

func badHello(edit func(map[string]any) bool) func(*fakeHelper) Helper {
	return func(h *fakeHelper) Helper { return &helloHelper{fakeHelper: h, edit: edit} }
}

func TestMoveClosesAHelperThatFailedBeforeItsHello(t *testing.T) {
	for _, c := range badHellos {
		t.Run(c.name, func(t *testing.T) {
			up := newFakeUp()
			var l *consoleHooked
			var ran, open atomic.Bool
			next := script{onShow: func(h *fakeHelper) { // the helper launched after the failed one
				open.Store(!l.helper(1).isClosed())
				ran.Store(true)
				h.push(shownMsg)
			}}
			l = newConsoleHooked(grantedNoPrompt, grantedNoPrompt, next)
			l.wrap = map[int]func(*fakeHelper) Helper{1: badHello(c.edit)}
			to := replaceTimeouts()
			if c.name == "no hello" {
				to.Respawn = 2 * time.Second // the failed helper's hello wait
			}
			m := newReplaceManager(t, up, l, to, t.Logf)
			l.setUsers(lw(2, "1003", `EXAMPLE\bob`, winusers.StateDisconnected, false))
			startLogon(t, m, "r1", "s_1", "no_prompt", nil)
			up.waitRes(t, "r1")
			waitTarget(t, up, 3, "logon")
			l.setUsers(lw(2, "1003", `EXAMPLE\bob`, winusers.StateActive, false))
			l.setConsole(2, true)
			m.SessionEvent(EvConnect, 2)
			waitFor(t, 10*time.Second, "session_target of the new place", func() bool {
				return up.lastTarget()["screen"] == "desktop"
			})
			if !ran.Load() || l.attempts() != 3 {
				t.Fatalf("launches = %d, want the start, the failed one and the next", l.attempts())
			}
			if open.Load() {
				t.Fatal("the helper that failed before its hello was still open beside the next one")
			}
		})
	}
}

// Guard: a start ends the session, and that closes the helper.
func TestStartClosesAHelperThatFailedBeforeItsHello(t *testing.T) {
	for _, c := range badHellos {
		t.Run(c.name, func(t *testing.T) {
			up := newFakeUp()
			l := newConsoleHooked(grantedNoPrompt)
			l.wrap = map[int]func(*fakeHelper) Helper{0: badHello(c.edit)}
			to := replaceTimeouts()
			if c.name == "no hello" {
				to.Hello = 500 * time.Millisecond
			}
			m := newReplaceManager(t, up, l, to, t.Logf)
			l.setUsers()
			startLogon(t, m, "r1", "s_1", "no_prompt", nil)
			if res := up.waitRes(t, "r1"); res["ok"] != false {
				t.Fatalf("res = %v, want a refusal", res)
			}
			m.teardown.Wait()
			waitClosed(t, l.helper(0))
		})
	}
}

// ---- screen settings ----

// wantSettings checks the monitor, frame rate and quality of a stream_start.
func wantSettings(t *testing.T, start map[string]any, monitor, fps, quality int) {
	t.Helper()
	if start["monitor"] != float64(monitor) || start["fps_max"] != float64(fps) || start["quality"] != float64(quality) {
		t.Fatalf("stream_start = %v, want monitor %d, fps_max %d, quality %d", start, monitor, fps, quality)
	}
}

func fullPictures(h *fakeHelper) (n int) {
	for _, s := range streamStarts(h) {
		if s["keyframe"] == true {
			n++
		}
	}
	return n
}

func TestScreenConfigDuringAReplacementReachesTheNewHelper(t *testing.T) {
	for _, kind := range replaceKinds {
		for name, before := range map[string]bool{"settings before": true, "no settings before": false} {
			t.Run(kind+", "+name, func(t *testing.T) {
				r := newReplaceRig(t, kind, granted, nil, t.Logf)
				if before {
					r.m.OnMessage(screenCfg(t, nil))
					waitStarts(t, r.old, 1)
				}
				r.replace()
				h := recvWithin(t, r.shown, "the new helper's indicator_show")
				r.m.OnMessage(screenCfg(t, map[string]any{"monitor": 1, "fps_max": 5, "quality": 30}))
				h.push(shownMsg)
				starts := waitStarts(t, h, 1)
				wantSettings(t, starts[0], 1, 5, 30)
				if starts[0]["keyframe"] != true {
					t.Fatalf("stream_start = %v, want a full picture", starts[0])
				}
			})
		}
	}
}

// afterActivation are the settings that arrive right behind an activation: monitor, frame rate 5 and quality 30.
var afterActivation = []struct {
	name    string
	before  bool // settings were there at the activation
	monitor int
}{
	{"settings before, then another monitor", true, 1},
	{"settings before, then fps and quality", true, 0},
	{"first settings", false, 1}, // guard: one full picture, not a second one for the start of the stream
}

// wantLastSettingsOnce wants what h was sent to end with the settings of c, with one full picture in all; a later
// change of monitor is still sent at once.
func wantLastSettingsOnce(t *testing.T, m *Manager, h *fakeHelper, monitor int) {
	t.Helper()
	starts := streamStarts(h)
	if len(starts) == 0 {
		t.Fatal("no stream_start")
	}
	wantSettings(t, starts[len(starts)-1], monitor, 5, 30)
	if n := fullPictures(h); n != 1 {
		t.Fatalf("%d full-picture stream_start, want 1: %v", n, starts)
	}
	m.OnMessage(screenCfg(t, map[string]any{"monitor": 2}))
	if n := fullPictures(h); n != 2 {
		t.Fatalf("%d full-picture stream_start after a change of monitor, want 2: %v", n, streamStarts(h))
	}
}

func TestScreenConfigRightAfterTheStartsActivation(t *testing.T) {
	for _, c := range afterActivation {
		t.Run(c.name, func(t *testing.T) {
			first, shown := heldShow()
			up := &holdUp{fakeUp: newFakeUp()}
			l := &fakeLauncher{scripts: []script{first}}
			m := newReplaceManager(t, up, l, replaceTimeouts(), t.Logf)
			entered, release := up.arm(t, func(f map[string]any) bool { return f["t"] == "res" && f["id"] == "r1" })
			m.OnMessage(startMsg(t, "r1", "s_1", "ask"))
			h := recvWithin(t, shown, "indicator_show")
			if c.before {
				m.OnMessage(screenCfg(t, nil))
			}
			h.push(shownMsg)
			recvWithin(t, entered, "the start's answer")
			m.OnMessage(screenCfg(t, map[string]any{"monitor": c.monitor, "fps_max": 5, "quality": 30}))
			const fn = "(*Manager).start("
			if !inside(fn) {
				t.Fatalf("no goroutine in %s while its answer is held", fn)
			}
			release()
			waitFor(t, 5*time.Second, "the start to return", func() bool { return !inside(fn) })
			wantLastSettingsOnce(t, m, h, c.monitor)
		})
	}
}

func TestScreenConfigRightAfterAMovesActivation(t *testing.T) {
	for _, c := range afterActivation {
		t.Run(c.name, func(t *testing.T) {
			r := newReplaceRig(t, "move", granted, nil, t.Logf)
			if c.before {
				r.m.OnMessage(screenCfg(t, nil))
				waitStarts(t, r.old, 1)
			}
			entered, release := r.up.arm(t, func(f map[string]any) bool {
				tg, _ := f["target"].(map[string]any)
				return f["t"] == "session_target" && tg["win_session"] == float64(2)
			})
			r.replace()
			h := recvWithin(t, r.shown, "the new helper's indicator_show")
			h.push(shownMsg)
			recvWithin(t, entered, "the session_target of the move")
			r.m.OnMessage(screenCfg(t, map[string]any{"monitor": c.monitor, "fps_max": 5, "quality": 30}))
			const fn = "(*Manager).followLoop("
			if !inside(fn) {
				t.Fatalf("no goroutine in %s while its session_target is held", fn)
			}
			release()
			waitFor(t, 5*time.Second, "the move to return", func() bool { return !inside(fn) })
			wantLastSettingsOnce(t, r.m, h, c.monitor)
		})
	}
}

// ---- a retry on a kept console session id ----

// keptConsole opens a logon session of alexp, locked at console session 2, that waits up to wait for a place.
func keptConsole(t *testing.T, wait time.Duration) (*Manager, *fakeUp, *consoleHooked) {
	t.Helper()
	up := newFakeUp()
	l := newConsoleHooked(grantedNoPrompt)
	to := replaceTimeouts()
	to.FollowWait = wait
	m := newReplaceManager(t, up, l, to, t.Logf)
	l.setConsole(2, true)
	l.setUsers(lw(2, "1001", `EXAMPLE\aaron`, winusers.StateActive, true))
	startLogon(t, m, "r1", "s_1", "no_prompt", nil)
	if res := up.waitRes(t, "r1"); res["ok"] != true {
		t.Fatalf("start res = %v", res)
	}
	waitTarget(t, up, 2, "desktop")
	return m, up, l
}

// failNextLaunch makes the launch after the start's fail, once then has changed the PC.
func (l *consoleHooked) failNextLaunch(then func()) {
	l.hmu.Lock()
	l.fail = map[int]func(){1: then}
	l.hmu.Unlock()
}

func TestKeptConsoleIDRetryTakesTheOtherUser(t *testing.T) {
	m, up, l := keptConsole(t, 30*time.Second)
	l.failNextLaunch(func() {})
	// alexp logs off and bob signs in at once; the console id is 2 again, and the first launch there fails
	l.setUsers(lw(2, "1003", `EXAMPLE\bob`, winusers.StateActive, false))
	m.SessionEvent(EvLogoff, 2)
	waitFor(t, 5*time.Second, "session_target for bob, long before FollowWait ends", func() bool {
		tt, _ := up.lastTarget()["target"].(map[string]any)
		return tt != nil && tt["sid"] == tsid+"1003"
	})
	if up.ended() != nil || l.attempts() != 3 {
		t.Fatalf("ended = %v, launches = %d", up.ended(), l.attempts())
	}
}

// Guard: the logon screen was the place, and the person who left is not waited for to leave again.
func TestKeptConsoleIDRetryAfterTheLogonScreenTakesTheSamePerson(t *testing.T) {
	m, up, l := keptConsole(t, 6*time.Second) // nobody on the id: the logon screen after a third of the wait
	l.failNextLaunch(func() { l.setUsers(lw(2, "1001", `EXAMPLE\aaron`, winusers.StateActive, false)) })
	l.setUsers()
	m.SessionEvent(EvLogoff, 2)
	waitFor(t, 10*time.Second, "active again, or ended", func() bool {
		if up.ended() != nil {
			return true
		}
		m.mu.Lock()
		defer m.mu.Unlock()
		return l.attempts() == 3 && sessActive(m) && !curSess(m).moving
	})
	if up.ended() != nil {
		t.Fatalf("ended: %v", up.ended())
	}
	m.mu.Lock()
	sid, win := curSess(m).targetSID, curSess(m).win
	m.mu.Unlock()
	if sid != tsid+"1001" || win != 2 {
		t.Fatalf("pinned to %q in Windows session %d, want alexp in 2", sid, win)
	}
}

func TestKeptConsoleIDRetryWithNobodyTakesTheLogonScreenAtOnce(t *testing.T) {
	m, up, l := keptConsole(t, 30*time.Second) // a third of the wait is 10 s
	l.failNextLaunch(func() { l.setUsers() })  // bob is gone again when the retry looks
	l.setUsers(lw(2, "1003", `EXAMPLE\bob`, winusers.StateActive, false))
	m.SessionEvent(EvLogoff, 2)
	waitFor(t, 5*time.Second, "session_target of the logon screen", func() bool { return up.lastTarget()["screen"] == "logon" })
	if up.ended() != nil || l.attempts() != 3 {
		t.Fatalf("ended = %v, launches = %d", up.ended(), l.attempts())
	}
}

// Guard: a session of an RDS user's own Windows session goes to nobody else's desktop on a retry, neither to the
// console of a user who signed in there nor back to its own Windows session, now listed without a user's SID.
func TestRDSRetryNeverEntersAnotherUsersDesktop(t *testing.T) {
	up := newFakeUp()
	l := newConsoleHooked(grantedNoPrompt)
	m := newReplaceManager(t, up, l, replaceTimeouts(), t.Logf)
	l.setUsers(lw(9, "1001", `EXAMPLE\aaron`, winusers.StateActive, false))
	startLogon(t, m, "r1", "s_1", "no_prompt", tgt("1001", 9))
	if res := up.waitRes(t, "r1"); res["ok"] != true {
		t.Fatalf("start res = %v", res)
	}
	waitTarget(t, up, 9, "desktop")
	// the console's logon screen is chosen, its launch fails, and by the retry others are there
	l.failNextLaunch(func() {
		l.setUsers(lw(3, "1002", `EXAMPLE\alice`, winusers.StateActive, false),
			winusers.User{WinSession: 9, State: winusers.StateActive})
	})
	l.setUsers()
	m.SessionEvent(EvLogoff, 9)
	if e := waitEnded(t, up); e["by"] != "user_logoff" {
		t.Fatalf("ended = %v", e)
	}
	if got := l.triedWins(); !reflect.DeepEqual(got, []uint32{9, 3}) {
		t.Fatalf("launches asked for = %v, want the start's and the failed one only", got)
	}
}

// ---- the operator list ----

var openerAndJoiner = []string{"Ivan Petrov", "Anna Smirnova"}

// When the list changes, as seen from the new helper. The first is a guard: nothing is sent before the hello, and the
// list the helper is shown afterwards is built after the change.
const (
	changeBeforeHello      = "before the new helper's hello"
	changeBeforeActivation = "before the activation"
	changeAfterActivation  = "after the activation"
)

// changeList brings the replacement of r to the moment when, runs change there and lets it finish; the last
// indicator_show of the new helper then names the opener alone. hello is r's hello gate.
func changeList(t *testing.T, r *replaceRig, when string, hello chan struct{}, replace, change func()) {
	t.Helper()
	replace()
	var h *fakeHelper
	confirm := func() {
		h.push(shownMsg)
		waitActiveWith(t, r.m, r.next())
	}
	if when == changeBeforeHello {
		waitFor(t, 5*time.Second, "the new helper to be the session's", func() bool {
			n := r.next()
			r.m.mu.Lock()
			defer r.m.mu.Unlock()
			s := curSess(r.m)
			return n != nil && s != nil && s.hc.h == Helper(n)
		})
		change()
		if got := r.next().sentTypes(); len(got) != 0 {
			t.Fatalf("sent to the new helper before its hello: %v", got)
		}
		close(hello)
		h = recvWithin(t, r.shown, "the new helper's indicator_show")
		confirm()
	} else {
		h = recvWithin(t, r.shown, "the new helper's indicator_show")
		if got := lastIndicatorNames(t, h); !reflect.DeepEqual(got, openerAndJoiner) {
			t.Fatalf("the new helper was shown %v, want %v for this test", got, openerAndJoiner)
		}
		if when == changeAfterActivation {
			confirm()
			change()
		} else {
			change()
			confirm()
		}
	}
	waitIndicatorNames(t, h, openerAndJoiner[:1])
}

// The join's helper is lost while it waits for the indicator. It is held (in the log line of that failure) before it
// takes the name off the list again.
func TestRefusedJoinIsNotNamedByTheNewHelper(t *testing.T) {
	for _, when := range []string{changeBeforeHello, changeBeforeActivation, changeAfterActivation} {
		t.Run(when, func(t *testing.T) {
			var shows atomic.Int32
			first := script{consent: "granted", onShow: func(h *fakeHelper) {
				if shows.Add(1) == 1 {
					h.push(shownMsg) // the start
					return
				}
				_ = h.Close() // the join
			}}
			refusing, resume := make(chan struct{}), make(chan struct{})
			var hold, once sync.Once
			release := func() { once.Do(func() { close(resume) }) }
			logf := func(format string, args ...any) {
				t.Logf(format, args...)
				if strings.Contains(format, "join: indicator not confirmed") {
					hold.Do(func() {
						close(refusing)
						<-resume
					})
				}
			}
			var hello chan struct{}
			if when == changeBeforeHello {
				hello = make(chan struct{})
			}
			r := newReplaceRig(t, "respawn", first, hello, logf)
			t.Cleanup(release) // runs before the Manager's Close
			changeList(t, r, when, hello, func() {
				sendJoin(t, r.m, "j2", "s_1", "no_prompt", "p2", "Anna Smirnova", "manual")
				recvWithin(t, refusing, "the join to fail")
			}, func() {
				release()
				if res := r.up.waitRes(t, "j2"); res["ok"] != false || res["error"] != "helper_failed" {
					t.Fatalf("join res = %v, want helper_failed", res)
				}
			})
		})
	}
}

func TestOperatorWhoLeftDuringAReplacementIsNotNamedByTheNewHelper(t *testing.T) {
	for _, kind := range replaceKinds {
		for _, when := range []string{changeBeforeHello, changeBeforeActivation} {
			t.Run(kind+", "+when, func(t *testing.T) {
				var hello chan struct{}
				if when == changeBeforeHello {
					hello = make(chan struct{})
				}
				r := newReplaceRig(t, kind, granted, hello, t.Logf)
				sendJoin(t, r.m, "j2", "s_1", "no_prompt", "p2", "Anna Smirnova", "manual")
				if res := r.up.waitRes(t, "j2"); res["ok"] != true {
					t.Fatalf("join res = %v", res)
				}
				changeList(t, r, when, hello, r.replace, func() {
					sendLeave(t, r.m, "l1", "s_1", "p2")
					r.up.waitRes(t, "l1")
				})
			})
		}
	}
}
