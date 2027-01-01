// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package session

import (
	"context"
	"encoding/binary"
	"sync"
	"time"

	"github.com/abt-nz/it-support/daemon/core/link"
)

// How a session's picture leaves the PC. The helper's tiles go into the session's own queue of frames (tileGate) and
// one goroutine per session (picturePump) sends them. A frame has LEFT the PC when its last tile is written to the
// connection and the flow-control window of its stream takes a new frame; only then is the helper told to capture the
// next one (`frame_left`), so that one is current. The queue is the safety net: a frame that waited too long is not
// sent, a current full picture is asked for instead.

// ScreenUplink is an Uplink with a flow-control window per stream (*link.Link). Without it a frame has left when
// SendBinary returned.
type ScreenUplink interface {
	Uplink
	WaitScreen(ctx context.Context, stream byte) error
	ResetScreen(stream byte)
}

// The assertion in waitScreen is optional; this one stops the link from losing a method unnoticed.
var _ ScreenUplink = (*link.Link)(nil)

// resetScreen forgets the unacked frames of s's stream; an uplink with one window forgets all of them.
func (m *Manager) resetScreen(s *sess) {
	if u, ok := m.up.(ScreenUplink); ok {
		u.ResetScreen(s.stream)
		return
	}
	m.up.ResetScreenWindow()
}

// forgetFrame is resetScreen after a frame that did not go out whole: a frame left open would hold the stream for
// ever. An uplink without a window per stream has no such wait.
func (m *Manager) forgetFrame(s *sess) {
	if u, ok := m.up.(ScreenUplink); ok {
		u.ResetScreen(s.stream)
	}
}

func (m *Manager) waitScreen(s *sess) error {
	if u, ok := m.up.(ScreenUplink); ok {
		return u.WaitScreen(s.ctx, s.stream)
	}
	return nil
}

// startActivated starts the picture of a helper whose session was just marked active, with the settings stored at the
// moment of sending. Nothing is sent when none are stored, or when hc already got a full picture (a screen_config or a
// request for one came first).
func (m *Manager) startActivated(s *sess, hc *helperConn, cause restartCause) {
	s.startMu.Lock()
	defer s.startMu.Unlock()
	m.mu.Lock()
	cfg := s.cfg
	m.mu.Unlock()
	if cfg == nil || s.fullStarted == hc {
		return
	}
	m.startStreamLocked(s, hc, *cfg, true, cause, false)
}

// startStreamLocked asks the helper to (re)start the tile stream. With keyframe a
// restart begins with a full picture (the helper diffs against nothing) and the
// gate and the window of the stream forget their state. Without it (an
// fps/quality-only change) the helper changes the running stream in place, keeps
// its previous frame and sends no keyframe, so both stay as they are.
// cause is counted for a restart with a full picture. repeat marks a full picture that is asked for again.
// The caller holds s.startMu (and not Manager.mu), and took cfg from s.cfg under that hold, so two stream_start cannot
// pass each other on the way to the helper and the last one carries the last settings.
func (m *Manager) startStreamLocked(s *sess, hc *helperConn, cfg streamCfg, keyframe bool, cause restartCause, repeat bool) {
	if !m.current(s, hc, true) {
		return
	}
	if keyframe {
		s.gate.restart(cause, repeat)
		m.resetScreen(s)
		s.meter.restarted(cause)
		s.fullStarted = hc
	}
	_ = hc.send(map[string]any{"t": "stream_start", "monitor": cfg.Monitor, "fps_max": cfg.FPSMax, "quality": cfg.Quality,
		"keyframe": keyframe, "paced": true})
}

// onTile handles one SCREEN_TILE from the helper. It is dropped unless the
// session is active with a confirmed indicator.
func (m *Manager) onTile(s *sess, hc *helperConn, frame []byte) {
	s.pics.in.Add(1)
	if len(frame) < link.TileHeaderLen || !m.current(s, hc, true) {
		s.pics.dropped.Add(1)
		return
	}
	frame[3] = s.stream // the relay routes by this byte (the helper writes 0)
	s.gate.tile(frame)
}

// pictureTarget is the helper and stream settings of s now, and whether s may send pictures at all.
func (m *Manager) pictureTarget(s *sess) (*helperConn, *streamCfg, bool) {
	m.mu.Lock()
	defer m.mu.Unlock()
	ok := s.servingLocked() && m.sessions[s.id] == s
	return s.hc, s.cfg, ok
}

