// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package session

import (
	"fmt"
	"testing"
	"testing/synctest"
	"time"

	"github.com/abt-nz/it-support/daemon/core/link"
)

// Much motion stays smooth on a fast line with a long round trip, and nothing is lost of the fresh picture on a slow
// one: the whole path of slow_line_test.go, with its model of the line.

const (
	fastLine = 2_500_000 // 20 Mbit/s
	longAck  = 250 * time.Millisecond
	shortAck = 50 * time.Millisecond
)

// seen is what one stream showed from the start of the counted window to its end.
type seen struct {
	frames             int           // frames that arrived whole in the window
	age                time.Duration // the oldest the viewer showed in the window, looked at every 100 ms
	lag                time.Duration // the longest lag in the window
	minLimit, maxLimit int           // of the whole run
}

// lookAt runs the line until `to` and looks at the streams every 100 ms: the measured rate is never above what `line`
// gives for the time (0: no limit). The window that is counted starts at `from`. `at` happens at its times.
func lookAt(t *testing.T, up *lineUp, start time.Time, from, to time.Duration, line func(time.Duration) int,
	at map[time.Duration]func(), streams ...byte) []seen {
	t.Helper()
	out := make([]seen, len(streams))
	before := make([]int, len(streams))
	above := false
	for d := time.Duration(0); d <= to; d += 100 * time.Millisecond {
		sleepUntil(start.Add(d))
		if f := at[d]; f != nil {
			f()
		}
		for i, stream := range streams {
			s, st := &out[i], up.win.Stats(stream)
			if r := line(d); r > 0 && st.Rate > int64(r) && !above {
				above = true
				t.Errorf("stream %d at %v: rate %d on a line of %d", stream, d, st.Rate, r)
			}
			if st.Limit > 0 { // 0: the window has not seen the stream yet
				if s.minLimit == 0 || st.Limit < s.minLimit {
					s.minLimit = st.Limit
				}
				s.maxLimit = max(s.maxLimit, st.Limit)
			}
			if d < from {
				continue
			}
			p := up.pic(stream)
			if d == from {
				before[i] = p.state().complete
				p.takeLag()
			}
			s.age = max(s.age, p.age(t))
		}
	}
	for i, stream := range streams {
		p := up.pic(stream)
		out[i].frames, out[i].lag = p.state().complete-before[i], p.takeLag()
	}
	return out
}

func lineOf(rate int) func(time.Duration) int { return func(time.Duration) int { return rate } }

// wantKept: the picture stayed whole, every frame but the first was a difference and nothing was dropped.
func wantKept(t *testing.T, up *lineUp, m *Manager, stream byte, sid string) {
	t.Helper()
	st := up.pic(stream).state()
	wantWhole(t, st)
	if c := picCounts(t, m, sid); st.fulls != 1 || c.dropped != 0 {
		t.Errorf("%s: %d full pictures and %d tiles dropped", sid, st.fulls, c.dropped)
	}
}

// wantQuiet: no picture was reported late and no window was cleared.
func wantQuiet(t *testing.T, up *lineUp, streams ...byte) {
	t.Helper()
	if r := up.lates(); len(r) != 0 {
		t.Errorf("reported late: %v", r)
	}
	for _, stream := range streams {
		if n := up.win.Stats(stream).StallClears; n != 0 {
			t.Errorf("the window of stream %d was cleared %d times", stream, n)
		}
	}
}

// longRun is one session with frames of `tiles` tiles, counted from 10 s to 40 s.
type longRun struct {
	rate, sockBuf, tiles int
	ackDelay, bunch      time.Duration
}

type wanted struct {
	fps      int           // at least; 0: not asserted
	age, lag time.Duration // at most; 0: not asserted
	limit    int           // the limit in force throughout; 0: not asserted
}

func (r longRun) check(t *testing.T, w wanted) {
	t.Helper()
	synctest.Test(t, func(t *testing.T) {
		up := newLineUp(r.rate, r.sockBuf, r.ackDelay)
		up.bunch = r.bunch
		m := startSlow(t, up, r.tiles, false)
		s := lookAt(t, up, time.Now(), 10*time.Second, 40*time.Second, lineOf(r.rate), nil, 0)[0]
		if s.frames < 30*w.fps {
			t.Errorf("%d frames in 30 s, want at least %d", s.frames, 30*w.fps)
		}
		if w.age > 0 && s.age > w.age {
			t.Errorf("the viewer showed a picture %v old, want at most %v", s.age, w.age)
		}
		if w.lag > 0 && s.lag > w.lag {
			t.Errorf("a frame arrived %v after its capture, want at most %v", s.lag, w.lag)
		}
		if w.limit > 0 && (s.minLimit != w.limit || s.maxLimit != w.limit) {
			t.Errorf("the limit went from %d to %d, want %d throughout", s.minLimit, s.maxLimit, w.limit)
		}
		wantKept(t, up, m, 0, "s_1")
		wantQuiet(t, up, 0)
	})
}

