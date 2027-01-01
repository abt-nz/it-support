// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build !windows

package helper

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net"
	"reflect"
	"slices"
	"strings"
	"sync"
	"testing"
	"time"
	"unicode/utf16"

	"github.com/abt-nz/it-support/daemon/core/link"
)

// The runner's part of a paste (PROTOCOL.md "Entering text by paste"): the two jobs of the desktop worker, the wait
// between them, the one paste_result and what a run that ends does. The clipboard is a fake Paster; the real one is
// in paste_windows_test.go.

// pasteScript is what the fake does with the next paste. A zero time: never.
type pasteScript struct {
	code       string
	noRun      bool // the clipboard was not changed
	read, lost time.Duration
	backs      []string // answers of PutBack, the last one repeats; none: restored
	asked      string
	reader     string                                      // what Reader() says from the start
	readerRead string                                      // what it says once the text has been read, as the real one does
	readAtEnd  bool                                        // the read comes in the last moment: End finds the text taken
	in         func(send func(func() error) (bool, error)) // runs inside BeginPaste
	noKeep     bool                                        // Keep says no
	atKeep     func(*fakePaste)                            // runs inside Keep
	left       bool                                        // what Left() says
}

type fakePaste struct {
	f          *fakeFollower
	read, lost chan struct{}
	readOnce   sync.Once
	lostOnce   sync.Once

	mu             sync.Mutex
	backs          []string
	asked          string
	reader         string
	readerRead     string
	readAtEnd      bool
	beganAt, gotAt time.Time
	puts           []time.Time
	ends           int

	noKeep      bool
	atKeep      func(*fakePaste)
	left        bool
	keeps       int
	keptAt      time.Time
	triesAtKeep int
	running     int           // calls of PutBack that have not returned
	misuse      []string      // calls that the contract of PasteRun does not allow
	tried       chan struct{} // one for every PutBack
	firstEnd    chan struct{} // closed by the first End
}

func (p *fakePaste) giveRead() {
	p.readOnce.Do(func() {
		p.mu.Lock()
		p.gotAt = time.Now()
		if p.readerRead != "" {
			p.reader = p.readerRead
		}
		p.mu.Unlock()
		close(p.read)
	})
}

func (p *fakePaste) lose()                 { p.lostOnce.Do(func() { close(p.lost) }) }
func (p *fakePaste) Read() <-chan struct{} { return p.read }
func (p *fakePaste) Lost() <-chan struct{} { return p.lost }
func (p *fakePaste) Asked() string         { return p.asked }
func (p *fakePaste) Reader() string {
	p.mu.Lock()
	defer p.mu.Unlock()
	return p.reader
}

// wrong notes a call that must not happen; under p.mu.
func (p *fakePaste) wrong(is bool, what string) {
	if is {
		p.misuse = append(p.misuse, what)
	}
}

func (p *fakePaste) Keep() bool {
	p.mu.Lock()
	p.wrong(p.running > 0, "Keep while a PutBack runs")
	p.wrong(p.ends > 0, "Keep after End")
	p.keeps++
	p.wrong(p.keeps > 1, "Keep twice")
	p.triesAtKeep = len(p.puts)
	p.mu.Unlock()
	if p.atKeep != nil {
		p.atKeep(p)
	}
	p.mu.Lock()
	defer p.mu.Unlock()
	p.keptAt = time.Now()
	return !p.noKeep
}

func (p *fakePaste) Left() bool {
	p.mu.Lock()
	defer p.mu.Unlock()
	return p.left
}

func (p *fakePaste) setLeft(left bool) {
	p.mu.Lock()
	defer p.mu.Unlock()
	p.left = left
}

// setBacks changes what the next tries answer: the clipboard is let go, or somebody else has changed it.
func (p *fakePaste) setBacks(words ...string) {
	p.mu.Lock()
	defer p.mu.Unlock()
	p.backs = words
}

// waitTries waits until PutBack has been called n times in all.
func (p *fakePaste) waitTries(t *testing.T, n int) {
	t.Helper()
	timeout := time.After(5 * time.Second)
	for {
		if puts, _ := p.done(); len(puts) >= n {
			return
		}
		select {
		case <-p.tried:
		case <-timeout:
			puts, _ := p.done()
			t.Fatalf("PutBack %d times within 5 s, want %d", len(puts), n)
		}
	}
}

func (p *fakePaste) waitEnd(t *testing.T) {
	t.Helper()
	select {
	case <-p.firstEnd:
	case <-time.After(3 * time.Second):
		t.Fatal("End was not called")
	}
}

func (p *fakePaste) PutBack() string {
	p.mu.Lock()
	p.wrong(p.running > 0, "two PutBack at once")
	p.wrong(p.ends > 0, "PutBack after End")
	p.running++
	p.mu.Unlock()
	p.f.note("putback")
	p.mu.Lock()
	defer p.mu.Unlock()
	p.running--
	p.puts = append(p.puts, time.Now())
	select {
	case p.tried <- struct{}{}:
	default:
	}
	if len(p.backs) == 0 {
		return "restored"
	}
	word := p.backs[0]
	if len(p.backs) > 1 {
		p.backs = p.backs[1:]
	}
	return word
}

func (p *fakePaste) End() {
	if p.readAtEnd {
		p.giveRead()
	}
	p.mu.Lock()
	defer p.mu.Unlock()
	p.wrong(p.running > 0, "End while a PutBack runs")
	p.ends++
	if p.ends == 1 {
		close(p.firstEnd)
	}
}

func (p *fakePaste) done() (puts []time.Time, ends int) {
	p.mu.Lock()
	defer p.mu.Unlock()
	return slices.Clone(p.puts), p.ends
}

// pasteBackend is the stub backend that can paste, follows a scripted desktop and shows a prompt.
type pasteBackend struct {
	Backend
	f      *fakeFollower
	began  chan *fakePaste // every call of BeginPaste
	shown  chan *ConsentCountdown
	closed chan chan struct{}
	abort  chan struct{}
	gone   chan error
	setc   chan string // every call of SetClipboardText

	mu       sync.Mutex
	pastes   []*fakePaste
	setErr   error // of SetClipboardText
	getErr   error // of GetClipboardText
	script   pasteScript
	texts    []string
	untils   []time.Time
	clipGets int
}

func newPasteBackend(s pasteScript) *pasteBackend {
	return &pasteBackend{Backend: newBackend(), f: &fakeFollower{kinds: []string{"default"}}, script: s,
		began: make(chan *fakePaste, 32), shown: make(chan *ConsentCountdown, 4), closed: make(chan chan struct{}, 4),
		abort: make(chan struct{}), gone: make(chan error, 1), setc: make(chan string, 32)}
}

func (b *pasteBackend) set(s pasteScript) {
	b.mu.Lock()
	defer b.mu.Unlock()
	b.script = s
}

func (b *pasteBackend) calls() (texts []string, untils []time.Time, clipGets int) {
	b.mu.Lock()
	defer b.mu.Unlock()
	return slices.Clone(b.texts), slices.Clone(b.untils), b.clipGets
}