// picturePump sends the queued frames of s, one at a time, and tells the helper when each has left. It ends with
// s.ctx. It is the only sender of `frame_left`: the reader of the helper's tiles must never wait for the helper.
func (m *Manager) picturePump(s *sess) {
	g := &s.gate
	for s.ctx.Err() == nil {
		step := g.next(time.Now())
		switch step.do {
		case pumpTile:
			m.pumpTile(s, step.frame, step.tile)
			continue
		case pumpLeave:
			if m.pumpLeft(s, step.frame) {
				continue
			}
		case pumpAsk:
			if m.waitScreen(s) == nil && m.askFullPicture(s) {
				continue
			}
		case pumpResend:
			hc, _, ok := m.pictureTarget(s)
			if seq, again := g.resendSeq(); ok && again {
				sendFrameLeft(hc, seq)
			}
			continue
		}
		g.wait(s.ctx, step.until)
	}
}

func sendFrameLeft(hc *helperConn, seq uint32) {
	_ = hc.send(map[string]any{"t": "frame_left", "seq": seq})
}

// pumpTile sends one tile of the frame that is being sent. SendBinary may block on the link; the helper reader never
// does.
func (m *Manager) pumpTile(s *sess, fr *outFrame, tile []byte) {
	n, eof := len(tile), isEOF(tile)
	if _, _, ok := m.pictureTarget(s); !ok {
		// ended, aborted or respawning: nothing more leaves the PC
		s.pics.dropped.Add(1)
		s.meter.done(n, eof, false)
		s.gate.abandon(fr)
		m.forgetFrame(s)
		return
	}
	err := m.up.SendBinary(tile)
	s.meter.done(n, eof, err == nil)
	if err != nil {
		s.pics.failed.Add(1)
		s.gate.lost(fr) // the next picture must be a full one
		m.forgetFrame(s)
		return
	}
	s.pics.sent.Add(1)
	if !eof && !s.gate.owns(fr) {
		m.forgetFrame(s) // the queue was thrown away during the send: its end-of-frame tile will not come
	}
}

// pumpLeft waits until the frame whose tiles are all written has left, then either tells the helper or leaves it to the
// full picture that is wanted. false: the link is gone.
func (m *Manager) pumpLeft(s *sess, fr *outFrame) bool {
	if err := m.waitScreen(s); err != nil {
		if s.ctx.Err() == nil {
			s.gate.lost(fr)
			m.forgetFrame(s)
		}
		return false
	}
	// read BEFORE leave: the queue is emptied before a new helper takes this one's place, so if fr is still there
	// this is the helper that captured it
	hc, _, ok := m.pictureTarget(s)
	if seq, send := s.gate.leave(fr); send && ok {
		sendFrameLeft(hc, seq)
	}
	return true
}

// askFullPicture restarts the stream for the full picture the gate wants. false: the session cannot send now.
func (m *Manager) askFullPicture(s *sess) bool {
	s.startMu.Lock()
	defer s.startMu.Unlock()
	hc, cfg, ok := m.pictureTarget(s)
	if !ok || cfg == nil {
		return false
	}
	if cause, repeat, want := s.gate.claimKey(); want {
		m.startStreamLocked(s, hc, *cfg, true, cause, repeat) // a streamCfg is replaced, never changed
	}
	return true
}

// keyState is where the full picture that is wanted stands.
type keyState int

const (
	keyNone   keyState = iota
	keyWanted          // to be asked for as soon as the path is free
	keyAsked           // stream_start sent, no tile of it yet
)

// outFrame is a frame of a session's queue.
type outFrame struct {
	at       time.Time // arrival of its first tile: the age of the picture counts from here
	key      bool
	tiles    [][]byte // not yet handed to the pump
	bytes    int
	seq      uint32 // helper seq of its last tile
	started  bool   // a tile was handed to the pump: the frame is finished, whatever happens
	complete bool   // its end-of-frame tile is here

	rest     bool      // the rest of a full picture that EOFIdle cut in two
	replaces time.Time // a full picture: capture time of the oldest dropped frame it stands in for
}