func TestLongRoundTripKeepsTheFrameRate(t *testing.T) {
	half := 500 * time.Millisecond
	t.Run("70 kB", func(t *testing.T) {
		longRun{tiles: 28, ackDelay: longAck}.check(t, wanted{fps: 10, age: half})
	})
	t.Run("200 kB", func(t *testing.T) {
		longRun{tiles: 80, ackDelay: longAck}.check(t, wanted{fps: 7, age: half})
	})
	for _, sockBuf := range []int{0, 1 << 20} {
		t.Run(fmt.Sprintf("70 kB at 20 Mbit/s, buffer %d", sockBuf), func(t *testing.T) {
			longRun{rate: fastLine, sockBuf: sockBuf, tiles: 28, ackDelay: longAck}.check(t, wanted{fps: 10, age: half})
		})
		// two frames a round trip under MaxPipelineBytes: no more than 6 a second are possible
		t.Run(fmt.Sprintf("200 kB at 20 Mbit/s, buffer %d", sockBuf), func(t *testing.T) {
			longRun{rate: fastLine, sockBuf: sockBuf, tiles: 80, ackDelay: longAck}.
				check(t, wanted{fps: 5, age: 600 * time.Millisecond})
		})
	}
}

// A full line of 4 Mbit/s: smoother than one frame a round trip, and the picture does not get old.
func TestSaturatedLineStaysFresh(t *testing.T) {
	const age = 950 * time.Millisecond
	for _, sockBuf := range []int{0, 1 << 20} {
		t.Run(fmt.Sprintf("long round trip, buffer %d", sockBuf), func(t *testing.T) {
			longRun{rate: 500_000, sockBuf: sockBuf, tiles: 40, ackDelay: longAck}.
				check(t, wanted{fps: 4, age: age, lag: 750 * time.Millisecond})
		})
	}
	t.Run("short round trip", func(t *testing.T) {
		longRun{rate: 500_000, sockBuf: 1 << 20, tiles: 28, ackDelay: shortAck}.
			check(t, wanted{fps: 6, age: age, lag: 700 * time.Millisecond})
	})
}

// A line of 20 Mbit/s drops to 1 Mbit/s while pictures are on it: they are late by the bytes that were already sent,
// once, and then as on any slow line.
func TestLineGetsSlowUnderWay(t *testing.T) {
	const drop, end = 10 * time.Second, 60 * time.Second
	for _, c := range []struct {
		name           string
		tiles          int
		worst          time.Duration // the longest lag
		settled, later time.Duration // from `drop+settled` the longest lag is `later`
	}{
		{"70 kB", 28, 2600 * time.Millisecond, 3500 * time.Millisecond, 1400 * time.Millisecond},
		{"200 kB", 80, 4 * time.Second, 5 * time.Second, 2200 * time.Millisecond},
	} {
		t.Run(c.name, func(t *testing.T) {
			synctest.Test(t, func(t *testing.T) {
				up := newLineUp(fastLine, 1<<20, longAck)
				m := startSlow(t, up, c.tiles, false)
				// the rates measured before the drop count for a while after it
				line := func(d time.Duration) int {
					if d < drop+15*time.Second {
						return fastLine
					}
					return 125_000
				}
				s := lookAt(t, up, time.Now(), drop+c.settled, end, line,
					map[time.Duration]func(){drop: func() { up.setRate(125_000) }}, 0)[0]
				if worst := up.pic(0).state().maxLag; worst > c.worst {
					t.Errorf("a frame arrived %v after its capture, want at most %v", worst, c.worst)
				}
				if s.lag > c.later {
					t.Errorf("%v after the drop a frame arrived %v after its capture, want at most %v", c.settled, s.lag, c.later)
				}
				wantKept(t, up, m, 0, "s_1")
				wantQuiet(t, up, 0)
			})
		})
	}
}

// A full picture of 1 MB on a slow line, then differences: its rate counts the whole time it was on the line, so the
// limit stays where it is and the picture gets as fresh as before.
func TestLargeFullPictureOnASlowLine(t *testing.T) {
	const fullTiles, end = 400, 120 * time.Second
	for _, l := range []struct {
		rate   int
		steady time.Duration // the full picture and what waited for it are over
	}{{125_000, 12 * time.Second}, {32_000, 50 * time.Second}} {
		for _, sockBuf := range []int{0, 1 << 20} {
			for _, tiles := range []int{40, 8} {
				t.Run(fmt.Sprintf("%d B/s, buffer %d, %d tiles", l.rate, sockBuf, tiles), func(t *testing.T) {
					synctest.Test(t, func(t *testing.T) {
						up := newLineUp(l.rate, sockBuf, shortAck)
						m, _ := slowManager(t, up, &frameLauncher{tiles: tiles, fullTiles: fullTiles, up: up})
						m.OnMessage(startMsg(t, "r1", "s_1", "ask"))
						if res := up.waitRes(t, "r1"); res["ok"] != true {
							t.Fatalf("start: %v", res)
						}
						m.OnMessage(streamMsg(t, "s_1", 0))
						start := time.Now()
						s := lookAt(t, up, start, l.steady, end, lineOf(l.rate), nil, 0)[0]
						frame := tiles * modelTileSize
						if lim := onLine(link.PipelineBytes+2*frame, l.rate) + 200*time.Millisecond; s.age > lim {
							t.Errorf("the viewer showed a picture %v old, want at most %v", s.age, lim)
						}
						if s.minLimit != link.PipelineBytes || s.maxLimit != link.PipelineBytes {
							t.Errorf("the limit went from %d to %d", s.minLimit, s.maxLimit)
						}
						for _, r := range up.lates() {
							if r.age > 0 && r.at.Sub(start) > l.steady+10*time.Second {
								t.Errorf("reported late at %v: %v", r.at.Sub(start), r)
							}
						}
						wantKept(t, up, m, 0, "s_1")
					})
				})
			}
		}
	}
}