func (b *pasteBackend) BeginPaste(text []uint16, until time.Time, send func(func() error) (bool, error)) (PasteRun, string) {
	b.f.note("begin")
	b.mu.Lock()
	s := b.script
	b.texts, b.untils = append(b.texts, string(utf16.Decode(text))), append(b.untils, until)
	b.mu.Unlock()
	p := &fakePaste{f: b.f, read: make(chan struct{}), lost: make(chan struct{}), backs: slices.Clone(s.backs),
		asked: s.asked, reader: s.reader, readerRead: s.readerRead, readAtEnd: s.readAtEnd, beganAt: time.Now(),
		noKeep: s.noKeep, atKeep: s.atKeep, left: s.left, tried: make(chan struct{}, 64), firstEnd: make(chan struct{})}
	b.mu.Lock()
	b.pastes = append(b.pastes, p)
	b.mu.Unlock()
	if s.in != nil {
		s.in(send)
	}
	if s.read > 0 {
		time.AfterFunc(s.read, p.giveRead)
	}
	if s.lost > 0 {
		time.AfterFunc(s.lost, p.lose)
	}
	b.began <- p
	if s.noRun {
		return nil, s.code
	}
	return p, s.code
}

func (b *pasteBackend) AttachInputDesktop() (string, error) { return b.f.AttachInputDesktop() }
func (b *pasteBackend) AbortChan() <-chan struct{}          { return b.abort }
func (b *pasteBackend) IndicatorLost() <-chan error         { return b.gone }

func (b *pasteBackend) SendInputEvents([]ResolvedInputEvent) error {
	b.f.note("input")
	return nil
}

func (b *pasteBackend) GetClipboardText() (string, error) {
	b.mu.Lock()
	defer b.mu.Unlock()
	b.clipGets++
	if b.getErr != nil {
		return "", b.getErr
	}
	return "from-pc", nil
}

func (b *pasteBackend) SetClipboardText(text string) error {
	b.mu.Lock()
	err := b.setErr
	b.mu.Unlock()
	b.setc <- text
	return err
}

func (b *pasteBackend) clipErrors(set, get error) {
	b.mu.Lock()
	defer b.mu.Unlock()
	b.setErr, b.getErr = set, get
}

// misuses are the calls of all runs that the contract of PasteRun does not allow.
func (b *pasteBackend) misuses() (out []string) {
	b.mu.Lock()
	defer b.mu.Unlock()
	for _, p := range b.pastes {
		p.mu.Lock()
		out = append(out, p.misuse...)
		p.mu.Unlock()
	}
	return out
}

func (b *pasteBackend) ShowConsentDialog(_ ConsentRequestMsg, countdown *ConsentCountdown) {
	b.shown <- countdown
}

func (b *pasteBackend) CloseConsentDialog() <-chan struct{} {
	gone := make(chan struct{})
	b.closed <- gone
	return gone
}

// pasteRig is a whole run of the helper over a pipe.
type pasteRig struct {
	*promptRun // its send and next; its backend is not used
	b          *pasteBackend
	r          *runner
	ended      chan struct{}
	n          int
}

func startPasteRig(t *testing.T, b *pasteBackend, times pasteTimes, show bool) *pasteRig {
	t.Helper()
	a, peer := net.Pipe()
	ctx, cancel := context.WithCancel(context.Background())
	r := &runner{conn: &safeConn{c: a}, backend: b, sessionID: "t1", pasteT: times}
	rig := &pasteRig{promptRun: &promptRun{t: t, peer: peer, in: make(chan map[string]any, 1024)}, b: b, r: r,
		ended: make(chan struct{})}
	go func() {
		defer close(rig.ended)
		_ = r.run(ctx)
	}()
	go func() {
		for {
			_, payload, err := ReadFrame(peer)
			if err != nil {
				return
			}
			var m map[string]any
			if json.Unmarshal(payload, &m) == nil {
				rig.in <- m
			}
		}
	}()
	t.Cleanup(func() {
		cancel()
		_ = peer.Close()
		select {
		case <-rig.ended:
		case <-time.After(5 * time.Second):
			t.Error("the run did not end")
		}
		if wrong := b.misuses(); len(wrong) != 0 {
			t.Errorf("calls of a paste run: %q", wrong)
		}
	})
	rig.next("hello", 3*time.Second)
	if show {
		rig.show()
	}
	return rig
}

func (g *pasteRig) show() {
	g.t.Helper()
	g.send(IndicatorShowMsg{T: "indicator_show", Operator: "Ann", Kind: "ai"})
	if st := g.next("indicator_state", 3*time.Second); st["shown"] != true {
		g.t.Fatalf("not shown: %v", st)
	}
}

// paste sends one paste that expires in ttl and returns its req.
func (g *pasteRig) paste(text string, ttl time.Duration) string {
	g.t.Helper()
	g.n++
	req := fmt.Sprintf("req-%d", g.n)
	g.send(map[string]any{"t": "paste", "req": req, "text": text, "expires": time.Now().Add(ttl).UnixMilli()})
	return req
}

func (g *pasteRig) begun() *fakePaste {
	g.t.Helper()
	select {
	case p := <-g.b.began:
		return p
	case <-time.After(3 * time.Second):
		g.t.Fatal("BeginPaste was not called")
	}
	return nil
}

// result wants the next paste_result to be exactly this one.
func (g *pasteRig) result(req, code, clipboard string) {
	g.t.Helper()
	want := map[string]any{"t": "paste_result", "req": req}
	if code != "" {
		want["error"] = code
	}
	if clipboard != "" {
		want["clipboard"] = clipboard
	}
	if got := g.next("paste_result", 5*time.Second); !reflect.DeepEqual(got, want) {
		g.t.Errorf("paste_result = %v, want %v", got, want)
	}
}

func (g *pasteRig) noResult(d time.Duration) {
	g.t.Helper()
	end := time.After(d)
	for {
		select {
		case m := <-g.in:
			if m["t"] == "paste_result" {
				g.t.Fatalf("an unwanted paste_result: %v", m)
			}
			g.kept = append(g.kept, m)
		case <-end:
			return
		}
	}
}

const pasteWords = "typed marker \u043c\u0435\u0442\u043a\u0430 \U0001D11E"

func TestPasteRestoresAfterTheReadAndTheSettle(t *testing.T) {
	const settle = 300 * time.Millisecond
	b := newPasteBackend(pasteScript{read: 150 * time.Millisecond})
	g := startPasteRig(t, b, pasteTimes{read: 10 * time.Second, settle: settle}, true)
	expires := time.Now().Add(5 * time.Second).UnixMilli()
	g.send(map[string]any{"t": "paste", "req": "a", "text": pasteWords, "expires": expires})
	p := g.begun()
	g.result("a", "", "restored")
	puts, ends := p.done()
	if len(puts) != 1 || ends != 1 {
		t.Fatalf("PutBack %d times, End %d times", len(puts), ends)
	}
	if d := puts[0].Sub(p.gotAt); p.gotAt.IsZero() || d < settle {
		t.Errorf("the clipboard was put back %v after the read, want at least %v", d, settle)
	}
	texts, untils, _ := b.calls()
	if len(texts) != 1 || texts[0] != pasteWords || untils[0].UnixMilli() != expires {
		t.Errorf("BeginPaste got %q until %v", texts, untils)
	}
}

func TestPasteNotReadIsAnErrorAndTheClipboardComesBack(t *testing.T) {
	const wait = 300 * time.Millisecond
	b := newPasteBackend(pasteScript{asked: "other"})
	g := startPasteRig(t, b, pasteTimes{read: wait, settle: time.Millisecond}, true)
	g.paste("a", 5*time.Second)
	p := g.begun()
	want := map[string]any{"t": "paste_result", "req": "req-1", "error": "not_read", "clipboard": "restored", "asked": "other"}
	if got := g.next("paste_result", 5*time.Second); !reflect.DeepEqual(got, want) {
		t.Errorf("paste_result = %v, want %v", got, want)
	}
	puts, ends := p.done()
	if len(puts) != 1 || ends != 1 || puts[0].Sub(p.beganAt) < wait {
		t.Errorf("PutBack %d times, End %d times; want one, after the wait of %v", len(puts), ends, wait)
	}
}

