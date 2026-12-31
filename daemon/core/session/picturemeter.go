// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package session

import (
	"fmt"
	"strconv"
	"strings"
	"sync"
	"time"

	"github.com/abt-nz/it-support/daemon/core/link"
)

// Whether the picture of a session leaves the PC in time: what waits in the service's tile queue, what the link's
// flow-control window saw, and why the stream was restarted. The lines go to the PC's own log: numbers and the session
// id only, no path, title, login or monitor name.

const (
	lateAfter     = 5 * time.Second // a picture that waits longer than this is late
	lateLineEvery = 5 * time.Second // the `picture late` line is repeated this often
	soFarEvery    = time.Minute     // the `pictures so far` line
	watchEvery    = time.Second
)

// restartCause says why the stream was started again with a full picture.
type restartCause int

const (
	restartFirst     restartCause = iota // the session's first stream
	restartRelay                         // the relay asked for a full picture
	restartMonitor                       // another monitor
	restartRespawn                       // a new helper
	restartDropped                       // the service dropped tiles
	restartSendError                     // a tile could not be sent
	restartCauses
)

var restartNames = [restartCauses]string{"first", "relay", "monitor", "respawn", "dropped", "send_error"}

// screenMeter is an Uplink whose flow-control window keeps statistics (*link.Link).
type screenMeter interface {
	ScreenStats(stream byte) link.ScreenStats
}

// The assertion in readScreenStats is optional; this one stops the link from losing the method unnoticed.
var _ screenMeter = (*link.Link)(nil)

// ackPeaker is an Uplink whose window tells how long the acks since the last call took (*link.Link).
type ackPeaker interface {
	AckPeak(stream byte) time.Duration
}

var _ ackPeaker = (*link.Link)(nil)

// meterFrame is a frame of the queue: its tiles that have not left yet.
type meterFrame struct {
	at           time.Time // arrival of its first tile
	tiles, bytes int
	open         bool // more tiles of it may come
}

// pictureMeter counts one session's queued pictures. It has its own lock and calls nothing while it holds it.
type pictureMeter struct {
	mu     sync.Mutex
	frames []meterFrame // oldest first; the one being sent is frames[0]

	tiles, bytes             int // queued now
	maxTiles, maxBytes       int
	beforeTiles, beforeBytes int // the maxima before the last queued, for undo
	framesIn, framesOut      uint64
	bytesOut                 uint64
	restarts                 [restartCauses]uint64
	maxAge                   time.Duration
	lateSince                time.Time // zero: not late
	lateTotal, lateMax       time.Duration
	maxLateAge               time.Duration // the session's largest lateMax
	measured                 bool          // the uplink is a screenMeter
	baseStats, lastStats     link.ScreenStats
}

// meterSnap is the meter at one moment; a line tells what happened between two of them.
type meterSnap struct {
	at                  time.Time
	age                 time.Duration // of the oldest queued frame; 0 = nothing queued
	lateAge             time.Duration // what is late when above lateAfter; set by watchPictures, not by the meter
	tiles, frames       int
	bytes               int
	framesIn, framesOut uint64
	bytesOut            uint64
	restarts            [restartCauses]uint64
	maxAge, late        time.Duration
	maxLateAge          time.Duration
	maxTiles, maxBytes  int
	measured            bool
	base, stats         link.ScreenStats // at activation, and the last reading
}

// queued is called for every tile BEFORE it is offered to the queue, so done can never come first.
func (p *pictureMeter) queued(now time.Time, n int, eof bool) {
	p.mu.Lock()
	defer p.mu.Unlock()
	if len(p.frames) == 0 || !p.frames[len(p.frames)-1].open {
		p.frames = append(p.frames, meterFrame{at: now, open: true})
	}
	f := &p.frames[len(p.frames)-1]
	f.tiles++
	f.bytes += n
	f.open = !eof
	p.tiles++
	p.bytes += n
	p.beforeTiles, p.beforeBytes = p.maxTiles, p.maxBytes
	p.maxTiles, p.maxBytes = max(p.maxTiles, p.tiles), max(p.maxBytes, p.bytes)
	if eof {
		p.framesIn++
	}
}

