// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package session

import (
	"encoding/json"
	"errors"
	"fmt"
	"reflect"
	"slices"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/abt-nz/it-support/daemon/core/link"
	"github.com/abt-nz/it-support/daemon/core/winusers"
)

// `screen_error` from the helper to the relay, the context the service writes to its own log, and the counters of the
// pictures of a session (PROTOCOL.md "screen_error"). The service waits for no answer: an old relay ignores the type.

// screenWait bounds a wait for something that must happen; a correct run never gets near it.
const screenWait = 60 * time.Second

// screenTimeouts: nothing here depends on a timer running out, so every limit is far away.
func screenTimeouts() Timeouts {
	t := testTimeouts
	t.Hello, t.Indicator, t.Respawn, t.ConsentGrace = screenWait, screenWait, screenWait, screenWait
	t.FollowPoll, t.FollowWait = time.Hour, time.Hour
	return t
}

type logLines struct {
	mu    sync.Mutex
	lines []string
}

func newLogLines(t *testing.T) *logLines {
	l := &logLines{}
	t.Cleanup(func() {
		if t.Failed() {
			t.Logf("service log:\n%s", strings.Join(l.all(), "\n"))
		}
	})
	return l
}

func (l *logLines) logf(format string, args ...any) {
	l.mu.Lock()
	l.lines = append(l.lines, fmt.Sprintf(format, args...))
	l.mu.Unlock()
}

func (l *logLines) all() []string {
	l.mu.Lock()
	defer l.mu.Unlock()
	return slices.Clone(l.lines)
}

func (l *logLines) with(part string) []string {
	var out []string
	for _, s := range l.all() {
		if strings.Contains(s, part) {
			out = append(out, s)
		}
	}
	return out
}

// waitWith waits for the n-th line that holds part and returns it.
func (l *logLines) waitWith(t *testing.T, part string, n int) string {
	t.Helper()
	waitFor(t, screenWait, fmt.Sprintf("log line %d with %q", n, part), func() bool { return len(l.with(part)) >= n })
	return l.with(part)[n-1]
}

func (u *fakeUp) screenErrors() []map[string]any {
	u.mu.Lock()
	defer u.mu.Unlock()
	var out []map[string]any
	for _, m := range u.msgs {
		if m["t"] == "screen_error" {
			out = append(out, m)
		}
	}
	return out
}

func waitScreenErrors(t *testing.T, u *fakeUp, n int) []map[string]any {
	t.Helper()
	waitFor(t, screenWait, fmt.Sprintf("%d screen_error on the uplink", n), func() bool { return len(u.screenErrors()) >= n })
	return u.screenErrors()
}

func screenErr(code, step string, errno any) map[string]any {
	return map[string]any{"t": "screen_error", "code": code, "step": step, "errno": errno}
}

func forwarded(sid, code, step string, errno uint32) map[string]any {
	return map[string]any{"t": "screen_error", "session_id": sid, "code": code, "step": step, "errno": float64(errno)}
}

type counts struct{ in, dropped, sent, failed uint64 }

func picCounts(t *testing.T, m *Manager, sid string) counts {
	t.Helper()
	m.mu.Lock()
	defer m.mu.Unlock()
	s := m.lookupLocked(sid)
	if s == nil {
		t.Fatalf("no session %s", sid)
	}
	return counts{s.pics.in.Load(), s.pics.dropped.Load(), s.pics.sent.Load(), s.pics.failed.Load()}
}

func waitCounts(t *testing.T, m *Manager, sid string, want counts) {
	t.Helper()
	var got counts
	end := time.Now().Add(screenWait)
	for got = picCounts(t, m, sid); got != want; got = picCounts(t, m, sid) {
		if time.Now().After(end) {
			t.Fatalf("counters %+v, want %+v", got, want)
		}
		time.Sleep(5 * time.Millisecond)
	}
}

// screenSession is one active session over a plain launcher, with a captured log.
func screenSession(t *testing.T, up Uplink, fu *fakeUp, tm Timeouts) (*Manager, *fakeHelper, *logLines) {
	t.Helper()
	l := &fakeLauncher{scripts: []script{granted}}
	logs := newLogLines(t)
	m := New(up, l, tm, logs.logf)
	t.Cleanup(m.Close)
	return m, activate(t, m, fu, l, "s_1"), logs
}