func TestPasteAClipboardTakenByAnotherEndsTheWaits(t *testing.T) {
	// before the read: not read; after it: entered all the same
	b := newPasteBackend(pasteScript{lost: 100 * time.Millisecond, backs: []string{"changed_by_other"}})
	g := startPasteRig(t, b, pasteTimes{read: time.Minute, settle: time.Minute}, true)
	g.result(g.paste("a", 5*time.Second), "not_read", "changed_by_other")
	b.set(pasteScript{read: 50 * time.Millisecond, lost: 200 * time.Millisecond, backs: []string{"changed_by_other"}})
	g.result(g.paste("b", 5*time.Second), "", "changed_by_other")
}

func TestPasteTriesAgainToPutTheClipboardBack(t *testing.T) {
	const every = 30 * time.Millisecond
	b := newPasteBackend(pasteScript{})
	g := startPasteRig(t, b, pasteTimes{read: 10 * time.Second, settle: time.Millisecond, every: every,
		waitEvery: time.Hour}, true)
	for _, c := range []struct {
		backs  []string
		noKeep bool
		want   string
		goesOn bool // the answer comes with the run still waiting
		tries  int
	}{
		{[]string{"not_restored", "not_restored", "not_restored", "restored"}, false, "restored", false, 4},
		{[]string{"changed_by_other"}, false, "changed_by_other", false, 1},
		{[]string{"not_restored"}, true, "not_restored", false, 8},
		{[]string{"not_restored"}, false, "not_restored", true, 8}, // the last one: it leaves a restore waiting
	} {
		// read: the paste is a success whatever became of the clipboard
		b.set(pasteScript{read: time.Millisecond, backs: c.backs, noKeep: c.noKeep})
		req := g.paste("a", 5*time.Second)
		p := g.begun()
		wantEnds := 1
		if c.goesOn {
			g.pending(req, "", false)
			wantEnds = 0
		} else {
			g.result(req, "", c.want)
		}
		puts, ends := p.done()
		if len(puts) != c.tries || ends != wantEnds {
			t.Errorf("%v: PutBack %d times, End %d times, want %d and %d", c.backs, len(puts), ends, c.tries, wantEnds)
		}
		for i := 1; i < len(puts); i++ {
			if d := puts[i].Sub(puts[i-1]); d < every {
				t.Errorf("%v: try %d came %v after the one before", c.backs, i+1, d)
			}
		}
	}
}

func TestPasteCodesOfBeginPaste(t *testing.T) {
	b := newPasteBackend(pasteScript{})
	g := startPasteRig(t, b, pasteTimes{read: time.Minute, settle: time.Minute}, true)
	// nothing was changed: no clipboard word, nothing to put back
	for _, code := range []string{"secure_desktop", "no_focus", "own_window", "modifier_held", "clipboard_busy",
		"clipboard_not_text", "clipboard_failed"} {
		b.set(pasteScript{code: code, noRun: true})
		req := g.paste("a", 5*time.Second)
		p := g.begun()
		g.result(req, code, "")
		if puts, _ := p.done(); len(puts) != 0 {
			t.Errorf("%s: PutBack %d times", code, len(puts))
		}
	}
	// the clipboard was changed: put back at once, nobody waits for a read; the code wins even over a read
	for _, code := range []string{"busy", "keys_failed", "clipboard_failed", "prompt_open"} {
		for _, read := range []time.Duration{0, time.Nanosecond} {
			b.set(pasteScript{code: code, read: read})
			req := g.paste("a", 5*time.Second)
			p := g.begun()
			g.result(req, code, "restored") // within 5 s: neither wait of a minute was taken
			if puts, ends := p.done(); len(puts) != 1 || ends != 1 {
				t.Errorf("%s: PutBack %d times, End %d times", code, len(puts), ends)
			}
		}
	}
}

func TestPasteOneAtATime(t *testing.T) {
	b := newPasteBackend(pasteScript{})
	g := startPasteRig(t, b, pasteTimes{read: 500 * time.Millisecond, settle: time.Millisecond}, true)
	first := g.paste("a", 5*time.Second)
	g.begun()
	g.result(g.paste("b", 5*time.Second), "busy", "")
	g.result(first, "not_read", "restored")
	// right behind the result the next one is taken
	third := g.paste("c", 5*time.Second)
	g.begun()
	g.result(third, "not_read", "restored")
	if texts, _, _ := b.calls(); !slices.Equal(texts, []string{"a", "c"}) {
		t.Errorf("BeginPaste got %q", texts)
	}
}

func TestPasteKeepsClipGetOut(t *testing.T) {
	b := newPasteBackend(pasteScript{})
	g := startPasteRig(t, b, pasteTimes{read: time.Minute, settle: time.Millisecond}, true)
	req := g.paste("a", 5*time.Second)
	p := g.begun()
	g.send(map[string]any{"t": "clip_get"})
	if m := g.next("clip", 3*time.Second); m["error"] != "busy" || m["text"] != "" {
		t.Errorf("clip during a paste: %v", m)
	}
	if _, _, n := b.calls(); n != 0 {
		t.Errorf("the clipboard was read %d times during the paste", n)
	}
	p.giveRead()
	g.result(req, "", "restored")
	g.send(map[string]any{"t": "clip_get"})
	if m := g.next("clip", 3*time.Second); m["text"] != "from-pc" {
		t.Errorf("clip after the paste: %v", m)
	}
}

// The jobs of a paste take their turn on the desktop worker among the input; the wait for the read is outside it.
func TestPasteSharesTheWorkerAndWaitsOutsideIt(t *testing.T) {
	b := newPasteBackend(pasteScript{})
	g := startPasteRig(t, b, pasteTimes{read: time.Minute, settle: time.Millisecond}, true)
	key := map[string]any{"t": "input", "ev": []map[string]any{keyMsg("KeyA", true)}}
	g.send(key)
	req := g.paste("a", 5*time.Second)
	g.send(key)
	p := g.begun()
	events := func() (all, ours []string) {
		b.f.mu.Lock()
		defer b.f.mu.Unlock()
		all = slices.Clone(b.f.events)
		for _, e := range all {
			if e != "attach" {
				ours = append(ours, e)
			}
		}
		return all, ours
	}
	want := []string{"input", "begin", "input"}
	for end := time.Now().Add(3 * time.Second); ; time.Sleep(5 * time.Millisecond) {
		if _, ours := events(); slices.Equal(ours, want) {
			break
		} else if time.Now().After(end) {
			t.Fatalf("on the worker: %v, want %v while the read is waited for", ours, want)
		}
	}
	g.noResult(200 * time.Millisecond)
	p.giveRead()
	g.result(req, "", "restored")
	all, _ := events()
	for _, job := range []string{"begin", "putback"} {
		if i := slices.Index(all, job); i < 1 || all[i-1] != "attach" {
			t.Errorf("%s was not a job of the worker: %v", job, all)
		}
	}
}

