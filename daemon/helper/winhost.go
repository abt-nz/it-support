// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package helper

import (
	"errors"
	"fmt"
	"io"
	"slices"
	"sync"
	"time"

	"github.com/abt-nz/it-support/daemon/core/link"
)

// windowHost is the helper's end of the process that shows its windows (winmsg.go, winserve.go): the window methods
// of a Backend, done by asking that process. What the process says is a claim. The helper gives Allow, lets remote
// input through again and calls the indicator shown only after its own look at the window.
//
// The process is never restarted. It fails in one of two ways:
//   - ended: it went away by itself. The run ends without a word about the indicator, and the service replaces the
//     helper as it replaces one that died;
//   - broken: it hangs, breaks the protocol or cannot keep a window. The helper ends it and waits for its exit, then
//     refuses the prompt and offers the indicator as lost.
// A process that did not start leaves a dead host: every request fails, and there is no other way to show a window.

// crashLogPath is the crash log that the window process joins, "" = none.
var crashLogPath string

// SetCrashLog names the crash log of this helper, before Run: the process of its windows writes into the same file.
func SetCrashLog(path string) { crashLogPath = path }

// windowProc is the window process as its host needs it: the two ends of the channel, how to end it and to see that
// it has ended, and the looks at its windows from outside. None of these sends a window message.
type windowProc struct {
	in   io.ReadCloser   // from the process
	out  io.WriteCloser  // to it
	kill func()          // ends it; does not wait, and may be called again
	done <-chan struct{} // closed once it was seen to have ended
	exit func() uint32   // its exit code, after done
	// look reads the window with this handle and the screens; false: there is no such window of the process.
	look func(window uint32) (standing, displays, bool)
	// othersVisible reports whether a top-level window of the process other than except is visible; a tooltip and its
	// shadow do not count.
	othersVisible func(except uint32) bool
	// hung reports whether Windows holds the thread of the window for hung.
	hung func(window uint32) bool
}

// hostTimes are the host's waits; tests set their own.
type hostTimes struct {
	ready time.Duration // for the first frame
	show  time.Duration // for the indicator: the answer and the looks together
	look  time.Duration // between two looks at an indicator that is being shown
	gate  time.Duration // between two looks at a prompt that is being closed
	tick  time.Duration // the ticker of tick(); 0: none, the caller ticks
	grace time.Duration // for the result of a move, past the time it was wanted by
	exit  time.Duration // for the process to be gone after it was ended, or for its exit code
	drain time.Duration // for the rest of the channel after the process was seen to have ended
	now   func() time.Time
}

func defaultHostTimes() hostTimes {
	return hostTimes{
		ready: 6 * time.Second, show: 9500 * time.Millisecond, look: checkEvery, gate: 20 * time.Millisecond,
		tick: guardEvery, grace: 300 * time.Millisecond, exit: 300 * time.Millisecond, drain: 200 * time.Millisecond,
		now: time.Now,
	}
}

// Ticks are counted, not time: a PC that wakes from sleep has one late tick.
const (
	pongTicks = 10 // without the pong that is due: the process hangs
	hungTicks = 10 // without a beat while Windows says a window hangs: the window thread hangs
	beatTicks = 32 // without a beat and without a hold: the same, whatever Windows says
	goneTicks = 10 // with beats, and a closed prompt is still there
)

const (
	hostBroken = false
	hostEnded  = true
)

// WindowsError: the process of the helper's windows could not be started, ended by itself or was ended.
type WindowsError struct{ err error }

func (e *WindowsError) Error() string { return "window process: " + e.err.Error() }

func (e *WindowsError) Unwrap() error { return e.err }

var (
	// errWindowsEnded is what ShowIndicator returns when the window process went away by itself: the runner then
	// says nothing about the indicator.
	errWindowsEnded  = errors.New("helper: the windows ended")
	errWindowsClosed = errors.New("helper: the windows are closed")
)

// placeResults and placeReasons are the whole vocabulary of a place_result (PROTOCOL.md §E).
var (
	placeResults = []string{"moved", "unchanged", "refused", "busy"}
	placeReasons = []string{"screen_locked", "being_dragged", "person_placed", "prompt_open", "pointer_near", "too_soon"}
)

