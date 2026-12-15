// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package ops

import (
	"sync"
	"unicode/utf8"
)

// headTail keeps the first headMax bytes of a stream and the last tailMax bytes (a ring) of the rest; the middle
// is dropped. Offsets are absolute byte offsets in the whole stream, so a reader can page through it and learn
// when it fell into the dropped middle. With tailMax 0 it is a plain "first N bytes" cap (the sync exec path).
// It is locked: a pipe held open by a background program may still write after the job has been read.
type headTail struct {
	mu      sync.Mutex
	headMax int
	tailMax int
	head    []byte
	ring    []byte // allocated on first overflow, len tailMax
	ringN   int64  // bytes ever written into the ring
	total   int64  // bytes ever written
}

func newHeadTail(headMax, tailMax int) *headTail {
	return &headTail{headMax: headMax, tailMax: tailMax}
}

func (w *headTail) Write(p []byte) (int, error) {
	w.mu.Lock()
	defer w.mu.Unlock()
	n := len(p)
	w.total += int64(n)
	if room := w.headMax - len(w.head); room > 0 {
		c := room
		if c > len(p) {
			c = len(p)
		}
		w.head = append(w.head, p[:c]...)
		p = p[c:]
	}
	if len(p) == 0 || w.tailMax <= 0 {
		return n, nil
	}
	if w.ring == nil {
		w.ring = make([]byte, w.tailMax)
	}
	if len(p) > w.tailMax { // only the last tailMax bytes can survive
		w.ringN += int64(len(p) - w.tailMax)
		p = p[len(p)-w.tailMax:]
	}
	pos := int(w.ringN % int64(w.tailMax))
	c := copy(w.ring[pos:], p)
	copy(w.ring, p[c:])
	w.ringN += int64(len(p))
	return n, nil
}

// stats returns the bytes written so far and whether any were dropped.
func (w *headTail) stats() (total int64, dropped bool) {
	w.mu.Lock()
	defer w.mu.Unlock()
	return w.total, w.dropped()
}

// dropped: some byte of the stream is no longer held (caller holds mu).
func (w *headTail) dropped() bool {
	if w.tailMax <= 0 {
		return w.total > int64(w.headMax)
	}
	return w.ringN > int64(w.tailMax)
}

// String is the held head (the whole stream when it was never dropped and tailMax is 0). Used by the sync path.
func (w *headTail) String() string {
	w.mu.Lock()
	defer w.mu.Unlock()
	return string(w.head)
}

// OutputRead is one page of a job's output (§A job_output).
type OutputRead struct {
	Data       string
	Offset     int64 // where Data starts (>= the requested offset when the read fell into the dropped middle or a rune)
	NextOffset int64
	Total      int64
	Gap        bool // bytes between the requested offset and Offset were dropped
}

// read returns up to max bytes at offset. A read inside the dropped middle returns the start of the tail with
// Gap set. Data starts and ends on UTF-8 boundaries (a cut rune is left for the next page) unless that would
// return nothing.
func (w *headTail) read(offset int64, max int) OutputRead {
	w.mu.Lock()
	defer w.mu.Unlock()
	if offset < 0 {
		offset = 0
	}
	if max <= 0 {
		max = 1
	}
	res := OutputRead{Offset: offset, NextOffset: offset, Total: w.total}
	if offset >= w.total {
		res.Offset, res.NextOffset = w.total, w.total
		return res
	}
	var data []byte
	headLen := int64(len(w.head))
	switch {
	case offset < headLen:
		end := offset + int64(max)
		if end > headLen {
			end = headLen
		}
		data = w.head[offset:end]
	default:
		// the tail covers [tailLo, total); the dropped middle is [headLen, tailLo)
		tailLo := w.total - int64(w.ringHeld())
		if offset < tailLo {
			res.Gap = true
			offset = tailLo
		}
		n := int64(max)
		if n > w.total-offset {
			n = w.total - offset
		}
		data = w.ringBytes(offset-tailLo, int(n))
	}
	start := 0
	// Start on a rune boundary: a gap lands at an arbitrary tail byte.
	if offset > 0 {
		for start < len(data) && start < 3 && !utf8.RuneStart(data[start]) {
			start++
		}
	}
	data = data[start:]
	end := offset + int64(start) + int64(len(data))
	if end < w.total { // more follows: do not end inside a rune
		if cut := cutUTF8(data); cut > 0 {
			data = data[:cut]
		}
	}
	res.Offset = offset + int64(start)
	res.Data = string(data)
	res.NextOffset = res.Offset + int64(len(data))
	return res
}

// ringHeld is how many bytes the ring holds (caller holds mu).
func (w *headTail) ringHeld() int {
	if w.ringN > int64(w.tailMax) {
		return w.tailMax
	}
	return int(w.ringN)
}

// ringBytes copies n bytes starting rel bytes after tailLo out of the ring (caller holds mu).
func (w *headTail) ringBytes(rel int64, n int) []byte {
	if n <= 0 {
		return nil
	}
	// absolute ring index of byte k (k counted from the first byte ever written into the ring) is k % tailMax;
	// tailLo corresponds to ring byte ringN - ringHeld.
	first := w.ringN - int64(w.ringHeld()) + rel
	out := make([]byte, 0, n)
	pos := int(first % int64(w.tailMax))
	c := w.tailMax - pos
	if c > n {
		c = n
	}
	out = append(out, w.ring[pos:pos+c]...)
	if n > c {
		out = append(out, w.ring[:n-c]...)
	}
	return out
}

// cutUTF8 returns the length of b without a trailing incomplete rune.
func cutUTF8(b []byte) int {
	for i := len(b) - 1; i >= 0 && i >= len(b)-3; i-- {
		if utf8.RuneStart(b[i]) {
			if !utf8.FullRune(b[i:]) {
				return i
			}
			return len(b)
		}
	}
	return len(b)
}