func TestPasteExpired(t *testing.T) {
	b := newPasteBackend(pasteScript{read: time.Millisecond})
	g := startPasteRig(t, b, pasteTimes{}, true)
	g.result(g.paste("a", -time.Millisecond), "busy", "")
	if texts, _, _ := b.calls(); len(texts) != 0 {
		t.Errorf("BeginPaste was called: %q", texts)
	}
}

func TestPasteIsRefusedOnTheSecureDesktop(t *testing.T) {
	for name, f := range map[string]*fakeFollower{
		"logon or UAC screen":  {kinds: []string{"winlogon"}},
		"desktop not attached": {err: errors.New("cannot attach")},
	} {
		t.Run(name, func(t *testing.T) {
			b := newPasteBackend(pasteScript{read: time.Millisecond})
			b.f = f
			g := startPasteRig(t, b, pasteTimes{}, true)
			g.result(g.paste("a", 5*time.Second), "secure_desktop", "")
			if texts, _, _ := b.calls(); len(texts) != 0 {
				t.Errorf("BeginPaste was called: %q", texts)
			}
		})
	}
}

func TestPasteWhileAPromptIsUp(t *testing.T) {
	b := newPasteBackend(pasteScript{read: time.Millisecond})
	g := startPasteRig(t, b, pasteTimes{settle: time.Millisecond}, true)
	g.send(map[string]any{"t": "consent_request", "operator": "Bob", "mode": "ask", "kind": "manual", "timeout_s": 60, "join": true})
	var c *ConsentCountdown
	select {
	case c = <-b.shown:
	case <-time.After(3 * time.Second):
		t.Fatal("no prompt")
	}
	g.result(g.paste("a", 5*time.Second), "prompt_open", "")
	if texts, _, _ := b.calls(); len(texts) != 0 {
		t.Errorf("BeginPaste was called: %q", texts)
	}
	// counted as one refused press
	m := g.next("input_refused", 8*time.Second)
	if m["window"] != "prompt" || m["by"] != "agent" || m["count"] != float64(1) {
		t.Errorf("input_refused = %v", m)
	}
	c.Grant()
	select {
	case gone := <-b.closed:
		close(gone)
	case <-time.After(3 * time.Second):
		t.Fatal("the prompt was not closed")
	}
	for end := time.Now().Add(3 * time.Second); ; time.Sleep(20 * time.Millisecond) {
		g.paste("b", 5*time.Second)
		got := g.next("paste_result", 3*time.Second)
		if got["error"] == nil {
			break
		}
		if got["error"] != "prompt_open" || time.Now().After(end) {
			t.Fatalf("after the prompt: %v", got)
		}
	}
}

// ctrl+v goes through the gate that stops input while a prompt is up: one may have come since the job began.
func TestPasteChordGoesThroughTheGate(t *testing.T) {
	type out struct {
		paused bool
		err    error
		ran    bool
	}
	got := make(chan out, 2)
	boom := errors.New("boom")
	b := newPasteBackend(pasteScript{})
	var g *pasteRig
	b.set(pasteScript{read: time.Millisecond, in: func(send func(func() error) (bool, error)) {
		try := func() {
			var o out
			o.paused, o.err = send(func() error { o.ran = true; return boom })
			got <- o
		}
		try()
		g.r.gate.pause()
		defer g.r.gate.resume()
		try()
	}})
	g = startPasteRig(t, b, pasteTimes{settle: time.Millisecond}, true)
	g.paste("a", 5*time.Second)
	g.next("paste_result", 5*time.Second)
	if o := <-got; o.paused || !o.ran || !errors.Is(o.err, boom) {
		t.Errorf("no prompt: %+v", o)
	}
	if o := <-got; !o.paused || o.ran || o.err != nil {
		t.Errorf("prompt up: %+v", o)
	}
}

func TestPasteNeedsTheIndicator(t *testing.T) {
	b := newPasteBackend(pasteScript{read: time.Millisecond})
	g := startPasteRig(t, b, pasteTimes{settle: time.Millisecond}, false)
	g.paste("a", 5*time.Second)
	g.noResult(400 * time.Millisecond)
	g.show()
	g.result(g.paste("b", 5*time.Second), "", "restored")
	g.send(IndicatorHideMsg{T: "indicator_hide"})
	g.paste("c", 5*time.Second)
	g.noResult(400 * time.Millisecond)
	if texts, _, _ := b.calls(); !slices.Equal(texts, []string{"b"}) {
		t.Errorf("BeginPaste got %q", texts)
	}
}

// plainBackend hides every optional interface of the backend inside it.
type plainBackend struct{ Backend }

func TestPasteUnsupportedWithoutAPaster(t *testing.T) {
	a, peer := net.Pipe()
	ctx, cancel := context.WithCancel(context.Background())
	r := &runner{conn: &safeConn{c: a}, backend: &plainBackend{newBackend()}, sessionID: "t1"}
	ended := make(chan struct{})
	go func() {
		defer close(ended)
		_ = r.run(ctx)
	}()
	g := &promptRun{t: t, peer: peer, in: make(chan map[string]any, 64)}
	go func() {
		for {
			_, payload, err := ReadFrame(peer)
			if err != nil {
				return
			}
			var m map[string]any
			if json.Unmarshal(payload, &m) == nil {
				g.in <- m
			}
		}
	}()
	t.Cleanup(func() {
		cancel()
		_ = peer.Close()
		<-ended
	})
	g.next("hello", 3*time.Second)
	g.send(IndicatorShowMsg{T: "indicator_show", Operator: "Ann", Kind: "ai"})
	g.next("indicator_state", 3*time.Second)
	g.send(map[string]any{"t": "paste", "req": "a", "text": "a", "expires": time.Now().Add(5 * time.Second).UnixMilli()})
	want := map[string]any{"t": "paste_result", "req": "a", "error": "unsupported"}
	if got := g.next("paste_result", 3*time.Second); !reflect.DeepEqual(got, want) {
		t.Errorf("paste_result = %v, want %v", got, want)
	}
}

// The quick EXE draws its own indicator around the platform's backend.
func TestPasteFindsThePasterInsideTheSurfaceWrapper(t *testing.T) {
	b := newPasteBackend(pasteScript{})
	if got := pasterOf(&surfaceBackend{Backend: b}); got != Paster(b) {
		t.Errorf("behind the wrapper: %v", got)
	}
	if got := pasterOf(b); got != Paster(b) {
		t.Errorf("without one: %v", got)
	}
	if got := pasterOf(&surfaceBackend{Backend: newBackend()}); got != nil {
		t.Errorf("the stub can paste: %v", got)
	}
}

