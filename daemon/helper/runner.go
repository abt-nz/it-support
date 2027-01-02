// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package helper

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"image"
	"image/png"
	"net"
	"path"
	"slices"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"github.com/google/uuid"

	"github.com/abt-nz/it-support/daemon/brand"
	"github.com/abt-nz/it-support/daemon/core/link"
)

// Run connects to the service's §E pipe and serves one support session
// until the pipe closes, ctx is cancelled, or the local operator hits
// Abort. It is the one entry point main.go calls as
// `<exe> --helper --pipe <name>`. On Windows its windows are in a process
// of their own; when that failed, the error is a *WindowsError.
func Run(ctx context.Context, pipe string) error {
	conn, err := dialWithRetry(ctx, pipe)
	if err != nil {
		return fmt.Errorf("helper: dial %s: %w", pipe, err)
	}
	return runService(ctx, conn, sessionIDFromPipe(pipe), newServiceBackend())
}

// runService is Run over a connection that is already there, with the helper's backend.
func runService(ctx context.Context, conn net.Conn, sessionID string, backend Backend) error {
	err := runConn(ctx, conn, sessionID, backend)
	// Why the windows failed is what has to reach the log: the run itself ends as after a closed pipe or an Abort.
	if w, ok := backend.(interface{ Err() error }); ok {
		if werr := w.Err(); werr != nil {
			return werr
		}
	}
	return err
}

// RunConn serves one support session over an already connected §E connection and closes it on return.
// The quick-support exe (core/quick) has no separate helper process and calls it with one end of an
// in-process net.Pipe; its windows are in this process.
func RunConn(ctx context.Context, conn net.Conn, sessionID string) error {
	return runConn(ctx, conn, sessionID, newBackend())
}

// RunConnWith is RunConn with the indicator drawn on surface instead of the backend's own indicator window:
// the quick-support exe passes its single status window. The rest of the backend (capture, input,
// clipboard, consent) is the platform's. A nil surface is RunConn.
func RunConnWith(ctx context.Context, conn net.Conn, sessionID string, surface IndicatorSurface) error {
	var backend Backend
	if surface != nil {
		// the quick exe keeps its original consent prompt layout
		backend = &surfaceBackend{Backend: newQuickBackend(), surface: surface}
	} else {
		backend = newBackend()
	}
	return runConn(ctx, conn, sessionID, backend)
}

// surfaceBackend routes the indicator calls of a Backend to an IndicatorSurface.
type surfaceBackend struct {
	Backend
	surface IndicatorSurface
}

func (b *surfaceBackend) ShowIndicator(ops []IndicatorOperator) error {
	return b.surface.ShowIndicator(ops)
}
func (b *surfaceBackend) HideIndicator()              { b.surface.HideIndicator() }
func (b *surfaceBackend) AbortChan() <-chan struct{}  { return b.surface.AbortChan() }
func (b *surfaceBackend) IndicatorLost() <-chan error { return b.surface.IndicatorLost() }

func runConn(ctx context.Context, conn net.Conn, sessionID string, backend Backend) error {
	defer conn.Close()
	defer backend.Close()

	r := &runner{
		conn:      &safeConn{c: conn},
		backend:   backend,
		sessionID: sessionID,
	}
	return r.run(ctx)
}

// dialWithRetry tolerates the short window between the service creating the
// helper process (CreateProcessAsUser) and the pipe server instance already
// accepting — the helper is started as soon as the process exists, not
// necessarily after the server's first ConnectNamedPipe.
func dialWithRetry(ctx context.Context, pipe string) (net.Conn, error) {
	deadline := time.Now().Add(10 * time.Second)
	var lastErr error
	for {
		conn, err := dialPipe(ctx, pipe)
		if err == nil {
			return conn, nil
		}
		lastErr = err
		if time.Now().After(deadline) {
			return nil, lastErr
		}
		select {
		case <-ctx.Done():
			return nil, ctx.Err()
		case <-time.After(100 * time.Millisecond):
		}
	}
}