func streamMsg(t *testing.T, sid string, monitor int) link.Message {
	return msg(t, map[string]any{"t": "screen_config", "session_id": sid, "monitor": monitor, "fps_max": 10, "quality": 60, "keyframe": true})
}

func stopMsg(t *testing.T, sid string) link.Message {
	return msg(t, map[string]any{"t": "session_stop", "session_id": sid, "reason": "operator_close"})
}

func TestScreenErrorIsForwardedWithTheServicesOwnSessionID(t *testing.T) {
	up := newFakeUp()
	_, h, _ := screenSession(t, up, up, screenTimeouts())

	forged := screenErr("capture", "bitblt", 5)
	forged["session_id"], forged["text"], forged["id"] = "s_other", "free text", "x1"
	h.push(forged)
	h.push(forged) // every time: the limit is the relay's
	h.push(screenErr("monitors", "missing", 0))
	h.push(screenErr("capture", "get_dc", uint64(4294967295)))
	got := waitScreenErrors(t, up, 4)
	want := []map[string]any{
		forwarded("s_1", "capture", "bitblt", 5), forwarded("s_1", "capture", "bitblt", 5),
		forwarded("s_1", "monitors", "missing", 0), forwarded("s_1", "capture", "get_dc", 4294967295),
	}
	if !reflect.DeepEqual(got, want) {
		t.Fatalf("on the uplink %v, want %v", got, want)
	}
	// no answer is waited for (an old relay gives none): the session goes on
	h.pushBin(tile(1, link.TileFlagEndOfFrame))
	waitFor(t, screenWait, "a tile on the uplink", func() bool { return up.binCount() == 1 })
	if up.count("session_ended") != 0 {
		t.Fatal("the session ended")
	}
}

func TestScreenErrorOutsideTheListsIsNotForwarded(t *testing.T) {
	up := newFakeUp()
	_, h, _ := screenSession(t, up, up, screenTimeouts())

	h.push(screenErr("capture", "jpeg", 0))    // a step of another code
	h.push(screenErr("network", "bitblt", 0))  // unknown code
	h.push(screenErr("capture", "PC text", 0)) // unknown step
	h.push(screenErr("", "", 0))
	for _, errno := range []any{-1, int64(4294967296), 5.5, "5", true, []int{5}} {
		h.push(screenErr("capture", "bitblt", errno))
	}
	h.push(screenErr("encode", "jpeg", 0)) // the helper's messages are handled in order: the last one is the marker
	got := waitScreenErrors(t, up, 1)
	if want := []map[string]any{forwarded("s_1", "encode", "jpeg", 0)}; !reflect.DeepEqual(got, want) {
		t.Fatalf("on the uplink %v, want only %v", got, want)
	}
}

func TestScreenErrorBeforeTheIndicatorIsNotForwardedAndItsTilesCountAsDropped(t *testing.T) {
	up := newFakeUp()
	l := &fakeLauncher{scripts: []script{{consent: "granted", indicator: ""}}} // the test confirms it
	logs := newLogLines(t)
	m := New(up, l, screenTimeouts(), logs.logf)
	t.Cleanup(m.Close)
	m.OnMessage(startMsg(t, "r1", "s_1", "ask"))
	waitFor(t, screenWait, "indicator_show", func() bool { h := l.helper(0); return h != nil && h.hasSent("indicator_show") })
	h := l.helper(0)
	h.push(screenErr("capture", "get_dc", 1))
	h.pushBin(tile(1, link.TileFlagEndOfFrame))
	h.push(map[string]any{"t": "indicator_state", "shown": true})
	if res := up.waitRes(t, "r1"); res["ok"] != true {
		t.Fatalf("start: %v", res)
	}
	waitCounts(t, m, "s_1", counts{in: 1, dropped: 1})
	h.push(screenErr("capture", "bitblt", 2))
	got := waitScreenErrors(t, up, 1)
	if want := []map[string]any{forwarded("s_1", "capture", "bitblt", 2)}; !reflect.DeepEqual(got, want) {
		t.Fatalf("on the uplink %v, want only %v", got, want)
	}
}