// A run that ends does not leave our text on the clipboard: PutBack runs while the desktop worker still does, and
// the run waits for it.
func TestPasteRunThatEndsPutsTheClipboardBack(t *testing.T) {
	ways := map[string]func(*pasteRig){
		"pipe closed":    func(g *pasteRig) { _ = g.peer.Close() },
		"abort":          func(g *pasteRig) { close(g.b.abort) },
		"indicator lost": func(g *pasteRig) { g.b.gone <- errors.New("the window is gone") },
	}
	scripts := map[string]struct {
		s     pasteScript
		tries int // 0: two or more, and given up
	}{
		"waiting for the read":     {pasteScript{}, 1},
		"after the read":           {pasteScript{read: time.Millisecond}, 1},
		"after an unverified read": {pasteScript{read: time.Millisecond, readerRead: "unverified"}, 1},
		"clipboard locked":         {pasteScript{backs: []string{"not_restored", "not_restored", "restored"}}, 3},
		"clipboard kept":           {pasteScript{backs: []string{"not_restored"}}, 0},
	}
	for way, end := range ways {
		for name, c := range scripts {
			t.Run(strings.ReplaceAll(way+", "+name, " ", "_"), func(t *testing.T) {
				b := newPasteBackend(c.s)
				times := pasteTimes{read: time.Minute, settle: time.Minute, unverified: time.Minute}
				if c.s.readerRead != "" {
					times.settle = time.Millisecond // only the long one is left to wait in
				}
				g := startPasteRig(t, b, times, true)
				g.paste("a", 5*time.Second)
				p := g.begun()
				time.Sleep(50 * time.Millisecond)
				if puts, _ := p.done(); len(puts) != 0 {
					t.Fatal("put back before the run ended")
				}
				began := time.Now()
				end(g)
				select {
				case <-g.ended:
				case <-time.After(5 * time.Second):
					t.Fatal("the run did not end")
				}
				// the service kills the helper 2 s after it closed the pipe
				if d := time.Since(began); d > 1900*time.Millisecond {
					t.Errorf("the run took %v to end", d)
				}
				puts, ends := p.done()
				switch {
				case c.tries > 0 && (len(puts) != c.tries || ends != 1):
					t.Errorf("PutBack %d times, End %d times, want %d and 1", len(puts), ends, c.tries)
				case c.tries == 0 && len(puts) < 2:
					t.Errorf("PutBack %d times, want it tried again", len(puts))
				}
			})
		}
	}
}

// unverified wants the next paste_result to be a success that says who read the text could not be told.
func (g *pasteRig) unverified(req, clipboard string) {
	g.t.Helper()
	want := map[string]any{"t": "paste_result", "req": req, "clipboard": clipboard, "reader": "unverified"}
	if got := g.next("paste_result", 5*time.Second); !reflect.DeepEqual(got, want) {
		g.t.Errorf("paste_result = %v, want %v", got, want)
	}
}

// After a reader that could not be told the text stays longer; after any other the short time, as before.
func TestPasteStaysLongerAfterAReadWithoutAWindow(t *testing.T) {
	const settle, long = 100 * time.Millisecond, 900 * time.Millisecond
	b := newPasteBackend(pasteScript{})
	g := startPasteRig(t, b, pasteTimes{read: 10 * time.Second, settle: settle, unverified: long}, true)
	stayed := func(p *fakePaste) time.Duration {
		t.Helper()
		puts, ends := p.done()
		if len(puts) != 1 || ends != 1 {
			t.Fatalf("PutBack %d times, End %d times", len(puts), ends)
		}
		p.mu.Lock()
		defer p.mu.Unlock()
		if p.gotAt.IsZero() {
			t.Fatal("never read")
		}
		return puts[0].Sub(p.gotAt)
	}

	// the word comes with the read, which is some time after ctrl+v
	b.set(pasteScript{read: 150 * time.Millisecond, readerRead: "unverified"})
	req := g.paste("a", 5*time.Second)
	p := g.begun()
	g.unverified(req, "restored")
	if d := stayed(p); d < long {
		t.Errorf("unverified: put back %v after the read, want at least %v", d, long)
	}

	b.set(pasteScript{read: 150 * time.Millisecond})
	req = g.paste("b", 5*time.Second)
	p = g.begun()
	g.result(req, "", "restored") // no reader field
	if d := stayed(p); d < settle || d >= long {
		t.Errorf("a known reader: put back %v after the read, want %v and less than %v", d, settle, long)
	}
}

func TestPasteSettleTimes(t *testing.T) {
	if pasteSettle != 500*time.Millisecond || pasteSettleUnverified != 1500*time.Millisecond {
		t.Errorf("settle %v and unverified %v, want 500ms and 1.5s", pasteSettle, pasteSettleUnverified)
	}
	got := pasteTimes{}.withDefaults()
	if got.settle != 500*time.Millisecond || got.unverified != 1500*time.Millisecond {
		t.Errorf("by default: settle %v and unverified %v, want 500ms and 1.5s", got.settle, got.unverified)
	}
}

func TestPasteAClipboardTakenByAnotherEndsTheLongSettle(t *testing.T) {
	b := newPasteBackend(pasteScript{read: 50 * time.Millisecond, lost: 200 * time.Millisecond,
		readerRead: "unverified", backs: []string{"changed_by_other"}})
	g := startPasteRig(t, b, pasteTimes{read: time.Minute, settle: time.Millisecond, unverified: time.Minute}, true)
	g.unverified(g.paste("a", 5*time.Second), "changed_by_other") // within 5 s: the minute was not waited out
}

// A reader goes with a success only, whatever the clipboard side says.
func TestPasteReaderOnlyWithASuccess(t *testing.T) {
	b := newPasteBackend(pasteScript{})
	g := startPasteRig(t, b, pasteTimes{read: 200 * time.Millisecond, settle: time.Millisecond,
		unverified: time.Millisecond}, true)
	for _, code := range []string{"busy", "keys_failed", "clipboard_failed", "prompt_open"} {
		b.set(pasteScript{code: code, read: time.Nanosecond, reader: "unverified"})
		req := g.paste("a", 5*time.Second)
		g.begun()
		g.result(req, code, "restored")
	}
	b.set(pasteScript{reader: "unverified"}) // never read
	req := g.paste("a", 5*time.Second)
	g.begun()
	g.result(req, "not_read", "restored")
}

// A read in the last moment before the restore is a success, and who read is asked for after the end.
func TestPasteReaderOfAReadInTheLastMoment(t *testing.T) {
	b := newPasteBackend(pasteScript{readerRead: "unverified", readAtEnd: true})
	g := startPasteRig(t, b, pasteTimes{read: 100 * time.Millisecond, settle: time.Millisecond}, true)
	req := g.paste("a", 5*time.Second)
	g.begun()
	g.unverified(req, "restored")
}

func TestPasteChromiumClass(t *testing.T) {
	for name, want := range map[string]bool{
		"Chrome_WidgetWin_0":            true,
		"Chrome_WidgetWin_1":            true,
		"Chrome_WidgetWin_12":           true,
		"Chrome_RenderWidgetHostHWND":   true,
		"":                              false,
		"Edit":                          false,
		"MozillaWindowClass":            false,
		"chrome_widgetwin_1":            false,
		"CHROME_RENDERWIDGETHOSTHWND":   false,
		"Chrome_RenderWidgetHostHWND_1": false,
		"Chrome_WidgetWin":              false,
		"Chrome_SystemMessageWindow":    false,
		"My Chrome_WidgetWin_1":         false,
	} {
		if got := pasteChromiumClass(name); got != want {
			t.Errorf("pasteChromiumClass(%q) = %v, want %v", name, got, want)
		}
	}
}

// ---- a restore that goes on after the answer ----

// frame is the oldest frame of one of these types not yet returned: their order is the runner's.
func (g *pasteRig) frame(within time.Duration, types ...string) map[string]any {
	g.t.Helper()
	for i, m := range g.kept {
		if typ, _ := m["t"].(string); slices.Contains(types, typ) {
			g.kept = slices.Delete(g.kept, i, i+1)
			return m
		}
	}
	timeout := time.After(within)
	for {
		select {
		case m := <-g.in:
			if typ, _ := m["t"].(string); slices.Contains(types, typ) {
				return m
			}
			g.kept = append(g.kept, m)
		case <-timeout:
			g.t.Fatalf("none of %v within %v", types, within)
		}
	}
}