// tileGate turns the helper's tile stream into whole frames and queues them for picturePump:
//   - every run of tiles ends with an end-of-frame tile: a tile without the
//     flag is held back until the next tile arrives, and if none arrives
//     within EOFIdle it is sent WITH the flag (the relay acks only flagged
//     tiles; a frame without one would hold a flow-control slot);
//   - a frame whose sending has not begun within FrameMaxWait, or that finds
//     tileQueueCap tiles queued, is dropped with the frames behind it, and a
//     full picture is wanted; differences are dropped until one starts;
//   - a frame whose sending has begun is finished; a full picture is always
//     taken, and replaces the frames whose sending has not begun.
//
// Every tile it is given is counted once: here as dropped, or by the pump.
type tileGate struct {
	m *Manager
	s *sess

	mu       sync.Mutex
	pending  []byte
	timer    *time.Timer
	frames   []*outFrame // oldest first; the started ones are a prefix
	in       *outFrame   // the frame whose end-of-frame tile has not come
	queued   int         // tiles of frames that the pump has not taken
	dropping bool        // skipping the rest of a dropped frame
	closed   bool        // the session ended

	needKey    bool      // differences are dropped until a full picture starts
	behind     time.Time // capture time of the oldest dropped frame not yet replaced
	want       keyState
	cause      restartCause
	keyAskedAt time.Time
	keyTries   int // repeats of the request

	left    uint32 // helper seq of the last frame that left
	hasLeft bool
	leftAge time.Duration // the largest age a picture had when it left, until takeLeftAge
	resend  bool          // the tick wants `frame_left` again
	dropped uint64

	kick chan struct{} // cap 1: wakes the pump
}

func tileFlags(f []byte) byte { return f[1] }

func isEOF(f []byte) bool { return tileFlags(f)&link.TileFlagEndOfFrame != 0 }

func isKey(f []byte) bool { return tileFlags(f)&link.TileFlagKeyframe != 0 }

// atOrigin reports whether the tile is the top left one: a full picture starts there.
func atOrigin(f []byte) bool {
	return binary.BigEndian.Uint16(f[8:10]) == 0 && binary.BigEndian.Uint16(f[10:12]) == 0
}

// oldest is the earlier of two times, of which the zero one means none.
func oldest(a, b time.Time) time.Time {
	if a.IsZero() || (!b.IsZero() && b.Before(a)) {
		return b
	}
	return a
}

func (g *tileGate) tile(frame []byte) {
	g.mu.Lock()
	defer g.mu.Unlock()
	if g.closed {
		g.s.pics.dropped.Add(1)
		return
	}
	if p := g.pending; p != nil {
		g.pending = nil
		if isKey(frame) && !isKey(p) {
			p[1] |= link.TileFlagEndOfFrame // a full picture closes a difference frame that was cut off
		}
		g.emitLocked(p)
	}
	if isEOF(frame) {
		g.stopTimerLocked()
		g.emitLocked(frame)
		return
	}
	g.pending = frame
	idle := g.m.t.EOFIdle
	if g.timer == nil {
		g.timer = time.AfterFunc(idle, g.flushIdle)
	} else {
		g.timer.Reset(idle)
	}
}

func (g *tileGate) flushIdle() {
	g.mu.Lock()
	defer g.mu.Unlock()
	if g.pending == nil {
		return
	}
	f := g.pending
	g.pending = nil
	f[1] |= link.TileFlagEndOfFrame
	g.emitLocked(f)
}

func (g *tileGate) stopTimerLocked() {
	if g.timer != nil {
		g.timer.Stop()
	}
}

// emitLocked puts a tile into the queue or drops it. g.pending is nil.
func (g *tileGate) emitLocked(f []byte) {
	eof := isEOF(f)
	top := isKey(f) && atOrigin(f)
	// a full picture from its top ends the skipping: the dropped frame was cut off
	if g.dropping && !top {
		g.s.pics.dropped.Add(1)
		g.dropping = !eof
		return
	}
	g.dropping = false
	now := time.Now()
	fr := g.in
	switch {
	case fr == nil:
		if fr = g.startFrameLocked(now, f); fr == nil {
			g.s.pics.dropped.Add(1)
			g.dropped++
			g.behind = oldest(g.behind, now)
			g.dropping = !eof
			return
		}
	case top:
		g.coveredLocked(fr) // a cut-off picture plus a whole one is a whole one
	case !fr.key && !fr.started && g.queued >= tileQueueCap:
		g.expireLocked(now) // drops fr
		g.s.pics.dropped.Add(1)
		g.dropping = !eof
		return
	}
	fr.tiles = append(fr.tiles, f)
	fr.bytes += len(f)
	fr.seq = binary.BigEndian.Uint32(f[4:8]) // the helper's: the link writes its own over it
	g.queued++
	g.s.meter.queued(now, len(f), eof)
	g.in = fr
	if eof {
		fr.complete = true
		g.in = nil
	}
	g.kickLocked()
}