// hostPrompt is one prompt, from prompt_open on.
type hostPrompt struct {
	n         uint32
	countdown *ConsentCountdown
	window    uint32        // 0: not reported as shown
	closed    bool          // prompt_closed came
	gone      chan struct{} // what CloseConsentDialog gave: closed once the helper saw the prompt gone
	looks     guardCount    // while it is open
	ticks     int           // with beats, after prompt_close and with the prompt not gone
}

// hostIndicator is what the host knows of the indicator.
type hostIndicator struct {
	last    uint32                 // the number of the latest show
	first   uint32                 // of the first show since the last hide, 0: none
	window  uint32                 // the window that was seen to be shown, 0: none
	up      bool                   // a show succeeded and no hide followed
	showing chan winIndicatorShown // of the show under way, nil: none
	looks   guardCount
	reserve bool // the next show keeps the action rows
	aborted bool // an Abort was read since the last hide
}

// hostLiveness is what the two signals of life say (tick).
type hostLiveness struct {
	due      uint32 // the ping whose pong is awaited, 0: none
	lastPing uint32
	lastBeat uint32
	beaten   bool // a beat came since the last tick
	held     bool // as the latest pong said
	noPong   int  // ticks
	noBeat   int  // ticks since the last beat
	noHold   int  // of them since the person last held a window
}

// windowHost is the state of that end.
type windowHost struct {
	p        windowProc
	t        hostTimes
	queue    chan []byte // frames to write
	abortCh  chan struct{}
	lostCh   chan error
	dead     chan struct{} // closed once the host has stopped and the runner was told
	deadOnce sync.Once
	read     chan struct{} // closed when the reader is done

	// mu guards the rest. It is never held while a frame is sent or anything is waited for.
	mu       sync.Mutex
	stopped  bool        // from here on nothing of the process is taken, and it is asked for nothing
	failed   error       // why it did not start
	end      *windowsEnd // why it stopped later; nil: it runs, or Close stopped it
	onEnd    func(windowsEnd)
	n        uint32 // the last number given
	dropped  int    // messages about a number that is no longer current
	prompt   *hostPrompt
	closing  map[uint32]*hostPrompt // closed prompts by number; they are few, and stay
	lastGone chan struct{}          // of the latest prompt that was closed
	ind      hostIndicator
	places   map[uint32]chan winPlaceResult
	live     hostLiveness
}

var (
	_ ActionShower   = (*windowHost)(nil)
	_ IndicatorMover = (*windowHost)(nil)
	_ WindowsEnder   = (*windowHost)(nil)
)

func newWindowHost(t hostTimes) *windowHost {
	return &windowHost{
		t: t, queue: make(chan []byte, windowQueue), abortCh: make(chan struct{}, 1), lostCh: make(chan error, 1),
		dead: make(chan struct{}), read: make(chan struct{}), closing: map[uint32]*hostPrompt{}, lastGone: noPrompt,
		places: map[uint32]chan winPlaceResult{},
	}
}

// failedWindowHost is the dead host of a window process that was never there.
func failedWindowHost(err error) *windowHost {
	h := newWindowHost(defaultHostTimes())
	h.stopped, h.failed = true, err
	h.shut()
	return h
}

// startWindowHost takes over a process that was just started and waits for its ready. When that does not come it
// ends the process and returns a dead host.
func startWindowHost(p windowProc, t hostTimes) *windowHost {
	h := newWindowHost(t)
	h.p = p
	ready := make(chan error, 1)
	go func() {
		defer close(h.read)
		defer func() { _ = p.in.Close() }()
		err := readReady(p.in)
		ready <- err
		if err == nil {
			h.readFrames()
		}
	}()
	limit := time.NewTimer(t.ready)
	defer limit.Stop()
	var err error
	select {
	case err = <-ready:
	case <-limit.C:
		err = errors.New("it was not ready in time")
	}
	if err != nil {
		h.fail(err)
		return h
	}
	go h.write()
	go h.watchExit()
	if t.tick > 0 {
		go h.ticker()
	}
	return h
}

// readReady takes the first frame: ready, without an error.
func readReady(r io.Reader) error {
	msg, err := readWindowMsg(r, maxFromWindows, fromWindows)
	if err != nil {
		return err
	}
	m, ok := msg.(*winReady)
	if !ok {
		return errors.New("its first message is not ready")
	}
	if m.Error != "" {
		return errors.New(cleanWindowError(m.Error))
	}
	return nil
}