// quiet wants no frame of these types, from before or for d.
func (g *pasteRig) quiet(d time.Duration, types ...string) {
	g.t.Helper()
	wanted := func(m map[string]any) bool {
		typ, _ := m["t"].(string)
		return slices.Contains(types, typ)
	}
	if i := slices.IndexFunc(g.kept, wanted); i >= 0 {
		g.t.Fatalf("an unwanted frame: %v", g.kept[i])
	}
	end := time.After(d)
	for {
		select {
		case m := <-g.in:
			if wanted(m) {
				g.t.Fatalf("an unwanted frame: %v", m)
			}
			g.kept = append(g.kept, m)
		case <-end:
			return
		}
	}
}

// pending wants the next paste_result to say, and no more than that, that the restore goes on.
func (g *pasteRig) pending(req, code string, textLeft bool) {
	g.t.Helper()
	want := map[string]any{"t": "paste_result", "req": req, "clipboard": "not_restored", "clipboard_retry": "pending"}
	if code != "" {
		want["error"] = code
	}
	if textLeft {
		want["text_left"] = true
	}
	if got := g.next("paste_result", 5*time.Second); !reflect.DeepEqual(got, want) {
		g.t.Errorf("paste_result = %v, want %v", got, want)
	}
}

// restoreMsg wants m to be exactly this paste_restore.
func (g *pasteRig) restoreMsg(m map[string]any, req, result string, textLeft bool) {
	g.t.Helper()
	want := map[string]any{"t": "paste_restore", "req": req, "result": result}
	if textLeft {
		want["text_left"] = true
	}
	if !reflect.DeepEqual(m, want) {
		g.t.Errorf("paste_restore = %v, want %v", m, want)
	}
}

func (g *pasteRig) restore(req, result string, textLeft bool) {
	g.t.Helper()
	g.restoreMsg(g.frame(5*time.Second, "paste_restore"), req, result, textLeft)
}

// waiting sends a paste whose clipboard stays closed and returns once it is answered: its restore goes on.
func (g *pasteRig) waiting(s pasteScript) (p *fakePaste, req string) {
	g.t.Helper()
	s.backs, s.read = []string{"not_restored"}, time.Millisecond
	g.b.set(s)
	req = g.paste("a", 5*time.Second)
	p = g.begun()
	g.pending(req, "", s.left)
	return p, req
}

// waitTimes are the short waits of these tests; with waitEvery of an hour no timer tries while a test looks.
func waitTimes(waitEvery time.Duration) pasteTimes {
	return pasteTimes{read: 10 * time.Second, settle: time.Millisecond, every: 2 * time.Millisecond, waitEvery: waitEvery}
}

func (g *pasteRig) clipGet() {
	g.t.Helper()
	g.send(map[string]any{"t": "clip_get"})
}

func (g *pasteRig) wantClipBusy(m map[string]any) {
	g.t.Helper()
	if m["t"] != "clip" || m["error"] != "busy" || (m["text"] != nil && m["text"] != "") {
		g.t.Errorf("want clip busy without a text, got %v", m)
	}
}

func TestPasteRestoreGoesOnAfterTheAnswer(t *testing.T) {
	const every = 60 * time.Millisecond
	b := newPasteBackend(pasteScript{})
	g := startPasteRig(t, b, waitTimes(every), true)
	p, req := g.waiting(pasteScript{})
	p.waitTries(t, 12) // the 8 of the paste and four that wait
	g.quiet(0, "paste_result", "paste_restore")
	if _, ends := p.done(); ends != 0 {
		t.Fatal("the run was ended while the restore waits")
	}
	p.setBacks("restored")
	g.restore(req, "restored", false)
	p.waitEnd(t)
	g.quiet(3*every, "paste_result", "paste_restore")
	puts, ends := p.done()
	p.mu.Lock()
	keeps, keptAt, before := p.keeps, p.keptAt, p.triesAtKeep
	p.mu.Unlock()
	if keeps != 1 || before != 8 || ends != 1 {
		t.Errorf("Keep %d times after %d tries, End %d times; want once after 8, and one End", keeps, before, ends)
	}
	if d := puts[8].Sub(keptAt); d < every {
		t.Errorf("the first try that waits came %v after Keep, want %v or more", d, every)
	}
	// From Keep, which is before the ticker: the n-th tick never comes before n*every after it, and a stall only makes
	// this longer. A gap between two tries would shrink when the earlier one ran late.
	if d := puts[11].Sub(keptAt); d < 4*every {
		t.Errorf("the fourth try that waits came %v after Keep, want %v or more", d, 4*every)
	}
}

// Whether the text was read is looked at after Keep: until then it can still be given.
func TestPasteRestoreAnswersNotReadOnlyAfterKeep(t *testing.T) {
	for name, c := range map[string]struct {
		read bool
		code string
	}{
		"read while it is kept": {true, ""},
		"never read":            {false, "not_read"},
	} {
		t.Run(name, func(t *testing.T) {
			inKeep, release := make(chan struct{}), make(chan struct{})
			b := newPasteBackend(pasteScript{backs: []string{"not_restored"}, atKeep: func(p *fakePaste) {
				close(inKeep)
				select {
				case <-release:
				case <-time.After(5 * time.Second):
				}
				if c.read {
					p.giveRead()
				}
			}})
			times := waitTimes(time.Hour)
			times.read = 50 * time.Millisecond
			g := startPasteRig(t, b, times, true)
			req := g.paste("a", 5*time.Second)
			g.begun()
			select {
			case <-inKeep:
			case <-time.After(5 * time.Second):
				t.Fatal("Keep was not called")
			}
			g.quiet(100*time.Millisecond, "paste_result")
			// Keep is not on the desktop worker, which answers meanwhile; and the paste is still in flight
			g.clipGet()
			g.wantClipBusy(g.frame(3*time.Second, "clip"))
			close(release)
			g.pending(req, c.code, false)
		})
	}
}

func TestPasteRestoreSaysThatTheTextMayBeLeft(t *testing.T) {
	b := newPasteBackend(pasteScript{})
	g := startPasteRig(t, b, waitTimes(20*time.Millisecond), true)
	for _, c := range []struct{ atAnswer, later bool }{
		{true, true},
		{true, false}, // somebody has emptied the clipboard since: asked again for the later message
		{false, false},
	} {
		p, req := g.waiting(pasteScript{left: c.atAnswer})
		p.setLeft(c.later)
		p.setBacks("restored")
		g.restore(req, "restored", c.later)
		p.waitEnd(t)
	}
}

func TestPasteRestoreGivesUpAfterTheLimit(t *testing.T) {
	const limit = 200 * time.Millisecond
	b := newPasteBackend(pasteScript{})
	times := waitTimes(20 * time.Millisecond)
	times.waitFor = limit
	g := startPasteRig(t, b, times, true)
	p, req := g.waiting(pasteScript{left: true})
	g.restore(req, "expired", true)
	p.mu.Lock()
	keptAt := p.keptAt
	p.mu.Unlock()
	if d := time.Since(keptAt); d < limit {
		t.Errorf("given up %v after Keep, want %v or more", d, limit)
	}
	p.waitEnd(t)
	puts, _ := p.done()
	g.quiet(100*time.Millisecond, "paste_result", "paste_restore")
	if after, ends := p.done(); len(after) != len(puts) || ends != 1 {
		t.Errorf("after the limit: PutBack %d -> %d, End %d times", len(puts), len(after), ends)
	}
	// nothing waits any more: a new paste is taken
	b.set(pasteScript{read: time.Millisecond})
	next := g.paste("b", 5*time.Second)
	g.begun()
	g.result(next, "", "restored")
}