// startFrameLocked is the decision about a new frame, taken for all of it: the frame it goes into, or nil.
func (g *tileGate) startFrameLocked(now time.Time, f []byte) *outFrame {
	key := isKey(f)
	// A full picture starts at the origin. Another full-picture tile begins one only if the stream was restarted: while the
	// request still waits it is the rest of a dropped picture. Decided before the expiry below, which may drop the first part.
	whole := key && (atOrigin(f) || (g.needKey && g.want != keyWanted))
	g.expireLocked(now)
	fr := &outFrame{at: now, key: key}
	switch {
	case whole:
		g.dropFromLocked(g.unstartedLocked()) // a full picture replaces them all
		g.coveredLocked(fr)
	case g.needKey:
		return nil
	case key:
		// the rest of a picture that EOFIdle cut in two: once the first part is being sent this one is too
		fr.rest = true
		fr.started = g.unstartedLocked() == len(g.frames)
	}
	g.frames = append(g.frames, fr)
	return fr
}

// coveredLocked notes that a full picture starts in fr: what was dropped is in it, and no other is wanted.
func (g *tileGate) coveredLocked(fr *outFrame) {
	g.needKey, g.want, g.keyTries = false, keyNone, 0
	fr.replaces = oldest(fr.replaces, g.behind)
	g.behind = time.Time{}
}

// unstartedLocked is the index of the first frame whose sending has not begun.
func (g *tileGate) unstartedLocked() int {
	for i, fr := range g.frames {
		if !fr.started {
			return i
		}
	}
	return len(g.frames)
}

// dropFromLocked drops the frames from i on, none of which has begun to be sent.
func (g *tileGate) dropFromLocked(i int) {
	if i >= len(g.frames) {
		return
	}
	tiles, bytes := 0, 0
	for _, fr := range g.frames[i:] {
		tiles += len(fr.tiles)
		bytes += fr.bytes
		g.behind = oldest(g.behind, oldest(fr.at, fr.replaces))
		if fr == g.in {
			g.in = nil
			g.dropping = g.pending != nil
		}
		g.dropped++
	}
	g.queued -= tiles
	g.s.pics.dropped.Add(uint64(tiles))
	g.s.meter.discard(tiles, bytes)
	clear(g.frames[i:])
	g.frames = g.frames[:i]
}

// expireLocked drops the frames that waited too long, and the newer ones with them: they are differences to them.
func (g *tileGate) expireLocked(now time.Time) {
	i := g.unstartedLocked()
	if i == len(g.frames) || (now.Sub(g.frames[i].at) <= g.m.t.frameMaxWait() && g.queued < tileQueueCap) {
		return
	}
	g.dropFromLocked(i)
	g.needKey = true
	g.wantKeyLocked(restartDropped)
}

// wantKeyLocked notes that a full picture is wanted. One that is asked for, or queued and not begun, will do.
func (g *tileGate) wantKeyLocked(cause restartCause) {
	if g.want != keyNone {
		return
	}
	for _, fr := range g.frames {
		if fr.key && !fr.rest && !fr.started {
			return
		}
	}
	g.want, g.cause, g.keyTries = keyWanted, cause, 0
	g.kickLocked()
}

// requestKey wants a full picture of the running stream.
func (g *tileGate) requestKey(cause restartCause) {
	g.mu.Lock()
	defer g.mu.Unlock()
	if !g.closed {
		g.wantKeyLocked(cause)
	}
}

// claimKey is the pump's look before it restarts the stream for the wanted full picture.
func (g *tileGate) claimKey() (cause restartCause, repeat, ok bool) {
	g.mu.Lock()
	defer g.mu.Unlock()
	ok = g.want == keyWanted && (len(g.frames) == 0 || !g.frames[0].started)
	return g.cause, g.keyTries > 0, ok
}

// restart is called when the stream (re)starts with a full picture: the frames not begun are dropped. A frame that is
// being sent is finished.
func (g *tileGate) restart(cause restartCause, repeat bool) {
	g.mu.Lock()
	defer g.mu.Unlock()
	g.dropFromLocked(g.unstartedLocked())
	if g.pending != nil && g.in == nil { // not a tile of a frame that goes on
		g.stopTimerLocked()
		g.pending = nil
		g.s.pics.dropped.Add(1)
		if !g.dropping {
			g.dropped++
			g.behind = oldest(g.behind, time.Now())
			g.dropping = true
		}
	}
	if !repeat {
		g.keyTries = 0
	}
	g.needKey, g.want, g.cause, g.keyAskedAt = true, keyAsked, cause, time.Now()
	g.resend = false
	g.kickLocked()
}