// undo takes the last queued back: the queue refused the tile, and the rest of its frame is dropped. framesIn keeps
// what came in, a refused end-of-frame tile too: a count that goes down would give a line a negative rate.
func (p *pictureMeter) undo(n int, _ bool) {
	p.mu.Lock()
	defer p.mu.Unlock()
	if len(p.frames) == 0 {
		return
	}
	f := &p.frames[len(p.frames)-1]
	f.tiles--
	f.bytes -= n
	f.open = true
	p.tiles--
	p.bytes -= n
	p.maxTiles, p.maxBytes = p.beforeTiles, p.beforeBytes
	p.cutLocked()
}

// cut ends the last frame: its end-of-frame tile will not come.
func (p *pictureMeter) cut() {
	p.mu.Lock()
	defer p.mu.Unlock()
	p.cutLocked()
}

func (p *pictureMeter) cutLocked() {
	if n := len(p.frames); n > 0 && p.frames[n-1].open {
		p.frames[n-1].open = false
		if p.frames[n-1].tiles == 0 {
			p.frames = p.frames[:n-1]
		}
	}
}

// discard takes the newest queued tiles out: the gate dropped frames that had not begun to be sent.
func (p *pictureMeter) discard(tiles, bytes int) {
	p.mu.Lock()
	defer p.mu.Unlock()
	p.tiles -= tiles
	p.bytes -= bytes
	for n := len(p.frames); tiles > 0 && n > 0; n-- {
		f := &p.frames[n-1]
		if f.tiles > tiles { // the rest of the newest frame that stays
			f.tiles -= tiles
			f.bytes -= bytes
			f.open = false
			return
		}
		tiles -= f.tiles
		bytes -= f.bytes
		p.frames = p.frames[:n-1]
	}
}

// done takes the oldest queued tile out: the pump sent it, failed to, or dropped it.
func (p *pictureMeter) done(n int, eof, sent bool) {
	p.mu.Lock()
	defer p.mu.Unlock()
	if len(p.frames) == 0 {
		return
	}
	p.ageLocked(time.Now())
	f := &p.frames[0]
	f.tiles--
	f.bytes -= n
	p.tiles--
	p.bytes -= n
	if f.tiles == 0 && !f.open {
		p.frames = p.frames[1:]
	}
	if sent {
		p.bytesOut += uint64(n)
		if eof {
			p.framesOut++
		}
	}
}

func (p *pictureMeter) restarted(c restartCause) {
	p.mu.Lock()
	defer p.mu.Unlock()
	p.restarts[c]++
}

// ageLocked is the age of the oldest queued frame at now, noted in the maxima.
func (p *pictureMeter) ageLocked(now time.Time) time.Duration {
	if len(p.frames) == 0 {
		return 0
	}
	age := now.Sub(p.frames[0].at)
	p.maxAge = max(p.maxAge, age)
	if !p.lateSince.IsZero() {
		p.lateMax = max(p.lateMax, age)
	}
	return age
}

// activate notes the link's numbers when the session becomes active: its own are what comes after.
func (p *pictureMeter) activate(st link.ScreenStats, measured bool) {
	p.mu.Lock()
	defer p.mu.Unlock()
	p.measured, p.baseStats, p.lastStats = measured, st, st
}

// keep holds on to the newest reading of the session's connection. Its counters only grow, so a zero or smaller one
// comes from a connection that is gone, and the last good one stays.
func (p *pictureMeter) keep(st link.ScreenStats) {
	p.mu.Lock()
	defer p.mu.Unlock()
	if st != (link.ScreenStats{}) && st.WrittenBytes >= p.lastStats.WrittenBytes {
		p.lastStats = st
	}
}

// lateness notes at one look whether the picture is late. over is true at the first look after late ones, with how
// long it lasted and the largest age in that time.
func (p *pictureMeter) lateness(now time.Time, age time.Duration) (lasted, largest time.Duration, over bool) {
	p.mu.Lock()
	defer p.mu.Unlock()
	switch {
	case age > lateAfter:
		if p.lateSince.IsZero() {
			p.lateSince, p.lateMax = now, 0
		}
		p.lateMax = max(p.lateMax, age)
	case !p.lateSince.IsZero():
		lasted, largest, over = now.Sub(p.lateSince), p.lateMax, true
		p.lateTotal += lasted
		p.lateSince = time.Time{}
	}
	p.maxLateAge = max(p.maxLateAge, p.lateMax)
	return lasted, largest, over
}