// fail ends a process that was started and leaves the host dead.
func (h *windowHost) fail(err error) {
	h.mu.Lock()
	h.stopped = true
	h.mu.Unlock()
	// A channel that ended says that the process did: its exit code is the reason then.
	byItself := errors.Is(err, io.EOF) || errors.Is(err, io.ErrUnexpectedEOF)
	h.p.kill()
	select {
	case <-h.p.done:
		if byItself {
			err = fmt.Errorf("it ended before it was ready, exit code 0x%X", h.p.exit())
		}
	case <-time.After(h.t.exit):
	}
	_ = h.p.out.Close()
	h.mu.Lock()
	h.failed = err
	h.mu.Unlock()
	h.shut()
}

func (h *windowHost) shut() { h.deadOnce.Do(func() { close(h.dead) }) }

// stop is the one way a running host fails; the first call counts, and a later one returns at once. The runner is told
// first, so that it performs nothing new after it. A broken process is then ended and waited for, for t.exit at most,
// and only after that is the indicator offered as lost, the prompt refused and what waits woken. Never called with mu
// held.
//
// The reader, the writer, the ticker and the exit watcher call it, and the wait is for none of them: done is closed by
// what watches the process itself (windowChild.wait), which needs no goroutine and no lock of the host.
func (h *windowHost) stop(ended bool, why error) {
	h.mu.Lock()
	if h.stopped {
		h.mu.Unlock()
		return
	}
	h.stopped = true
	end := windowsEnd{ended: ended, aborted: h.ind.aborted, err: why}
	h.end = &end
	tell, up := h.onEnd, h.ind.up
	var countdown *ConsentCountdown
	if h.prompt != nil {
		countdown = h.prompt.countdown
	}
	h.mu.Unlock()

	if tell != nil {
		tell(end)
	}
	if !ended {
		h.p.kill()
		select {
		case <-h.p.done:
		case <-time.After(h.t.exit):
		}
		if up {
			select {
			case h.lostCh <- fmt.Errorf("helper: indicator lost: %w", &WindowsError{why}):
			default:
			}
		}
	}
	if countdown != nil {
		countdown.Deny()
	}
	if ended {
		h.p.kill() // it is gone: then the end of its job is sure
	}
	h.shut()
}

// OnWindowsEnd makes windowHost a WindowsEnder. A dead host never calls f: nothing of it ever ran.
func (h *windowHost) OnWindowsEnd(f func(windowsEnd)) {
	h.mu.Lock()
	h.onEnd = f
	end := h.end
	h.mu.Unlock()
	if end != nil {
		f(*end)
	}
}

// Err is why the window process failed, as a *WindowsError: it did not start, ended by itself or was ended. It is
// nil when it did not.
func (h *windowHost) Err() error {
	h.mu.Lock()
	failed, end := h.failed, h.end
	h.mu.Unlock()
	switch {
	case failed != nil:
		return &WindowsError{failed}
	case end == nil:
		return nil
	case end.ended:
		select {
		case <-h.p.done:
			return &WindowsError{fmt.Errorf("%w, exit code 0x%X", end.err, h.p.exit())}
		case <-time.After(h.t.exit):
		}
	}
	return &WindowsError{end.err}
}

// failure is what a call gets that a stopped host cannot serve. Never with mu held.
func (h *windowHost) failure() error {
	h.mu.Lock()
	defer h.mu.Unlock()
	switch {
	case h.failed != nil:
		return &WindowsError{h.failed}
	case h.end == nil:
		return errWindowsClosed
	case h.end.ended:
		return errWindowsEnded
	}
	return &WindowsError{h.end.err}
}

// Close ends the window process at the end of the run: from here on nothing of it is an event. The goroutines that
// read and write close the ends of the channel.
func (h *windowHost) Close() {
	h.mu.Lock()
	h.stopped = true
	h.mu.Unlock()
	h.shut()
	if h.p.kill == nil {
		return // there never was a process
	}
	h.p.kill()
	select {
	case <-h.p.done:
	case <-time.After(h.t.exit):
	}
}

// send queues msg for the window process. It never waits: a full queue breaks the channel. It fails for a message
// that is too large and for a full queue. Never with mu held.
func (h *windowHost) send(msg any) error {
	frame, err := encodeWindowMsg(msg, maxToWindows)
	if err != nil {
		return err
	}
	select {
	case h.queue <- frame:
		return nil
	default:
	}
	h.stop(hostBroken, errors.New("it takes no messages"))
	<-h.dead // also when another goroutine is the one that stops
	return h.failure()
}