// reset throws the whole queue away: the helper that captured it is gone. What was in it counts as dropped until a
// full picture leaves.
func (g *tileGate) reset() {
	g.mu.Lock()
	defer g.mu.Unlock()
	g.resetLocked()
}

// stop is reset for a session that ended: nothing more is queued.
func (g *tileGate) stop() {
	g.mu.Lock()
	defer g.mu.Unlock()
	g.resetLocked()
	g.closed = true
}

func (g *tileGate) resetLocked() {
	g.stopTimerLocked()
	if g.pending != nil {
		g.s.pics.dropped.Add(1)
		if g.in == nil && !g.dropping {
			g.dropped++
			g.behind = oldest(g.behind, time.Now())
		}
		g.pending = nil
	}
	bytes := 0
	for _, fr := range g.frames {
		for _, t := range fr.tiles {
			bytes += len(t)
		}
		if len(fr.tiles) > 0 || !fr.complete {
			g.behind = oldest(g.behind, oldest(fr.at, fr.replaces))
			g.dropped++
		}
	}
	g.s.pics.dropped.Add(uint64(g.queued))
	g.s.meter.discard(g.queued, bytes)
	g.s.meter.cut()
	g.frames, g.in, g.queued = nil, nil, 0
	g.dropping, g.needKey, g.want, g.keyTries = false, false, keyNone, 0
	g.hasLeft, g.resend = false, false
	g.kickLocked()
}

// owns reports whether fr is still the frame that is being sent.
func (g *tileGate) owns(fr *outFrame) bool {
	g.mu.Lock()
	defer g.mu.Unlock()
	return g.ownsLocked(fr)
}

func (g *tileGate) ownsLocked(fr *outFrame) bool { return len(g.frames) > 0 && g.frames[0] == fr }

// removeHeadLocked drops what is left of the frame that is being sent.
func (g *tileGate) removeHeadLocked(fr *outFrame) {
	for _, t := range fr.tiles {
		g.s.meter.done(len(t), isEOF(t), false)
	}
	g.s.pics.dropped.Add(uint64(len(fr.tiles)))
	g.queued -= len(fr.tiles)
	if !fr.complete {
		g.s.meter.cut()
	}
	if fr == g.in {
		g.in = nil
		g.dropping = g.pending != nil
	}
	g.behind = oldest(g.behind, oldest(fr.at, fr.replaces))
	g.dropped++
	g.frames[0] = nil
	g.frames = g.frames[1:]
}

// abandon drops the rest of the frame: the session may not send now.
func (g *tileGate) abandon(fr *outFrame) {
	g.mu.Lock()
	defer g.mu.Unlock()
	if g.ownsLocked(fr) {
		g.removeHeadLocked(fr)
	}
}

// lost drops the rest of the frame that could not be sent: the next picture must be a full one.
func (g *tileGate) lost(fr *outFrame) {
	g.mu.Lock()
	defer g.mu.Unlock()
	if !g.ownsLocked(fr) {
		return
	}
	g.removeHeadLocked(fr)
	for _, f := range g.frames {
		if f.key && !f.rest && !f.started {
			return // a queued full picture repairs it
		}
	}
	g.dropFromLocked(g.unstartedLocked()) // differences to the lost frame
	g.needKey = true
	g.wantKeyLocked(restartSendError)
}

// leave removes the frame that has left. send: the helper is to be told its seq; false when the frame is gone already,
// or a full picture is asked for instead.
func (g *tileGate) leave(fr *outFrame) (seq uint32, send bool) {
	g.mu.Lock()
	defer g.mu.Unlock()
	if !g.ownsLocked(fr) {
		return 0, false
	}
	g.frames[0] = nil
	g.frames = g.frames[1:]
	g.left, g.hasLeft = fr.seq, true
	g.leftAge = max(g.leftAge, time.Since(oldest(fr.at, fr.replaces)))
	ask := g.want == keyWanted && (len(g.frames) == 0 || !g.frames[0].started)
	return fr.seq, !ask
}

