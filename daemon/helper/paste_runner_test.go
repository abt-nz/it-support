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

func (p *fakePaste) PutBack() string {
	p.f.note("putback")
	p.mu.Lock()
	defer p.mu.Unlock()
	p.puts = append(p.puts, time.Now())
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
	p.ends++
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

	mu       sync.Mutex
	script   pasteScript
	texts    []string
	untils   []time.Time
	clipGets int
}

func newPasteBackend(s pasteScript) *pasteBackend {
	return &pasteBackend{Backend: newBackend(), f: &fakeFollower{kinds: []string{"default"}}, script: s,
		began: make(chan *fakePaste, 32), shown: make(chan *ConsentCountdown, 4), closed: make(chan chan struct{}, 4),
		abort: make(chan struct{}), gone: make(chan error, 1)}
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
		asked: s.asked, reader: s.reader, readerRead: s.readerRead, readAtEnd: s.readAtEnd, beganAt: time.Now()}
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
	return "from-pc", nil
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
	g := startPasteRig(t, b, pasteTimes{read: 10 * time.Second, settle: time.Millisecond, every: every}, true)
	for _, c := range []struct {
		backs []string
		want  string
		tries int
	}{
		{[]string{"not_restored", "not_restored", "not_restored", "restored"}, "restored", 4},
		{[]string{"changed_by_other"}, "changed_by_other", 1},
		{[]string{"not_restored"}, "not_restored", 8},
	} {
		// read: the paste is a success whatever became of the clipboard
		b.set(pasteScript{read: time.Millisecond, backs: c.backs})
		req := g.paste("a", 5*time.Second)
		p := g.begun()
		g.result(req, "", c.want)
		puts, ends := p.done()
		if len(puts) != c.tries || ends != 1 {
			t.Errorf("%v: PutBack %d times, End %d times, want %d and 1", c.backs, len(puts), ends, c.tries)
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