func (h *windowHost) write() {
	defer func() { _ = h.p.out.Close() }()
	for {
		select {
		case <-h.dead:
			return
		case frame := <-h.queue:
			if _, err := h.p.out.Write(frame); err != nil {
				h.awaitReader()
				h.stop(hostEnded, fmt.Errorf("it ended by itself: %w", err))
				return
			}
		}
	}
}

// awaitReader gives the reader a moment for what a process that is going wrote before, an Abort among it: a stopped
// host takes nothing.
func (h *windowHost) awaitReader() {
	select {
	case <-h.read:
	case <-h.dead:
	case <-time.After(h.t.drain):
	}
}

// watchExit sees a process that ended while its channel stays open. What it wrote before is taken first.
func (h *windowHost) watchExit() {
	select {
	case <-h.dead:
		return
	case <-h.p.done:
	}
	h.awaitReader()
	h.stop(hostEnded, errors.New("it ended by itself"))
}

// readFrames takes the process's messages, in order, until the channel ends or breaks.
func (h *windowHost) readFrames() {
	rate := newTokenBucket(windowFrameRate, windowFrameBurst)
	for {
		msg, err := readWindowMsg(h.p.in, maxFromWindows, fromWindows)
		if err != nil {
			var bad frameError
			if errors.As(err, &bad) {
				h.stop(hostBroken, fmt.Errorf("it broke the protocol: %w", err))
			} else {
				h.stop(hostEnded, fmt.Errorf("it ended by itself: %w", err))
			}
			return
		}
		if !rate.take(h.t.now()) {
			h.stop(hostBroken, errors.New("it sent too many messages"))
			return
		}
		if err := h.take(msg); err != nil {
			h.stop(hostBroken, err)
			return
		}
	}
}

// take handles one message; an error says why the process is broken. It runs on the reader, and what it does under
// mu never waits: a verdict is given together with the check that the host still runs.
func (h *windowHost) take(msg any) error {
	h.mu.Lock()
	defer h.mu.Unlock()
	if h.stopped {
		return nil
	}
	violation := func(what string) error { return errors.New("it broke the protocol: " + what) }
	// given refuses a number the helper never gave.
	given := func(n uint32) error {
		if n == 0 || n > h.n {
			return violation("a number that was not given")
		}
		return nil
	}
	switch m := msg.(type) {
	case *winPromptShown:
		if err := given(m.N); err != nil {
			return err
		}
		if m.Window == 0 {
			return violation("a shown prompt without a window")
		}
		p := h.promptOf(m.N)
		switch {
		case p == nil:
			h.dropped++
		case p.closed:
			return violation("a prompt shown after it was closed")
		case p.window != 0:
			h.dropped++ // the first handle stays
		default:
			p.window = m.Window // also of a closing one: its window is waited for
		}
	case *winPromptAnswer:
		if err := given(m.N); err != nil {
			return err
		}
		p := h.prompt
		switch {
		case p == nil || p.n != m.N:
			h.dropped++
		case !m.Allow:
			p.countdown.Deny()
		case p.window == 0:
			return violation("Allow before the prompt was shown")
		default:
			if st, _, ok := h.p.look(p.window); ok && st.visible && !st.iconic && st.onMonitor {
				p.countdown.Grant()
			} else {
				p.countdown.Deny()
			}
		}
	case *winPromptClosed:
		if err := given(m.N); err != nil {
			return err
		}
		p := h.promptOf(m.N)
		if p == nil {
			h.dropped++
			break
		}
		p.closed = true
		if p == h.prompt {
			p.countdown.Deny() // not asked for: gone without an answer
		}
	case *winIndicatorShown:
		if err := given(m.N); err != nil {
			return err
		}
		if (m.Window == 0) == (m.Error == "") {
			return violation("an indicator that is neither shown nor refused")
		}
		if h.ind.showing == nil || m.N != h.ind.last {
			h.dropped++
			break
		}
		answer := *m
		if answer.Error != "" {
			answer.Error = cleanWindowError(answer.Error)
		}
		select {
		case h.ind.showing <- answer:
		default:
			h.dropped++
		}
	case *winIndicatorLost:
		if err := given(m.N); err != nil {
			return err
		}
		if m.N != h.ind.last || !h.ind.up && h.ind.showing == nil {
			h.dropped++
			break
		}
		return errors.New("the indicator window was lost: " + cleanWindowError(m.Error))
	case *winAbort:
		if err := given(m.N); err != nil {
			return err
		}
		if h.ind.first == 0 || m.N < h.ind.first || m.N > h.ind.last {
			h.dropped++
			break
		}
		h.ind.aborted = true
		select {
		case h.abortCh <- struct{}{}:
		default:
		}
	case *winPlaceResult:
		if err := given(m.N); err != nil {
			return err
		}
		if !slices.Contains(placeResults, m.Result) ||
			(m.Result == "refused") != slices.Contains(placeReasons, m.Reason) ||
			m.Result != "refused" && m.Reason != "" {
			return violation("an unknown result of a move")
		}
		reply, ok := h.places[m.N]
		if !ok {
			h.dropped++
			break
		}
		delete(h.places, m.N)
		reply <- *m // it holds one, and only one is sent
	case *winRefused:
		if !link.ValidInputRefused(m.Window, m.By, m.Count) {
			return violation("an unknown count of refused input")
		}
		hookRefusals.Load().note(m.Window, m.By == link.RefusedByViewer, m.Count)
	case *winPong:
		if err := given(m.N); err != nil {
			return err
		}
		if m.N != h.live.due {
			h.dropped++
			break
		}
		h.live.due, h.live.held = 0, m.Held
	case *winBeat:
		if err := given(m.N); err != nil {
			return err
		}
		if m.N <= h.live.lastBeat || m.N > h.live.lastPing {
			h.dropped++
			break
		}
		h.live.lastBeat, h.live.beaten = m.N, true
	default: // a second ready
		return violation("a message out of place")
	}
	return nil
}