// Acks that arrive together say nothing about a faster line.
func TestBunchedAcks(t *testing.T) {
	t.Run("fast", func(t *testing.T) {
		longRun{rate: fastLine, tiles: 28, ackDelay: shortAck, bunch: 300 * time.Millisecond}.
			check(t, wanted{fps: 10, age: 500 * time.Millisecond})
	})
	t.Run("slow", func(t *testing.T) {
		longRun{rate: 125_000, tiles: 8, ackDelay: shortAck, bunch: 500 * time.Millisecond}.
			check(t, wanted{age: 1200 * time.Millisecond, limit: link.PipelineBytes})
	})
}

// The relay holds every ack for 5 s and lets them go together: the frame rate is back at once.
func TestAcksHeldThenReleased(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		up := newLineUp(fastLine, 0, longAck)
		m := startSlow(t, up, 28, false)
		s := lookAt(t, up, time.Now(), 16*time.Second, 26*time.Second, lineOf(fastLine),
			map[time.Duration]func(){10 * time.Second: func() { up.stall(5 * time.Second) }}, 0)[0]
		if s.frames < 100 {
			t.Errorf("%d frames in 10 s, want at least 100", s.frames)
		}
		wantKept(t, up, m, 0, "s_1")
		if n := up.win.Stats(0).StallClears; n != 0 {
			t.Errorf("the window was cleared %d times", n)
		}
	})
}

// twoMoving is s_1 (stream 1) and s_2 (stream 2), both with frames of `tiles` tiles, on one line.
func twoMoving(t *testing.T, up *lineUp, tiles int) *Manager {
	t.Helper()
	m, _ := slowManager(t, up, &frameTL{parTL: newParTL(2), tiles: map[uint32]int{2: tiles, 3: tiles}})
	parStartOK(t, m, up.fakeUp, "s_1", 2, 1)
	parStartOK(t, m, up.fakeUp, "s_2", 3, 2)
	m.OnMessage(streamMsg(t, "s_1", 0))
	m.OnMessage(streamMsg(t, "s_2", 0))
	return m
}

func TestTwoSessionsWithMuchMotion(t *testing.T) {
	for _, sockBuf := range []int{0, 1 << 20} {
		t.Run(fmt.Sprintf("slow, buffer %d", sockBuf), func(t *testing.T) {
			synctest.Test(t, func(t *testing.T) {
				up := newLineUp(125_000, sockBuf, shortAck)
				m := twoMoving(t, up, 40)
				for i, s := range lookAt(t, up, time.Now(), 30*time.Second, 60*time.Second, lineOf(125_000), nil, 1, 2) {
					if s.frames < 15 || s.age > 4*time.Second {
						t.Errorf("stream %d: %d frames in 30 s and a picture %v old, want at least 15 and at most 4s", i+1, s.frames, s.age)
					}
					if s.minLimit != link.PipelineBytes || s.maxLimit != link.PipelineBytes {
						t.Errorf("stream %d: the limit went from %d to %d", i+1, s.minLimit, s.maxLimit)
					}
				}
				wantKept(t, up, m, 1, "s_1")
				wantKept(t, up, m, 2, "s_2")
				wantQuiet(t, up, 1, 2)
			})
		})
	}
	t.Run("fast", func(t *testing.T) {
		synctest.Test(t, func(t *testing.T) {
			up := newLineUp(fastLine, 0, longAck)
			m := twoMoving(t, up, 28)
			for i, s := range lookAt(t, up, time.Now(), 10*time.Second, 40*time.Second, lineOf(fastLine), nil, 1, 2) {
				if s.frames < 300 || s.age > 500*time.Millisecond {
					t.Errorf("stream %d: %d frames in 30 s and a picture %v old, want at least 300 and at most 500ms", i+1, s.frames, s.age)
				}
			}
			wantKept(t, up, m, 1, "s_1")
			wantKept(t, up, m, 2, "s_2")
			wantQuiet(t, up, 1, 2)
		})
	})
}
