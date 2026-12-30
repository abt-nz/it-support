// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package session

import (
	"sync"
	"time"

	"github.com/abt-nz/it-support/daemon/core/link"
)

// startStream asks the helper to (re)start the tile stream. With keyframe a
// restart begins with a keyframe (the helper diffs against nothing) and the
// gate/window forget their state. Without it (an fps/quality-only change) the
// helper changes the running stream in place, keeps its previous frame and
// sends no keyframe, so the gate and the flow-control window stay as they are.
// cause is counted for a restart with a keyframe.
func (m *Manager) startStream(s *sess, hc *helperConn, cfg streamCfg, keyframe bool, cause restartCause) {
	if !m.current(s, hc, true) {
		return
	}
	if keyframe {
		s.gate.restart()
		m.up.ResetScreenWindow()
		s.meter.restarted(cause)
	}
	_ = hc.send(map[string]any{"t": "stream_start", "monitor": cfg.Monitor, "fps_max": cfg.FPSMax, "quality": cfg.Quality, "keyframe": keyframe})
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

// tilePump sends queued tiles. SendBinary may block on the flow-control
// window; the helper reader never does.
func (m *Manager) tilePump() {
	for {
		select {
		case <-m.closed:
			return
		case q := <-m.tiles:
			m.mu.Lock()
			ok := q.s.state == stActive && q.s.indicatorOK && m.sessions[q.s.id] == q.s
			m.mu.Unlock()
			if !ok {
				q.s.pics.dropped.Add(1)
				q.s.meter.done(len(q.frame), isEOF(q.frame), false)
				continue // ended, aborted or respawning: nothing more leaves the PC
			}
			err := m.up.SendBinary(q.frame)
			q.s.meter.done(len(q.frame), isEOF(q.frame), err == nil)
			if err != nil {
				q.s.pics.failed.Add(1)
				q.s.gate.requestKey() // the frame was lost; the next one must be complete
			} else {
				q.s.pics.sent.Add(1)
			}
		}
	}
}

// tileGate turns the helper's tile stream into whole frames for the relay:
//   - every run of tiles ends with an end-of-frame tile: a tile without the
//     flag is held back until the next tile arrives, and if none arrives
//     within EOFIdle it is sent WITH the flag (the relay acks only flagged
//     tiles; a frame without one would hold a flow-control slot);
//   - when the queue is too full at a frame start, the whole frame is
//     dropped and a keyframe is requested; delta tiles are then dropped
//     until a keyframe tile starts a frame (or KeyWait passes).
type tileGate struct {
	m *Manager
	s *sess

	mu       sync.Mutex
	pending  []byte
	timer    *time.Timer
	inFrame  bool // emitted tiles of a frame, its end-of-frame not yet
	dropping bool // dropping the rest of the current frame
	needKey  bool
	keySince time.Time
	keyAsked bool
}

func tileFlags(f []byte) byte { return f[1] }

func isEOF(f []byte) bool { return tileFlags(f)&link.TileFlagEndOfFrame != 0 }

func isKey(f []byte) bool { return tileFlags(f)&link.TileFlagKeyframe != 0 }

func (g *tileGate) tile(frame []byte) {
	g.mu.Lock()
	defer g.mu.Unlock()
	if g.pending != nil {
		g.emitLocked(g.pending)
		g.pending = nil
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

func (g *tileGate) emitLocked(f []byte) {
	eof := isEOF(f)
	if !g.inFrame && !g.dropping {
		// frame start: decide for the whole frame
		if g.needKey && !isKey(f) && time.Since(g.keySince) < g.m.t.KeyWait {
			g.dropping = true
		} else if len(g.m.tiles) > cap(g.m.tiles)/2 {
			g.dropping = true
			g.askKeyLocked(restartDropped)
		} else {
			g.needKey, g.keyAsked = false, false
		}
	}
	if g.dropping {
		g.s.pics.dropped.Add(1)
		if eof {
			g.dropping = false
			g.inFrame = false
		}
		return
	}
	q := queued{s: g.s, frame: f, at: time.Now()}
	g.s.meter.queued(q.at, len(f), eof)
	select {
	case g.m.tiles <- q:
		g.inFrame = !eof
	default:
		// queue full mid-frame: drop the rest of this frame, ask for a keyframe
		g.s.meter.undo(len(f), eof)
		g.s.pics.dropped.Add(1)
		g.dropping = !eof
		g.inFrame = false
		g.askKeyLocked(restartDropped)
	}
}

// askKeyLocked marks that the stream needs a keyframe and asks the helper
// for one (a stream restart), at most once per wait.
func (g *tileGate) askKeyLocked(cause restartCause) {
	if !g.needKey {
		g.needKey = true
		g.keySince = time.Now()
	}
	if g.keyAsked {
		return
	}
	g.keyAsked = true
	go g.m.restartStream(g.s, cause)
}

func (g *tileGate) requestKey() {
	g.mu.Lock()
	defer g.mu.Unlock()
	g.askKeyLocked(restartSendError)
}

// restart is called when the stream (re)starts: the next tiles are a keyframe.
func (g *tileGate) restart() {
	g.mu.Lock()
	defer g.mu.Unlock()
	g.stopTimerLocked()
	g.dropPendingLocked()
	g.s.meter.cut()
	g.inFrame, g.dropping = false, false
	g.needKey, g.keySince, g.keyAsked = true, time.Now(), true
}

func (g *tileGate) reset() {
	g.mu.Lock()
	defer g.mu.Unlock()
	g.stopTimerLocked()
	g.dropPendingLocked()
	g.s.meter.cut()
	g.inFrame, g.dropping, g.needKey, g.keyAsked = false, false, false, false
}

// dropPendingLocked throws away the held-back tile, if any.
func (g *tileGate) dropPendingLocked() {
	if g.pending != nil {
		g.s.pics.dropped.Add(1)
		g.pending = nil
	}
}

func (m *Manager) restartStream(s *sess, cause restartCause) {
	m.mu.Lock()
	hc, cfg := s.hc, s.cfg
	ok := s.state == stActive && s.indicatorOK && hc != nil && cfg != nil
	m.mu.Unlock()
	if ok {
		m.startStream(s, hc, *cfg, true, cause)
	}
}