func TestScreenErrorOfAHelperThatIsNotCurrentIsDropped(t *testing.T) {
	up := newFakeUp()
	m, _, _ := screenSession(t, up, up, screenTimeouts())
	m.mu.Lock()
	s := m.lookupLocked("s_1")
	cur := s.hc
	m.mu.Unlock()
	raw, _ := json.Marshal(screenErr("capture", "bitblt", 5))

	m.onScreenError(s, newHelperConn(cur.h, cur.gen+1), raw)
	if got := up.screenErrors(); len(got) != 0 {
		t.Fatalf("of another helper: %v", got)
	}
	m.onScreenError(s, cur, raw)
	if got := up.screenErrors(); len(got) != 1 {
		t.Fatalf("of the current helper: %v", got)
	}
	m.OnMessage(stopMsg(t, "s_1"))
	waitFor(t, screenWait, "the end", func() bool { return !m.Active() })
	m.onScreenError(s, cur, raw)
	if got := up.screenErrors(); len(got) != 1 {
		t.Fatalf("after the end: %v", got)
	}
}

func TestNoPictureLineCarriesTheContextAndNoLogin(t *testing.T) {
	up := newFakeUp()
	user := winusers.User{WinSession: 2, SID: tsid + "1002", Login: `EXAMPLE\alice`, State: winusers.StateActive, Console: true}
	l := &fakeTL{fakeLauncher: &fakeLauncher{scripts: []script{granted}}, users: []winusers.User{user}, defWin: 2, defOK: true, gone: map[uint32]bool{}}
	logs := newLogLines(t)
	m := New(up, l, screenTimeouts(), logs.logf)
	t.Cleanup(m.Close)
	m.OnMessage(startMsg(t, "r1", "s_1", "ask"))
	if res := up.waitRes(t, "r1"); res["ok"] != true {
		t.Fatalf("start: %v", res)
	}
	h := l.helper(0)
	h.push(map[string]any{"t": "monitors", "list": []link.Monitor{
		{I: 0, W: 1920, H: 1080, Primary: true}, {I: 1, X: 1920, W: 2560, H: 1440}}})
	m.OnMessage(streamMsg(t, "s_1", 1))
	waitFor(t, screenWait, "stream_start", func() bool { return h.hasSent("stream_start") })

	const monitors = "monitor 1 of 2 (0: 1920x1080+0+0 primary, 1: 2560x1440+1920+0)"
	const pictures = "pictures: from the helper 0, dropped 0, sent 0, send errors 0"
	h.push(screenErr("capture", "bitblt", 5))
	want := "session s_1: no picture: capture/bitblt errno=5; " + monitors +
		"; Windows session 2 active console locked=false; input desktop default; " + pictures
	if got := logs.waitWith(t, "no picture", 1); got != want {
		t.Fatalf("log line\n%s\nwant\n%s", got, want)
	}

	setUsers := func(us ...winusers.User) {
		l.tmu.Lock()
		l.users = us
		l.tmu.Unlock()
	}
	user.State, user.Console, user.Locked = winusers.StateDisconnected, false, true
	setUsers(user)
	h.push(screenErr("desktop", "open", 5))
	want = "session s_1: no picture: desktop/open errno=5; " + monitors +
		"; Windows session 2 disconnected locked=true; input desktop default; " + pictures
	if got := logs.waitWith(t, "no picture", 2); got != want {
		t.Fatalf("log line\n%s\nwant\n%s", got, want)
	}

	setUsers()
	h.push(screenErr("capture", "get_dc", 0))
	if got := logs.waitWith(t, "no picture", 3); !strings.Contains(got, "; Windows session 2, no user listed; ") {
		t.Fatalf("log line %s", got)
	}

	// the lines of `screen_error` and of the counters; the line that pins the Windows session is not one of them
	m.OnMessage(stopMsg(t, "s_1"))
	logs.waitWith(t, "session s_1: pictures: ", 1)
	for _, line := range logs.with("pictures: ") {
		for _, secret := range []string{"alice", "EXAMPLE", tsid} {
			if strings.Contains(line, secret) {
				t.Errorf("the log names the user: %s", line)
			}
		}
	}
}