// emptyLocked reports whether nothing of a picture is in the gate.
func (g *tileGate) emptyLocked() bool { return len(g.frames) == 0 && g.pending == nil }

// resendSeq is the `frame_left` to say again, if it still stands.
func (g *tileGate) resendSeq() (uint32, bool) {
	g.mu.Lock()
	defer g.mu.Unlock()
	return g.left, g.hasLeft && g.want == keyNone && g.emptyLocked()
}

// tick is the once-a-second look: drop what waited too long, say `frame_left` again while there is nothing to send (one
// may have been missed), and wake the pump.
func (g *tileGate) tick(now time.Time) {
	g.mu.Lock()
	defer g.mu.Unlock()
	g.expireLocked(now)
	if g.hasLeft && g.want == keyNone && g.emptyLocked() {
		g.resend = true
	}
	g.kickLocked()
}

// age is how long ago the oldest picture that has not left was captured, a dropped one until a full picture that
// stands in for it has left; 0 when there is none.
func (g *tileGate) age(now time.Time) time.Duration {
	g.mu.Lock()
	defer g.mu.Unlock()
	at := g.behind
	for _, fr := range g.frames {
		at = oldest(at, oldest(fr.at, fr.replaces))
	}
	if at.IsZero() {
		return 0
	}
	return now.Sub(at)
}

// takeLeftAge is the largest age a picture had when it left since the call before. A picture can be older than
// lateAfter for less than the time between two looks of watchPictures.
func (g *tileGate) takeLeftAge() time.Duration {
	g.mu.Lock()
	defer g.mu.Unlock()
	age := g.leftAge
	g.leftAge = 0
	return age
}

// droppedFrames is how many frames the gate has dropped.
func (g *tileGate) droppedFrames() uint64 {
	g.mu.Lock()
	defer g.mu.Unlock()
	return g.dropped
}

type pumpAction int

const (
	pumpWait   pumpAction = iota // until the kick, or `until`
	pumpTile                     // send a tile of the frame
	pumpLeave                    // the frame's tiles are all written
	pumpAsk                      // restart the stream for a full picture
	pumpResend                   // say `frame_left` again
)

type pumpStep struct {
	do    pumpAction
	frame *outFrame
	tile  []byte
	until time.Time
}

// next is what the pump does now.
func (g *tileGate) next(now time.Time) pumpStep {
	g.mu.Lock()
	defer g.mu.Unlock()
	if len(g.frames) > 0 && g.frames[0].started {
		return g.takeLocked(g.frames[0])
	}
	if g.want == keyWanted {
		return pumpStep{do: pumpAsk}
	}
	g.expireLocked(now)
	switch {
	case g.want == keyWanted:
		return pumpStep{do: pumpAsk}
	case len(g.frames) > 0:
		fr := g.frames[0]
		fr.started = true
		for _, r := range g.frames[1:] {
			if !r.rest {
				break
			}
			r.started = true // the rest of the same picture
		}
		return g.takeLocked(fr)
	case g.resend:
		g.resend = false
		return pumpStep{do: pumpResend}
	case g.want == keyAsked:
		until := g.keyAskedAt.Add(g.m.t.keyWait(g.keyTries))
		if now.Before(until) {
			return pumpStep{do: pumpWait, until: until}
		}
		g.want = keyWanted // no first tile: ask again
		g.keyTries++
		return pumpStep{do: pumpAsk}
	}
	return pumpStep{do: pumpWait}
}

// takeLocked hands the pump the next tile of fr, the first frame of the queue.
func (g *tileGate) takeLocked(fr *outFrame) pumpStep {
	if len(fr.tiles) > 0 {
		t := fr.tiles[0]
		fr.tiles[0] = nil
		fr.tiles = fr.tiles[1:]
		g.queued--
		return pumpStep{do: pumpTile, frame: fr, tile: t}
	}
	if fr.complete {
		return pumpStep{do: pumpLeave, frame: fr}
	}
	return pumpStep{do: pumpWait}
}

func (g *tileGate) kickLocked() {
	select {
	case g.kick <- struct{}{}:
	default:
	}
}

// wait blocks the pump until it is kicked, until passes (zero: no limit) or ctx ends.
func (g *tileGate) wait(ctx context.Context, until time.Time) {
	var due <-chan time.Time
	if !until.IsZero() {
		t := time.NewTimer(time.Until(until))
		defer t.Stop()
		due = t.C
	}
	select {
	case <-ctx.Done():
	case <-g.kick:
	case <-due:
	}
}