// promptOf is the open or closed prompt of number n, nil when there is none. h.mu is held.
func (h *windowHost) promptOf(n uint32) *hostPrompt {
	if h.prompt != nil && h.prompt.n == n {
		return h.prompt
	}
	return h.closing[n]
}

// next is the next number. h.mu is held.
func (h *windowHost) next() uint32 {
	h.n++
	return h.n
}

func (h *windowHost) ticker() {
	t := time.NewTicker(h.t.tick)
	defer t.Stop()
	for {
		select {
		case <-h.dead:
			return
		case <-t.C:
			h.tick()
		}
	}
}

// tick asks for a sign of life, judges the signs that are missing and looks at the windows.
//
// Two signals: the reader of the process answers a ping at once (missing: the process hangs), and its window thread
// answers with a beat (missing: that thread hangs). A thread in a loop of Windows that a held window keeps it in
// sends no beat either, so a hold that the process reports is no hang.
func (h *windowHost) tick() {
	h.mu.Lock()
	if h.stopped {
		h.mu.Unlock()
		return
	}
	l := &h.live
	beaten := l.beaten
	l.beaten = false
	var why error
	var ping uint32
	if l.due != 0 {
		if l.noPong++; l.noPong >= pongTicks {
			why = errors.New("it hangs: no answer")
		}
	} else {
		ping = h.next()
		l.due, l.lastPing, l.noPong = ping, ping, 0
	}
	switch {
	case beaten:
		l.noBeat, l.noHold = 0, 0
	case l.held:
		l.noBeat, l.noHold = l.noBeat+1, 0
	default:
		l.noBeat, l.noHold = l.noBeat+1, l.noHold+1
	}
	if why == nil && (l.noHold >= beatTicks || l.noBeat >= hungTicks && h.anyHung()) {
		why = errors.New("its window thread hangs")
	}

	// A bad look counts only with a beat since the last one: while the window thread is held the guard in the
	// process does not run either, and it repairs the window when the hold ends.
	if why == nil && h.ind.up && h.ind.showing == nil {
		if err, lost := h.judge(&h.ind.looks, int(h.ind.last), h.ind.window, beaten); lost {
			why = fmt.Errorf("the indicator window was lost: %w", err)
		}
	}
	if p := h.prompt; why == nil && p != nil && p.window != 0 && !p.closed {
		if _, lost := h.judge(&p.looks, 0, p.window, beaten); lost {
			p.countdown.Deny()
		}
	}
	if why == nil && beaten && !l.held && h.ind.showing == nil && h.prompt == nil {
		for _, p := range h.closing {
			select {
			case <-p.gone:
				continue
			default:
			}
			if p.ticks++; p.ticks >= goneTicks {
				why = errors.New("it did not take the prompt away")
			}
		}
	}
	h.mu.Unlock()
	if why != nil {
		h.stop(hostBroken, why)
		return
	}
	if ping != 0 {
		_ = h.send(winPing{T: "ping", N: ping})
	}
}