func TestNoPictureLineOfAPlainLauncherNamesOnlyTheWindowsSession(t *testing.T) {
	up := newFakeUp()
	m, h, logs := screenSession(t, up, up, screenTimeouts())
	m.OnMessage(streamMsg(t, "s_1", 0))
	waitFor(t, screenWait, "stream_start", func() bool { return h.hasSent("stream_start") })
	h.push(screenErr("capture", "bitblt", 0))
	line := logs.waitWith(t, "no picture", 1)
	// the monitors of the hello
	for _, part := range []string{"capture/bitblt errno=0", "monitor 0 of 1 (0: 1280x720+0+0 primary)", "; Windows session "} {
		if !strings.Contains(line, part) {
			t.Errorf("%q is not in %s", part, line)
		}
	}
	for _, part := range []string{"locked=", "no user listed"} {
		if strings.Contains(line, part) {
			t.Errorf("%q is in %s", part, line)
		}
	}
}

func TestNoPictureLineIsWrittenForANewCauseOrAfterPictures(t *testing.T) {
	up := newFakeUp()
	_, h, logs := screenSession(t, up, up, screenTimeouts())
	a, b := screenErr("capture", "bitblt", 5), screenErr("desktop", "open", 5)

	h.push(a)
	h.push(a)
	h.push(b)
	logs.waitWith(t, "no picture: desktop/open", 1)
	h.pushBin(tile(1, link.TileFlagEndOfFrame))
	h.push(b) // the same cause, but a picture came between
	logs.waitWith(t, "no picture: desktop/open", 2)
	h.push(b)
	h.push(screenErr("capture", "bitblt", 6)) // another errno is another cause; also the marker
	logs.waitWith(t, "no picture: capture/bitblt errno=6", 1)

	got := logs.with("no picture")
	want := []string{"capture/bitblt errno=5", "desktop/open errno=5", "desktop/open errno=5", "capture/bitblt errno=6"}
	if len(got) != len(want) {
		t.Fatalf("%d lines, want %d: %v", len(got), len(want), got)
	}
	for i, w := range want {
		if !strings.Contains(got[i], w) {
			t.Errorf("line %d = %s, want %s", i, got[i], w)
		}
	}
	waitScreenErrors(t, up, 6) // all six went to the relay
}

func TestPictureCountersOfSentTiles(t *testing.T) {
	up := newFakeUp()
	m, h, logs := screenSession(t, up, up, screenTimeouts())
	for i := 1; i <= 3; i++ {
		h.pushBin(tile(uint32(i), link.TileFlagEndOfFrame))
	}
	waitCounts(t, m, "s_1", counts{in: 3, sent: 3})
	h.push(screenErr("capture", "bitblt", 5))
	if line := logs.waitWith(t, "no picture", 1); !strings.HasSuffix(line, "pictures: from the helper 3, dropped 0, sent 3, send errors 0") {
		t.Fatalf("log line %s", line)
	}
}

type failingUp struct{ *fakeUp }

func (failingUp) SendBinary([]byte) error { return errors.New("link down") }

func TestPictureCountersOfSendErrors(t *testing.T) {
	up := newFakeUp()
	m, h, _ := screenSession(t, failingUp{up}, up, screenTimeouts())
	// keyframes: the first send error asks for one, and a delta tile behind it would be dropped instead of failing
	const flags = link.TileFlagKeyframe | link.TileFlagEndOfFrame
	h.pushBin(tile(1, flags))
	waitCounts(t, m, "s_1", counts{in: 1, failed: 1}) // a full picture that has not begun to be sent is replaced by the next
	h.pushBin(tile(2, flags))
	waitCounts(t, m, "s_1", counts{in: 2, failed: 2})
}

// stuckUp holds every tile in SendBinary until release is closed.
type stuckUp struct {
	*fakeUp
	release chan struct{}
	held    *atomic.Int32
}

func (u stuckUp) SendBinary(f []byte) error {
	u.held.Add(1)
	<-u.release
	return u.fakeUp.SendBinary(f)
}