// sessionIDFromPipe extracts <session_id> from a pipe name shaped like
// §E's `\\.\pipe\<product>-<session_id>` (Windows) or this package's own
// non-Windows stub transport path `.../<product>-<session_id>.sock`.
func sessionIDFromPipe(pipe string) string {
	base := path.Base(strings.ReplaceAll(pipe, `\`, "/"))
	base = strings.TrimSuffix(base, ".sock")
	base = strings.TrimPrefix(base, brand.PipePrefix())
	return base
}

// safeConn serializes writes from the several goroutines that share one
// pipe connection (the main dispatch loop, the streaming loop, the consent
// goroutine, the monitors poller, the abort watcher).
type safeConn struct {
	mu sync.Mutex
	c  net.Conn
}

func (s *safeConn) WriteJSON(v interface{}) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	return WriteJSON(s.c, v)
}

func (s *safeConn) WriteBinary(frame []byte) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	return WriteBinary(s.c, frame)
}

type runner struct {
	conn      *safeConn
	backend   Backend
	sessionID string

	monMu          sync.Mutex
	monitors       []Monitor
	currentMonitor int

	streamMu     sync.Mutex
	streamCancel context.CancelFunc
	streamCur    *streamHandle // the running stream (nil when none), for in-place fps/quality changes
	seq          uint32

	// screenFail is how long the stream has made no frame (screenerror.go).
	screenFail screenFailure

	// indicatorUp is true only between a successful ShowIndicator and the
	// next indicator_hide. Fail closed: while it is false, stream_start,
	// input and screenshot messages are ignored and clipboard messages are
	// refused, so nothing is captured, injected or read without the on-screen
	// indicator.
	indicatorUp atomic.Bool
	// actionRows: the last indicator_show kept rows for an AI agent's actions.
	actionRows atomic.Bool
	// indMu makes showing, hiding and losing the indicator one after another, so that a report about an
	// indicator that is gone is not sent. indicatorDead: it failed or was lost, this run shows none again.
	indMu         sync.Mutex
	indicatorDead bool
	// cancelRun ends this helper's run (set by run()); used when the
	// indicator cannot be shown or kept.
	cancelRun context.CancelFunc

	// desk is the thread-locked desktop worker (deskworker.go) that runs ALL capture, SendInput, cursor and
	// clipboard work; set by run() before anything is dispatched. nil (a runner a test drives without run()) means
	// "run the job inline on the caller's goroutine".
	desk *deskWorker

	// pasting: a paste has the clipboard, from its arrival until its result (paste.go). pasteWG counts its work, for
	// the end of the run. pasteT is zero but in tests.
	pasting atomic.Bool
	pasteWG sync.WaitGroup
	pasteT  pasteTimes
	waiting *waitingRestore // touched in jobs of the desktop worker only, so it needs no lock

	// gate stops remote input while a consent prompt is up (inputgate.go).
	gate inputGate
	// promptMu: one consent prompt at a time.
	promptMu sync.Mutex
	// over: nothing new is performed any more. Set when the windows of a process of their own stopped and when the
	// indicator failed, never cleared: a request that was read, or a job that was queued, before that must not run
	// after it.
	over atomic.Bool
	// windows is how the windows of a process of their own stopped, nil: they did not.
	windows atomic.Pointer[windowsEnd]
	// refusals reports what was dropped (refusals.go); set by run() before anything is dispatched.
	refusals *refusals
	// failures reports what Windows did not take (inputfailed.go); set by run() as refusals is.
	failures *inputFailures
}

// errDeskStopped is what a desktop job reports when the worker has already been stopped (the run is ending).
var errDeskStopped = errors.New("helper: desktop worker stopped")

// errRunOver is what a job reports that came too late: nothing new is performed any more.
var errRunOver = errors.New("helper: the run is over")

// deskDo runs fn on the desktop worker thread and waits for it. It reports false when the worker is stopped.
func (r *runner) deskDo(fn func()) bool {
	if r.desk == nil {
		fn()
		return true
	}
	return r.desk.Do(fn)
}

// deskPost queues fn on the desktop worker thread without waiting (input: order preserved, the pipe reader is
// not held up by a slow capture job).
func (r *runner) deskPost(fn func()) {
	if r.desk == nil {
		fn()
		return
	}
	r.desk.Post(fn)
}

// capture is Backend.CaptureMonitor on the desktop worker thread. A failed capture after a failed attach to the
// input desktop returns the attach error, the root cause; an attach failure with a good capture is not an error.
func (r *runner) capture(monitor int) (img *image.RGBA, err error) {
	if !r.deskDo(func() {
		if r.over.Load() {
			err = errRunOver
			return
		}
		img, err = r.backend.CaptureMonitor(monitor)
		if err != nil && r.desk != nil && r.desk.attachErr != nil {
			err = r.desk.attachErr
		}
	}) {
		return nil, errDeskStopped
	}
	return img, err
}

func (r *runner) run(ctx context.Context) error {
	ctx, cancel := context.WithCancel(ctx)
	defer cancel()
	r.cancelRun = cancel
	// Before the hello: windows that stopped by now call back at once.
	if w, ok := r.backend.(WindowsEnder); ok {
		w.OnWindowsEnd(r.windowsEnded)
	}

	pid, desktop, monitors := r.backend.Hello()
	monitors = MarkPrimary(monitors)
	r.setMonitors(monitors)
	if err := r.conn.WriteJSON(HelloMsg{T: "hello", Pid: pid, SessionID: r.sessionID, Desktop: desktop, Monitors: monitors}); err != nil {
		return fmt.Errorf("helper: hello: %w", err)
	}

	// The desktop worker starts after the hello: its first attach is compared with hello.desktop, a difference is
	// reported as H→S `desktop`. Only a backend that can attach (Windows) follows; the stub just serialises.
	follower, _ := r.backend.(DesktopFollower)
	r.desk = newDeskWorker(follower, desktop, r.sendDesktop, deskPollEvery)
	defer r.desk.Stop()
	defer r.endPaste(cancel) // runs before the Stop: a paste in flight still has to put the clipboard back

	r.refusals = newRefusals(func(m InputRefusedMsg) { _ = r.conn.WriteJSON(m) })
	go r.refusals.run(ctx)
	hookRefusals.Store(r.refusals)
	defer hookRefusals.CompareAndSwap(r.refusals, nil)
	r.failures = newInputFailures(func(m InputFailedMsg) { _ = r.conn.WriteJSON(m) })
	go r.failures.run(ctx)

	go r.watchAbort(ctx, cancel)
	go r.watchIndicator(ctx)
	go r.pollMonitors(ctx)
	// ReadFrame blocks on the pipe and cannot see ctx: closing the conn on
	// cancel (caller's ctx or local Abort) is what unblocks it.
	go func() {
		<-ctx.Done()
		_ = r.conn.c.Close()
	}()

	for {
		select {
		case <-ctx.Done():
			return ctx.Err()
		default:
		}
		kind, payload, err := ReadFrame(r.conn.c)
		if err != nil {
			if ctx.Err() != nil {
				return ctx.Err()
			}
			return err // pipe closed or malformed: this session's helper run is over
		}
		if kind != frameKindJSON {
			continue // §E lists no binary S→H message; ignore an unexpected one rather than fail the session
		}
		r.dispatch(ctx, payload)
	}
}

func (r *runner) dispatch(ctx context.Context, payload []byte) {
	var env Envelope
	if err := json.Unmarshal(payload, &env); err != nil {
		return
	}
	switch env.T {
	case "consent_request":
		var msg ConsentRequestMsg
		if json.Unmarshal(payload, &msg) == nil {
			go r.handleConsentRequest(ctx, msg)
		}
	case "indicator_show":
		var msg IndicatorShowMsg
		if json.Unmarshal(payload, &msg) == nil {
			r.showIndicator(msg)
		}
	case "indicator_hide":
		r.hideIndicator()
	case "indicator_actions":
		var msg IndicatorActionsMsg
		if json.Unmarshal(payload, &msg) == nil && r.indicatorUp.Load() && r.actionRows.Load() {
			if s, ok := r.backend.(ActionShower); ok {
				s.ShowActions(msg)
			}
		}
	case "indicator_place":
		var msg IndicatorPlaceMsg
		if json.Unmarshal(payload, &msg) == nil {
			go r.handleIndicatorPlace(msg) // it waits for the window thread; the reader does not
		}
	case "stream_start":
		var msg StreamStartMsg
		if json.Unmarshal(payload, &msg) == nil && r.serving() {
			r.startStream(ctx, msg)
		}
	case "frame_left":
		var msg FrameLeftMsg
		if json.Unmarshal(payload, &msg) == nil && r.serving() {
			r.frameLeft(msg.Seq)
		}
	case "stream_stop":
		r.stopStream()
	case "input":
		var msg InputMsg
		if json.Unmarshal(payload, &msg) == nil && r.serving() {
			r.handleInput(msg)
		}
	case "paste":
		var msg PasteMsg
		ok := json.Unmarshal(payload, &msg) == nil
		clear(payload) // it holds the text, and the frame's buffer is ours alone
		if ok && r.serving() {
			r.handlePaste(ctx, msg) // queues from here: input before and after it keeps its order
		}
	case "screenshot":
		var msg ScreenshotMsg
		if json.Unmarshal(payload, &msg) == nil && r.serving() {
			go r.handleScreenshot(msg)
		}
	case "probe_windows":
		var msg ProbeWindowsMsg
		if json.Unmarshal(payload, &msg) == nil && r.serving() {
			go r.handleProbeWindows(ctx, msg)
		}
	case "probe_shot":
		var msg ProbeShotMsg
		if json.Unmarshal(payload, &msg) == nil && r.serving() {
			go r.handleScreenshot(ScreenshotMsg{T: "screenshot", Monitor: msg.Monitor, TransferID: msg.TransferID})
		}
	case "clip_get":
		var msg ClipGetMsg
		if json.Unmarshal(payload, &msg) != nil || !r.serving() {
			_ = r.conn.WriteJSON(ClipMsg{T: "clip", Req: msg.Req, Error: link.ClipNotDone})
		} else {
			go r.handleClipGet(msg.Req)
		}
	case "clip_set":
		var msg ClipSetMsg
		if json.Unmarshal(payload, &msg) != nil || !r.serving() {
			r.clipSetResult(msg.Req, link.ClipNotDone)
		} else {
			r.handleClipSet(msg) // synchronous: a clip_get right behind it must see this text
		}
	}
}

// serving reports whether something new may be performed: the indicator is confirmed and the run is not over.
func (r *runner) serving() bool { return r.indicatorUp.Load() && !r.over.Load() }

// abortWait is how long the end of the windows waits for an abort to be written: the pipe is closed then.
const abortWait = 200 * time.Millisecond

// windowsEnded is what WindowsEnder calls: from its return on nothing new is performed. It runs inside the host's
// stop: it takes no indMu, which showIndicator holds while it waits for that host, and calls nothing of the backend.
//
// Windows that went away by themselves end the run without a word about the indicator or an open prompt: the pipe is
// closed, and the service replaces the helper as one that died. Broken windows lose the indicator, which is reported
// as usual (watchIndicator, showIndicator).
func (r *runner) windowsEnded(e windowsEnd) {
	r.windows.Store(&e) // before over: whoever finds the run over finds why
	r.over.Store(true)
	r.stopStream()
	if !e.ended {
		return
	}
	if e.aborted { // the PC user's own end of the session, pressed right before
		sent := make(chan struct{})
		go func() {
			defer close(sent)
			_ = r.conn.WriteJSON(AbortMsg{T: "abort"})
		}()
		select {
		case <-sent:
		case <-time.After(abortWait):
		}
	}
	_ = r.conn.c.Close()
	r.cancelRun()
}

// windowsGone reports whether the windows went away by themselves.
func (r *runner) windowsGone() bool {
	e := r.windows.Load()
	return e != nil && e.ended
}

// showIndicator shows (or re-labels) the indicator. Fail closed: when the
// backend cannot show it, see indicatorFailed. The service never gets to
// stream or inject input without it.
func (r *runner) showIndicator(msg IndicatorShowMsg) {
	r.indMu.Lock()
	defer r.indMu.Unlock()
	if r.indicatorDead {
		return
	}
	if s, ok := r.backend.(ActionShower); ok {
		s.ReserveActions(msg.AIActions) // before the show: the rows are part of the same re-label
	}
	err := r.backend.ShowIndicator(msg.List())
	if errors.Is(err, errWindowsEnded) || r.windowsGone() {
		return // nothing is said about an indicator whose windows went away by themselves
	}
	// Windows that broke after the show: the loss that is offered finds no indicator up, so it is told here.
	if end := r.windows.Load(); err == nil && end != nil {
		err = fmt.Errorf("helper: indicator lost: %w", &WindowsError{end.err})
	}
	if err != nil {
		r.indicatorFailed(err)
		return
	}
	r.actionRows.Store(msg.AIActions)
	r.indicatorUp.Store(true)
	// The service serves nothing until it reads this (confirmIndicator). Sent
	// on every indicator_show: first open, respawned helper, re-label.
	_ = r.conn.WriteJSON(IndicatorStateMsg{T: "indicator_state", Shown: true})
}

func (r *runner) hideIndicator() {
	r.indMu.Lock()
	defer r.indMu.Unlock()
	r.indicatorUp.Store(false)
	r.stopStream() // no indicator, no stream
	r.backend.HideIndicator()
}

// handleIndicatorPlace answers a request for a corner: exactly one result for every request. "busy" where there is
// nothing to move (no confirmed indicator, a backend that cannot) or the request is no longer wanted.
func (r *runner) handleIndicatorPlace(msg IndicatorPlaceMsg) {
	result, reason := "busy", ""
	until := time.UnixMilli(msg.Expires)
	if m, ok := r.backend.(IndicatorMover); ok && slices.Contains(placeCorners, msg.Corner) &&
		r.indicatorUp.Load() && time.Now().Before(until) {
		result, reason = m.PlaceIndicator(msg.Corner, msg.WaitS, until)
	}
	_ = r.conn.WriteJSON(IndicatorPlaceResultMsg{T: "indicator_place_result", Req: msg.Req, Result: result, Reason: reason})
}

// indicatorFailed is the end of a run whose indicator cannot be shown or kept:
// it stops any stream, tells the service with `indicator_state {shown:false}`
// (on which the service ends the session or refuses to open it) and ends the
// run. It sends no `abort`: that is the PC user's own end of the session.
// r.indMu is held.
func (r *runner) indicatorFailed(err error) {
	r.indicatorDead = true
	r.over.Store(true)
	r.indicatorUp.Store(false)
	r.stopStream()
	_ = r.conn.WriteJSON(IndicatorStateMsg{T: "indicator_state", Shown: false, Error: err.Error()})
	if r.cancelRun != nil {
		r.cancelRun()
	}
}

// watchIndicator ends the run when a shown indicator is lost. A report that
// arrives while no indicator is up is about one that is gone and is ignored.
func (r *runner) watchIndicator(ctx context.Context) {
	lost := r.backend.IndicatorLost()
	for {
		select {
		case <-ctx.Done():
			return
		case err := <-lost:
			r.indMu.Lock()
			if r.indicatorUp.Load() && ctx.Err() == nil {
				r.indicatorFailed(err)
			}
			r.indMu.Unlock()
		}
	}
}

func (r *runner) setMonitors(m []Monitor) {
	r.monMu.Lock()
	defer r.monMu.Unlock()
	r.monitors = m
}

func (r *runner) monitorsSnapshot() []Monitor {
	r.monMu.Lock()
	defer r.monMu.Unlock()
	return r.monitors
}

func (r *runner) setCurrentMonitor(i int) {
	r.monMu.Lock()
	defer r.monMu.Unlock()
	r.currentMonitor = i
}

func (r *runner) getCurrentMonitor() int {
	r.monMu.Lock()
	defer r.monMu.Unlock()
	return r.currentMonitor
}

func (r *runner) watchAbort(ctx context.Context, cancel context.CancelFunc) {
	select {
	case <-ctx.Done():
	case <-r.backend.AbortChan():
		_ = r.conn.WriteJSON(AbortMsg{T: "abort"})
		cancel() // local Abort ends this helper's run for the session (edge case)
	}
}

// pollMonitors detects hot-plug (edge case: "monitor hot-plug sends
// a new monitors list") by re-enumerating every 2s and comparing against
// what was last reported.
func (r *runner) pollMonitors(ctx context.Context) {
	t := time.NewTicker(2 * time.Second)
	defer t.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case <-t.C:
		}
		cur, err := r.backend.CurrentMonitors()
		if err != nil {
			continue
		}
		cur = MarkPrimary(cur)
		if monitorsEqual(cur, r.monitorsSnapshot()) {
			continue
		}
		r.setMonitors(cur)
		_ = r.conn.WriteJSON(MonitorsMsg{T: "monitors", List: cur})
	}
}

func monitorsEqual(a, b []Monitor) bool {
	if len(a) != len(b) {
		return false
	}
	for i := range a {
		if a[i] != b[i] {
			return false
		}
	}
	return true
}

// handleConsentRequest shows the prompt. No remote input is sent from before it is shown until it is gone. A second
// request waits until the first prompt was closed.
func (r *runner) handleConsentRequest(ctx context.Context, msg ConsentRequestMsg) {
	if release := r.gate.pause(); len(release) > 0 {
		// the desktop worker is attached to the input desktop; a full queue must not hold the prompt
		go r.deskPost(func() {
			for _, ev := range release { // one by one: a release that fails must not stop the others
				if err := r.sendOne(ev); err != nil {
					r.gate.stillHeld(ev) // the next prompt tries it again
					r.failures.note(failedKind(ev), ev.Viewer, 0, callErrno(err))
				}
			}
		})
	}
	result, gone := r.askConsent(ctx, msg)
	if gone == nil || r.windowsGone() {
		return // the run is over, and remote input stays off
	}
	if result == ConsentGranted && r.over.Load() {
		result = ConsentDenied
	}
	// the answer is not held up by a prompt that is still on the screen
	_ = r.conn.WriteJSON(ConsentResultMsg{T: "consent_result", Result: string(result)})
	select {
	case <-gone:
		r.gate.resume()
	case <-ctx.Done():
	}
}

// askConsent puts the prompt up and returns its result, with what CloseConsentDialog gave. With a run that is over
// nothing is shown: the result is a refusal, and gone is closed; it is nil when the run's context has ended.
func (r *runner) askConsent(ctx context.Context, msg ConsentRequestMsg) (result ConsentResult, gone <-chan struct{}) {
	r.promptMu.Lock()
	defer r.promptMu.Unlock()
	switch {
	case ctx.Err() != nil:
		return ConsentDenied, nil
	case r.over.Load():
		return ConsentDenied, noPrompt
	}
	countdown := NewConsentCountdown()
	r.backend.ShowConsentDialog(msg, countdown)
	result = countdown.Wait(ctx, ConsentWait(msg.TimeoutS))
	return result, r.backend.CloseConsentDialog()
}

func (r *runner) handleInput(msg InputMsg) {
	resolved, err := ResolveInputEvents(r.monitorsSnapshot(), r.getCurrentMonitor(), msg.Ev)
	for i := range resolved {
		resolved[i].Viewer = msg.Viewer
	}
	r.deskPost(func() { r.sendInput(resolved, msg.Viewer, err != nil) })
}

// sendOne is Backend.SendInputEvents for one event.
func (r *runner) sendOne(ev ResolvedInputEvent) error {
	return r.backend.SendInputEvents([]ResolvedInputEvent{ev})
}

// sendInput sends a batch one event at a time through the gate (on the desktop worker thread). After the first event
// that Windows does not take, or from the start with noMonitor (a move named a monitor that is not there), only
// releases of what remote input holds down are sent; the same once the run is over, so that no key stays down on the
// PC. What a prompt held back and what was not entered are reported;
// a press or a character is counted in one of the two, once. Nothing is sent again.
func (r *runner) sendInput(evs []ResolvedInputEvent, viewer, noMonitor bool) {
	refused, lost := 0, 0
	failed, errno := "", uint32(0) // the kind of the first event that was not entered, "" = none
	if noMonitor {
		failed = link.InputFailedMove
	}
	for _, ev := range byCharacter(evs) {
		if r.over.Load() && !r.gate.holds(ev) {
			continue
		}
		if failed != "" && !r.gate.holds(ev) {
			if countsAsRefused(ev) {
				lost++
			}
			continue
		}
		paused, err := r.gate.send(ev, r.sendOne)
		if paused && countsAsRefused(ev) {
			refused++
		}
		if err != nil && failed == "" {
			failed, errno = failedKind(ev), callErrno(err)
			if countsAsRefused(ev) {
				lost++
			}
		}
	}
	r.refusals.note(link.RefusedWindowPrompt, viewer, refused)
	if failed != "" {
		r.failures.note(failed, viewer, lost, errno)
	}
}

// sendDesktop tells the service the input desktop changed (called on the desktop worker thread).
func (r *runner) sendDesktop(kind string) {
	_ = r.conn.WriteJSON(DesktopMsg{T: "desktop", Desktop: kind})
}

// handleScreenshot captures one full frame, PNG-encodes it and sends it as
// §B CHUNK frames (PROTOCOL.md §E payload rule: a 0x01/0x02-prefixed payload
// IS a §B frame — the design choice that lets a screenshot travel
// helper→service with no new JSON message type).
func (r *runner) handleScreenshot(msg ScreenshotMsg) {
	img, err := r.capture(msg.Monitor)
	if err != nil {
		return
	}
	var buf bytes.Buffer
	if err := png.Encode(&buf, img); err != nil {
		return
	}
	tid, err := uuid.Parse(msg.TransferID)
	if err != nil {
		return
	}
	tidBytes := [16]byte(tid)

	data := buf.Bytes()
	for offset := 0; offset < len(data) || offset == 0; offset += ChunkMaxPayload {
		end := offset + ChunkMaxPayload
		if end > len(data) {
			end = len(data)
		}
		last := end >= len(data)
		var flags uint8
		if last {
			flags = ChunkFlagLast
		}
		frame, err := EncodeChunk(ChunkHeader{Flags: flags, TransferID: tidBytes, Offset: uint64(offset)}, data[offset:end])
		if err != nil {
			return
		}
		if err := r.conn.WriteBinary(frame); err != nil {
			return
		}
		if last {
			break
		}
	}
}