// anyHung reports whether Windows holds one of the known windows for hung. h.mu is held.
func (h *windowHost) anyHung() bool {
	known := []uint32{h.ind.window}
	if h.prompt != nil {
		known = append(known, h.prompt.window)
	}
	for _, p := range h.closing {
		select {
		case <-p.gone:
		default:
			known = append(known, p.window)
		}
	}
	return slices.ContainsFunc(known, func(w uint32) bool { return w != 0 && h.p.hung(w) })
}

// judge is one tick's look at a window: why it is bad, and whether it was so for lostTicks looks in a row. h.mu is
// held.
func (h *windowHost) judge(count *guardCount, gen int, window uint32, beaten bool) (err error, lost bool) {
	st, screens, found := h.p.look(window)
	if !found {
		screens = count.last // a window that is gone says nothing about the screens
	}
	err = lookError(st, found)
	if err != nil && !beaten {
		return err, false
	}
	_, lost = count.tick(gen, screens, err)
	return err, lost
}

// lookError is why a window looked at from outside does not stand on the screen.
func lookError(st standing, found bool) error {
	if !found {
		return errors.New("helper: window of the window process not found")
	}
	return st.check(false)
}

// ShowConsentDialog asks the process for the prompt. It does not wait. Deny for a host that does not run and while
// another prompt is open.
func (h *windowHost) ShowConsentDialog(req ConsentRequestMsg, countdown *ConsentCountdown) {
	h.mu.Lock()
	if h.stopped {
		h.mu.Unlock()
		select {
		case <-h.dead:
			countdown.Deny()
		default: // stopping: the runner is told first
			go func() {
				<-h.dead
				countdown.Deny()
			}()
		}
		return
	}
	if h.prompt != nil {
		h.mu.Unlock()
		countdown.Deny()
		return
	}
	p := &hostPrompt{n: h.next(), countdown: countdown, gone: make(chan struct{})}
	h.prompt = p
	h.mu.Unlock()
	if err := h.send(winPromptOpen{T: "prompt_open", N: p.n, Request: req}); err != nil {
		countdown.Deny()
		h.mu.Lock()
		if h.prompt == p && !h.stopped {
			h.prompt = nil // too large to send: there is no window to wait for
		}
		h.mu.Unlock()
	}
}

// CloseConsentDialog takes the open prompt away. The channel is closed once the helper itself sees it gone, or the
// process has ended; that never gives a verdict.
func (h *windowHost) CloseConsentDialog() <-chan struct{} {
	h.mu.Lock()
	p := h.prompt
	if p == nil {
		defer h.mu.Unlock()
		return h.lastGone
	}
	h.prompt = nil
	h.closing[p.n] = p
	h.lastGone = p.gone
	stopped := h.stopped
	h.mu.Unlock()
	if !stopped {
		_ = h.send(winPromptClose{T: "prompt_close", N: p.n})
	}
	go h.openGate(p)
	return p.gone
}

// openGate closes p.gone once the process has ended, or has said that the prompt is closed and the helper finds it
// so: the window it named for the prompt, if it named one, not visible or not there, and no window of the process
// visible but the indicator. The name alone is not enough: it is a claim, and may be of another window.
func (h *windowHost) openGate(p *hostPrompt) {
	t := time.NewTicker(h.t.gate)
	defer t.Stop()
	for {
		select {
		case <-h.p.done:
			close(p.gone)
			return
		case <-t.C:
		}
		h.mu.Lock()
		closed, window, indicator := p.closed, p.window, h.ind.window
		h.mu.Unlock()
		if !closed {
			continue
		}
		if window != 0 {
			if st, _, found := h.p.look(window); found && st.visible {
				continue
			}
		}
		if h.p.othersVisible(indicator) {
			continue
		}
		close(p.gone)
		return
	}
}