func (p *pictureMeter) snapshot(now time.Time) meterSnap {
	p.mu.Lock()
	defer p.mu.Unlock()
	age := p.ageLocked(now)
	late := p.lateTotal
	if !p.lateSince.IsZero() {
		late += now.Sub(p.lateSince)
	}
	return meterSnap{
		at: now, age: age, tiles: p.tiles, frames: len(p.frames), bytes: p.bytes,
		framesIn: p.framesIn, framesOut: p.framesOut, bytesOut: p.bytesOut, restarts: p.restarts,
		maxAge: p.maxAge, late: late, maxLateAge: max(p.maxLateAge, p.lateMax),
		maxTiles: p.maxTiles, maxBytes: p.maxBytes,
		measured: p.measured, base: p.baseStats, stats: p.lastStats,
	}
}

// readScreenStats hands the link's numbers of s's stream to its meter; false when the uplink keeps none.
func (m *Manager) readScreenStats(s *sess) (link.ScreenStats, bool) {
	sm, ok := m.up.(screenMeter)
	if !ok {
		return link.ScreenStats{}, false
	}
	return sm.ScreenStats(s.stream), true
}

// takeAckPeak is the longest an ack of s's stream took, of those since the call before; 0 when the uplink does not tell.
func (m *Manager) takeAckPeak(s *sess) time.Duration {
	if a, ok := m.up.(ackPeaker); ok {
		return a.AckPeak(s.stream)
	}
	return 0
}

// watchPictures is the once-a-second look at s while it lasts: it lets the gate drop what waited too long, tells the
// relay that the picture is late, and writes when it is and once a minute how it goes. It never waits on the relay.
func (m *Manager) watchPictures(s *sess) {
	tick := time.NewTicker(watchEvery)
	defer tick.Stop()
	start := s.meter.snapshot(time.Now())
	lateMark, soFarMark := start, start // the last line of each kind
	late := false
	var notice lateNotice
	for {
		select {
		case <-s.ctx.Done():
			return
		case <-tick.C:
		}
		s.gate.tick(time.Now())
		st, _ := m.readScreenStats(s)
		s.meter.keep(st)
		cur := s.meter.snapshot(time.Now())
		// The meter times the tiles that are queued, the gate also what was dropped, the window what is not acked: a
		// paced helper's picture can be late with nothing queued.
		cur.lateAge = max(cur.age, s.gate.age(cur.at), st.OldestUnacked)
		lasted, largest, over := s.meter.lateness(cur.at, cur.lateAge)
		// An ending session's queue is thrown away: that is not a picture that caught up.
		m.mu.Lock()
		ended := s.state == stEnded
		m.mu.Unlock()
		if ended {
			return
		}
		// the notice also counts what was late between two looks only: a picture that left late, an ack that came late
		m.noticeLate(s, &notice, cur.at, max(cur.lateAge, s.gate.takeLeftAge(), m.takeAckPeak(s)))
		switch {
		case over:
			late = false
			m.logf("session %s: picture no longer late: lasted %.0fs, largest age %s", s.id, lasted.Seconds(), seconds(largest))
		case cur.lateAge > lateAfter && (!late || cur.at.Sub(lateMark.at) > lateLineEvery-watchEvery/2):
			late = true
			m.logf("session %s: picture late: %s", s.id, m.pictureLine(cur, lateMark))
			lateMark = cur
		}
		if cur.at.Sub(soFarMark.at) > soFarEvery-watchEvery/2 {
			m.logf("session %s: pictures so far: %s", s.id, m.pictureLine(cur, soFarMark))
			soFarMark = cur
		}
	}
}