func TestPasteRestoreEndsWhenAnotherChangesTheClipboard(t *testing.T) {
	t.Run("while it waits", func(t *testing.T) {
		b := newPasteBackend(pasteScript{})
		g := startPasteRig(t, b, waitTimes(time.Hour), true)
		p, req := g.waiting(pasteScript{})
		p.setBacks("changed_by_other")
		p.lose()
		g.restore(req, "changed_by_other", false) // at once: the next tick is an hour away
		p.waitEnd(t)
		if puts, ends := p.done(); len(puts) != 9 || ends != 1 {
			t.Errorf("PutBack %d times, End %d times, want 9 and 1", len(puts), ends)
		}
	})
	// before the waiting begins: the answer says it, and nothing waits
	tries := slices.Repeat([]string{"not_restored"}, 8) // of the paste; the look after Keep finds the change
	for name, c := range map[string]struct {
		s    pasteScript
		code string
	}{
		"lost when it is kept": {pasteScript{read: time.Millisecond, atKeep: (*fakePaste).lose}, ""},
		"lost before the read": {pasteScript{lost: 20 * time.Millisecond}, "not_read"},
	} {
		t.Run(name, func(t *testing.T) {
			c.s.backs = append(slices.Clone(tries), "changed_by_other")
			b := newPasteBackend(c.s)
			g := startPasteRig(t, b, waitTimes(20*time.Millisecond), true)
			req := g.paste("a", 5*time.Second)
			p := g.begun()
			g.result(req, c.code, "changed_by_other")
			p.waitEnd(t)
			g.quiet(200*time.Millisecond, "paste_restore")
			if _, ends := p.done(); ends != 1 {
				t.Errorf("End %d times", ends)
			}
		})
	}
}

// A wake-up that any program may forge: the clipboard is still the paste's when PutBack does not say otherwise.
func TestPasteRestoreGoesOnAfterAFalseLoss(t *testing.T) {
	for name, s := range map[string]pasteScript{
		"before the tries":   {lost: time.Millisecond},
		"when it is kept":    {atKeep: (*fakePaste).lose},
		"before and at once": {lost: time.Millisecond, atKeep: (*fakePaste).lose},
	} {
		t.Run(name, func(t *testing.T) {
			b := newPasteBackend(pasteScript{})
			g := startPasteRig(t, b, waitTimes(20*time.Millisecond), true)
			s.left = true
			s.backs, s.read = []string{"not_restored"}, time.Millisecond
			b.set(s)
			req := g.paste("a", 5*time.Second)
			p := g.begun()
			g.pending(req, "", true)
			p.waitTries(t, 12) // it goes on trying
			g.quiet(0, "paste_restore")
			p.setBacks("restored")
			g.restore(req, "restored", true)
			p.waitEnd(t)
		})
	}
}

// The program that empties the clipboard may not be done when the wake-up comes: a few tries follow it, no tick needed.
func TestPasteRestoreTriesAFewTimesAfterAWakeUp(t *testing.T) {
	t.Run("the change shows a little later", func(t *testing.T) {
		b := newPasteBackend(pasteScript{})
		g := startPasteRig(t, b, waitTimes(time.Hour), true)
		p, req := g.waiting(pasteScript{})
		p.setBacks("not_restored", "not_restored", "changed_by_other")
		p.lose()
		g.restore(req, "changed_by_other", false)
		p.waitEnd(t)
	})
	t.Run("only a few", func(t *testing.T) {
		b := newPasteBackend(pasteScript{})
		g := startPasteRig(t, b, waitTimes(time.Hour), true)
		p, req := g.waiting(pasteScript{})
		p.lose()
		const want = 8 + 1 + pasteWokenTries // of the paste, of the wake-up and those that follow it
		p.waitTries(t, want)
		g.quiet(4*pasteWokenEvery, "paste_restore")
		if puts, _ := p.done(); len(puts) != want {
			t.Errorf("PutBack %d times, want %d: then only the tick tries", len(puts), want)
		}
		p.setBacks("restored")
		g.clipGet()
		g.restoreMsg(g.frame(3*time.Second, "clip", "paste_restore"), req, "restored", false)
	})
}

func TestPasteRestoreThatCannotBeKept(t *testing.T) {
	b := newPasteBackend(pasteScript{})
	g := startPasteRig(t, b, waitTimes(20*time.Millisecond), true)
	b.set(pasteScript{read: time.Millisecond, backs: []string{"not_restored"}, noKeep: true, left: true})
	req := g.paste("a", 5*time.Second)
	p := g.begun()
	g.result(req, "", "not_restored") // as today: no field, no text_left
	p.waitEnd(t)
	g.quiet(200*time.Millisecond, "paste_restore")
	if puts, ends := p.done(); len(puts) != 8 || ends != 1 {
		t.Errorf("PutBack %d times, End %d times, want 8 and 1", len(puts), ends)
	}
	b.set(pasteScript{read: time.Millisecond})
	next := g.paste("b", 5*time.Second)
	g.begun()
	g.result(next, "", "restored")
}

func TestPasteClipGetTriesTheWaitingRestoreFirst(t *testing.T) {
	b := newPasteBackend(pasteScript{})
	g := startPasteRig(t, b, waitTimes(time.Hour), true)
	p, req := g.waiting(pasteScript{})

	g.clipGet()
	g.wantClipBusy(g.frame(3*time.Second, "clip", "paste_restore"))
	if _, _, n := b.calls(); n != 0 {
		t.Errorf("the clipboard was read %d times while it is not the user's", n)
	}
	if puts, ends := p.done(); len(puts) != 9 || ends != 0 {
		t.Errorf("PutBack %d times, End %d times, want one try more and no End", len(puts), ends)
	}

	p.setBacks("restored")
	g.clipGet()
	g.restoreMsg(g.frame(3*time.Second, "clip", "paste_restore"), req, "restored", false) // before the clip
	if m := g.frame(3*time.Second, "clip"); m["text"] != "from-pc" || m["error"] != nil {
		t.Errorf("clip after the restore: %v", m)
	}
	p.waitEnd(t)

	// right after the restore a read that fails is not an empty clipboard
	p, req = g.waiting(pasteScript{})
	b.clipErrors(nil, errors.New("the clipboard is open elsewhere"))
	p.setBacks("restored")
	g.clipGet()
	g.restoreMsg(g.frame(3*time.Second, "clip", "paste_restore"), req, "restored", false)
	g.wantClipBusy(g.frame(3*time.Second, "clip"))
	// with nothing waiting a read that fails is a refusal, never an empty clipboard
	g.clipGet()
	if m := g.frame(3*time.Second, "clip"); m["error"] != link.PasteClipboardFailed || m["text"] != "" {
		t.Errorf("a read that fails with no restore before it: %v, want clipboard_failed", m)
	}
}