// ReserveActions makes windowHost an ActionShower: the next show keeps the action rows, or not.
func (h *windowHost) ReserveActions(on bool) {
	h.mu.Lock()
	defer h.mu.Unlock()
	h.ind.reserve = on
}

// ShowActions sends the latest state of the action rows. It does not wait for the drawing.
func (h *windowHost) ShowActions(msg IndicatorActionsMsg) {
	h.mu.Lock()
	stopped := h.stopped
	h.mu.Unlock()
	if stopped {
		return
	}
	msg.T = "indicator_actions"
	if msg.Past == nil {
		msg.Past = []PastAction{} // the channel takes no null
	}
	_ = h.send(msg) // the rows are optional
}

// ShowIndicator asks for the indicator and returns nil only when the process said it is shown and the helper's own
// look finds it standing. errWindowsEnded: the process went away by itself.
func (h *windowHost) ShowIndicator(operators []IndicatorOperator) error {
	h.mu.Lock()
	if h.stopped {
		h.mu.Unlock()
		<-h.dead
		return h.failure()
	}
	n := h.next()
	reply := make(chan winIndicatorShown, 1)
	h.ind.last, h.ind.showing = n, reply
	if h.ind.first == 0 {
		h.ind.first = n
	}
	msg := winIndicatorShow{T: "indicator_show", N: n, Operators: operators, AIActions: h.ind.reserve}
	h.mu.Unlock()
	defer func() {
		h.mu.Lock()
		defer h.mu.Unlock()
		if h.ind.showing == reply {
			h.ind.showing = nil
		}
	}()

	limit := time.NewTimer(h.t.show)
	defer limit.Stop()
	if err := h.send(msg); err != nil {
		return err
	}
	var shown winIndicatorShown
	select {
	case shown = <-reply:
	case <-h.dead:
		return h.failure()
	case <-limit.C:
		return h.overdue(errors.New("helper: indicator: the window process did not answer in time"))
	}
	if shown.Error != "" {
		return errors.New(shown.Error)
	}
	for {
		st, _, found := h.p.look(shown.Window)
		err := lookError(st, found)
		if err == nil {
			break
		}
		select {
		case <-h.dead:
			return h.failure()
		case <-limit.C:
			return h.overdue(err)
		case <-time.After(h.t.look):
		}
	}
	h.mu.Lock()
	if h.stopped {
		h.mu.Unlock()
		<-h.dead
		return h.failure()
	}
	// From here a process that breaks is a lost indicator.
	h.ind.up, h.ind.window = true, shown.Window
	h.mu.Unlock()
	return nil
}

// overdue is what a show that ran out of time returns: err, but for a host that stopped meanwhile why it did, once it
// is done with the process.
func (h *windowHost) overdue(err error) error {
	h.mu.Lock()
	stopped := h.stopped
	h.mu.Unlock()
	if !stopped {
		return err
	}
	<-h.dead
	return h.failure()
}

// HideIndicator takes the indicator away.
func (h *windowHost) HideIndicator() {
	h.mu.Lock()
	if h.stopped {
		h.mu.Unlock()
		return
	}
	h.ind.up, h.ind.first, h.ind.window, h.ind.aborted = false, 0, 0, false
	h.mu.Unlock()
	_ = h.send(IndicatorHideMsg{T: "indicator_hide"})
}

func (h *windowHost) AbortChan() <-chan struct{} { return h.abortCh }

func (h *windowHost) IndicatorLost() <-chan error { return h.lostCh }

// PlaceIndicator makes windowHost an IndicatorMover. "busy" when the process does not answer by then.
func (h *windowHost) PlaceIndicator(corner string, waitS int, until time.Time) (result, reason string) {
	h.mu.Lock()
	if h.stopped {
		h.mu.Unlock()
		return "busy", ""
	}
	n := h.next()
	reply := make(chan winPlaceResult, 1)
	h.places[n] = reply
	h.mu.Unlock()
	defer func() {
		h.mu.Lock()
		defer h.mu.Unlock()
		delete(h.places, n)
	}()
	msg := winIndicatorPlace{T: "indicator_place", N: n, Corner: corner, WaitS: waitS, Expires: until.UnixMilli()}
	if h.send(msg) != nil {
		return "busy", ""
	}
	select {
	case r := <-reply:
		return r.Result, r.Reason
	case <-h.dead:
	case <-time.After(time.Until(until) + h.t.grace):
	}
	return "busy", ""
}