// pictureLine is the state at cur, with the rates and waits of the time since since.
func (m *Manager) pictureLine(cur, since meterSnap) string {
	period := cur.at.Sub(since.at)
	perSecond := func(n uint64) float64 {
		if period <= 0 {
			return 0
		}
		return float64(n) / period.Seconds()
	}
	wait, write, unacked, oldest, acks, acked, ackMax, cleared := "-", "-", "-", "-", "[-]", "-", "-", "-"
	limit, rate, maxUnacked := "-", "-", "-"
	if cur.measured {
		d := cur.stats.Sub(since.stats)
		wait, write = seconds(d.AckWait), seconds(d.Write)
		unacked, oldest = strconv.Itoa(d.Unacked), seconds(d.OldestUnacked)
		acks, acked = ackBuckets(d), fmt.Sprintf("%.0fkB/s", perSecond(d.AckedBytes)/1e3)
		ackMax, cleared = seconds(d.AckMax), strconv.FormatUint(d.StallClears, 10)
		limit, rate = kilobytes(int64(d.Limit)), kilobytes(d.Rate)+"/s"
		maxUnacked = kilobytes(int64(d.MaxUnackedBytes))
	}
	return fmt.Sprintf("age=%s queue=%dt/%df/%s period=%s in=%.1ffps out=%.1ffps out_rate=%.0fkB/s ack_wait=%s writing=%s unacked=%s oldest_unacked=%s acks%s acked=%s ack_max=%s cleared=%s limit=%s est_rate=%s max_unacked=%s late_age=%s %s",
		seconds(cur.age), cur.tiles, cur.frames, megabytes(cur.bytes), seconds(period),
		perSecond(cur.framesIn-since.framesIn), perSecond(cur.framesOut-since.framesOut), perSecond(cur.bytesOut-since.bytesOut)/1e3,
		wait, write, unacked, oldest, acks, acked, ackMax, cleared, limit, rate, maxUnacked, seconds(cur.lateAge), restartsField(cur.restarts))
}

// pictureTotals is the whole session's, for the closing line.
func (m *Manager) pictureTotals(s *sess) string {
	st, _ := m.readScreenStats(s)
	s.meter.keep(st)
	cur := s.meter.snapshot(time.Now())
	wait, write, acks, acked, ackMax, cleared, maxUnacked := "-", "-", "[-]", "-", "-", "-", "-"
	if cur.measured {
		d := cur.stats.Sub(cur.base)
		wait, write = seconds(d.AckWait), seconds(d.Write)
		acks, acked = ackBuckets(d), megabytes(int(d.AckedBytes))
		ackMax, cleared = seconds(d.AckMax), strconv.FormatUint(d.StallClears, 10)
		maxUnacked = kilobytes(int64(d.MaxUnackedBytes))
	}
	return fmt.Sprintf("max_age=%s late=%.0fs max_late_age=%s max_queue=%dt/%s in=%df out=%df/%s ack_wait=%s writing=%s acks%s acked=%s ack_max=%s cleared=%s max_unacked=%s %s",
		seconds(cur.maxAge), cur.late.Seconds(), seconds(cur.maxLateAge), cur.maxTiles, megabytes(cur.maxBytes), cur.framesIn, cur.framesOut,
		megabytes(int(cur.bytesOut)), wait, write, acks, acked, ackMax, cleared, maxUnacked, restartsField(cur.restarts))
}

func seconds(d time.Duration) string { return fmt.Sprintf("%.1fs", d.Seconds()) }

func megabytes(n int) string { return fmt.Sprintf("%.1fMB", float64(n)/1e6) }

func kilobytes(n int64) string { return fmt.Sprintf("%.0fkB", float64(n)/1e3) }

func ackBuckets(st link.ScreenStats) string {
	label := func(d time.Duration) string { return strconv.FormatFloat(d.Seconds(), 'g', -1, 64) + "s" }
	each := make([]string, 0, len(st.Acks))
	for i, d := range link.AckBounds {
		each = append(each, fmt.Sprintf("<=%s:%d", label(d), st.Acks[i]))
	}
	each = append(each, fmt.Sprintf(">%s:%d", label(link.AckBounds[len(link.AckBounds)-1]), st.Acks[len(link.AckBounds)]))
	return "[" + strings.Join(each, " ") + "]"
}

func restartsField(n [restartCauses]uint64) string {
	each := make([]string, 0, len(n))
	for i, v := range n {
		each = append(each, fmt.Sprintf("%s=%d", restartNames[i], v))
	}
	return "restarts[" + strings.Join(each, " ") + "]"
}