// Every tile from the helper ends up in exactly one of sent, dropped and send errors, also when the queue overflows.
func TestPictureCountersAddUpWhenTheQueueIsFull(t *testing.T) {
	up := newFakeUp()
	stuck := stuckUp{fakeUp: up, release: make(chan struct{}), held: new(atomic.Int32)}
	release := sync.OnceFunc(func() { close(stuck.release) })
	m, h, _ := screenSession(t, stuck, up, screenTimeouts())
	t.Cleanup(release) // before m.Close
	n := tileQueueCap + 20
	for i := 1; i <= n; i++ {
		h.pushBin(tile(uint32(i), link.TileFlagEndOfFrame))
	}
	h.push(screenErr("capture", "bitblt", 5)) // marker: the service has taken every tile
	waitScreenErrors(t, up, 1)
	if c := picCounts(t, m, "s_1"); c.in != uint64(n) || c.dropped == 0 {
		t.Fatalf("with a full queue: %+v, want in=%d and some dropped", c, n)
	}
	release()
	waitFor(t, screenWait, "every tile counted once", func() bool {
		c := picCounts(t, m, "s_1")
		return c.in == uint64(n) && c.failed == 0 && c.sent+c.dropped == c.in && c.sent == uint64(up.binCount())
	})
}

// A tile without end-of-frame waits in the service for the next one; here it is thrown away.
func pendingTile(t *testing.T) (*Manager, *fakeUp, *logLines) {
	t.Helper()
	up := newFakeUp()
	tm := screenTimeouts()
	tm.EOFIdle = time.Hour // the tile stays pending
	m, h, logs := screenSession(t, up, up, tm)
	h.pushBin(tile(1, 0))
	h.push(screenErr("capture", "bitblt", 5)) // marker: the tile has been taken
	waitScreenErrors(t, up, 1)
	return m, up, logs
}

func TestPictureCountersOfAPendingTileThrownAwayByARestart(t *testing.T) {
	m, _, _ := pendingTile(t)
	m.OnMessage(streamMsg(t, "s_1", 0))
	waitCounts(t, m, "s_1", counts{in: 1, dropped: 1})
}

func TestSessionEndWritesThePictureCounters(t *testing.T) {
	m, _, logs := pendingTile(t)
	m.OnMessage(stopMsg(t, "s_1"))
	logs.waitWith(t, "session s_1: ended (", 1)
	lines := logs.all()
	index := func(part string) int {
		return slices.IndexFunc(lines, func(s string) bool { return strings.Contains(s, part) })
	}
	at := index("session s_1: pictures: from the helper 1, dropped 1, sent 0, send errors 0")
	if at < 0 || at > index("session s_1: ended (") {
		t.Fatalf("no pictures line before the end: %q", lines)
	}
}

func TestScreenErrorsAndCountersOfTwoSessionsDoNotMix(t *testing.T) {
	up := newFakeUp()
	l := newParTL(4)
	logs := newLogLines(t)
	m := New(up, l, screenTimeouts(), logs.logf)
	t.Cleanup(m.Close)
	parStartOK(t, m, up, "s_1", 2, 1)
	parStartOK(t, m, up, "s_2", 3, 2)
	h1, h2 := l.h("s_1"), l.h("s_2")

	h1.push(screenErr("capture", "bitblt", 5))
	h2.push(screenErr("desktop", "open", 6))
	waitScreenErrors(t, up, 2)
	h1.pushTile(tile(1, link.TileFlagEndOfFrame))
	h1.pushTile(tile(2, link.TileFlagEndOfFrame))
	h2.pushTile(tile(1, link.TileFlagEndOfFrame))
	waitCounts(t, m, "s_1", counts{in: 2, sent: 2})
	waitCounts(t, m, "s_2", counts{in: 1, sent: 1})

	for _, want := range []map[string]any{forwarded("s_1", "capture", "bitblt", 5), forwarded("s_2", "desktop", "open", 6)} {
		if !slices.ContainsFunc(up.screenErrors(), func(m map[string]any) bool { return reflect.DeepEqual(m, want) }) {
			t.Errorf("%v is not on the uplink: %v", want, up.screenErrors())
		}
	}
	for part, win := range map[string]string{
		"session s_1: no picture: capture/bitblt errno=5": "Windows session 2 ",
		"session s_2: no picture: desktop/open errno=6":   "Windows session 3 ",
	} {
		if line := logs.waitWith(t, part, 1); !strings.Contains(line, win) {
			t.Errorf("%s: want %s", line, win)
		}
	}
}