func TestPasteClipSetReplacesTheWaitingRestore(t *testing.T) {
	const text = "invented replacement"
	b := newPasteBackend(pasteScript{})
	g := startPasteRig(t, b, waitTimes(20*time.Millisecond), true)
	p, req := g.waiting(pasteScript{})
	clipSet := func(req string) {
		t.Helper()
		g.send(map[string]any{"t": "clip_set", "req": req, "text": text})
		select {
		case got := <-b.setc:
			if got != text {
				t.Errorf("set %q", got)
			}
		case <-time.After(3 * time.Second):
			t.Fatal("the clipboard was not set")
		}
	}

	// a set that failed replaced nothing
	b.clipErrors(errors.New("refused"), nil)
	clipSet("set-1")
	want := map[string]any{"t": "clip_set_result", "req": "set-1", "error": link.PasteClipboardFailed}
	if m := g.frame(3*time.Second, "clip_set_result"); !reflect.DeepEqual(m, want) {
		t.Errorf("clip_set_result = %v, want %v", m, want)
	}
	g.clipGet()
	g.wantClipBusy(g.frame(3*time.Second, "clip", "paste_restore"))
	if _, ends := p.done(); ends != 0 {
		t.Fatal("the restore was given up by a set that failed")
	}

	b.clipErrors(nil, nil)
	clipSet("set-2")
	// the restore that it ends is told first
	g.restoreMsg(g.frame(3*time.Second, "paste_restore", "clip_set_result"), req, "replaced", false)
	want = map[string]any{"t": "clip_set_result", "req": "set-2"}
	if m := g.frame(3*time.Second, "clip_set_result"); !reflect.DeepEqual(m, want) {
		t.Errorf("clip_set_result = %v, want %v", m, want)
	}
	p.waitEnd(t)
	puts, _ := p.done()
	g.quiet(100*time.Millisecond, "paste_restore")
	if after, ends := p.done(); len(after) != len(puts) || ends != 1 {
		t.Errorf("after the replacement: PutBack %d -> %d, End %d times", len(puts), len(after), ends)
	}
	g.clipGet()
	if m := g.frame(3*time.Second, "clip"); m["text"] != "from-pc" || m["error"] != nil {
		t.Errorf("clip after the replacement: %v", m)
	}
}

func TestPasteNewPasteTriesTheWaitingRestoreFirst(t *testing.T) {
	// newAfter releases the clipboard of p and wants the next paste to put it back and then run, in one job.
	newAfter := func(t *testing.T, g *pasteRig, b *pasteBackend, p *fakePaste, first string) {
		t.Helper()
		p.setBacks("restored")
		b.set(pasteScript{read: time.Millisecond})
		second := g.paste("b", 5*time.Second)
		g.restoreMsg(g.frame(3*time.Second, "paste_restore", "paste_result"), first, "restored", false)
		g.begun()
		g.result(second, "", "restored")
		p.waitEnd(t)
		b.f.mu.Lock()
		events := slices.Clone(b.f.events)
		b.f.mu.Unlock()
		begin := 0 // the last one
		for i, e := range events {
			if e == "begin" {
				begin = i
			}
		}
		if begin < 2 || events[begin-1] != "putback" || events[begin-2] != "attach" {
			t.Errorf("the restore and the new paste are not one job of the worker: %v", events)
		}
	}

	// refusedBefore wants a refusal that comes before the restore: it is not tried and stays waiting.
	refusedBefore := func(t *testing.T, g *pasteRig, b *pasteBackend, p *fakePaste, code string) {
		t.Helper()
		g.result(g.paste("b", 5*time.Second), code, "")
		g.quiet(0, "paste_restore")
		if puts, ends := p.done(); len(puts) != 8 || ends != 0 {
			t.Errorf("PutBack %d times, End %d times: want the restore left waiting", len(puts), ends)
		}
		if texts, _, _ := b.calls(); len(texts) != 1 {
			t.Errorf("BeginPaste was called %d times", len(texts))
		}
	}

	t.Run("still closed", func(t *testing.T) {
		b := newPasteBackend(pasteScript{})
		g := startPasteRig(t, b, waitTimes(time.Hour), true)
		p, first := g.waiting(pasteScript{})
		g.result(g.paste("b", 5*time.Second), "clipboard_busy", "") // no clipboard word: nothing was changed
		if texts, _, _ := b.calls(); len(texts) != 1 {
			t.Errorf("BeginPaste was called %d times, want for the first paste only", len(texts))
		}
		if puts, ends := p.done(); len(puts) != 9 || ends != 0 {
			t.Errorf("PutBack %d times, End %d times, want one try more and no End", len(puts), ends)
		}
		g.quiet(0, "paste_restore")
		newAfter(t, g, b, p, first)
	})
	t.Run("the logon screen is up", func(t *testing.T) {
		b := newPasteBackend(pasteScript{})
		g := startPasteRig(t, b, waitTimes(time.Hour), true)
		p, first := g.waiting(pasteScript{})
		desktop := func(kind string) {
			b.f.mu.Lock()
			defer b.f.mu.Unlock()
			b.f.kinds = []string{kind}
		}
		desktop("winlogon")
		refusedBefore(t, g, b, p, "secure_desktop")
		desktop("default")
		newAfter(t, g, b, p, first)
	})
	t.Run("a prompt is up", func(t *testing.T) {
		b := newPasteBackend(pasteScript{})
		g := startPasteRig(t, b, waitTimes(time.Hour), true)
		p, first := g.waiting(pasteScript{})
		g.r.gate.pause()
		refusedBefore(t, g, b, p, "prompt_open")
		g.r.gate.resume()
		newAfter(t, g, b, p, first)
	})
}

func TestPasteRunThatEndsTriesTheWaitingRestoreOnceMore(t *testing.T) {
	ways := map[string]func(*pasteRig){
		"pipe closed":    func(g *pasteRig) { _ = g.peer.Close() },
		"abort":          func(g *pasteRig) { close(g.b.abort) },
		"indicator lost": func(g *pasteRig) { g.b.gone <- errors.New("the window is gone") },
	}
	for way, end := range ways {
		for name, released := range map[string]bool{"let go": true, "still closed": false} {
			t.Run(strings.ReplaceAll(way+", "+name, " ", "_"), func(t *testing.T) {
				b := newPasteBackend(pasteScript{})
				g := startPasteRig(t, b, waitTimes(time.Hour), true)
				p, _ := g.waiting(pasteScript{})
				if released {
					p.setBacks("restored")
				}
				began := time.Now()
				end(g)
				select {
				case <-g.ended:
				case <-time.After(5 * time.Second):
					t.Fatal("the run did not end")
				}
				// the service kills the helper 2 s after it closed the pipe
				if d := time.Since(began); d > 1900*time.Millisecond {
					t.Errorf("the run took %v to end", d)
				}
				puts, ends := p.done()
				switch {
				case ends != 1:
					t.Errorf("End %d times when the run is over", ends)
				case released && len(puts) != 9:
					t.Errorf("PutBack %d times, want one more than the 8 of the paste", len(puts))
				case !released && len(puts) < 10:
					t.Errorf("PutBack %d times, want two or more at the end of the run", len(puts))
				}
			})
		}
	}
}

func TestPasteRestoreTimes(t *testing.T) {
	if pasteWaitEvery != time.Second || pasteWaitFor != 30*time.Minute {
		t.Errorf("a restore that waits tries every %v for %v, want 1s and 30m", pasteWaitEvery, pasteWaitFor)
	}
	got := pasteTimes{}.withDefaults()
	if got.waitEvery != time.Second || got.waitFor != 30*time.Minute {
		t.Errorf("by default: every %v for %v, want 1s and 30m", got.waitEvery, got.waitFor)
	}
}
