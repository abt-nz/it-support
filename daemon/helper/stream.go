// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package helper

import (
	"context"
	"errors"
	"image"
	"runtime"
	"sync/atomic"
	"time"
)

// Keyframe strips: a keyframe (no previous frame) is sent as full-width
// horizontal strips of this height instead of 64x64 tiles, ~10x fewer JPEG
// headers and encodes, and the first frame reaches the viewer sooner. The
// SCREEN_TILE header carries x,y,w,h per tile, so any rectangle is valid.
const keyframeStripH = 128

// maxEncodeWorkers bounds the parallel JPEG encoders of one frame.
const maxEncodeWorkers = 4

// streamParams is what a running stream can change in place (fps, quality).
type streamParams struct {
	interval time.Duration
	quality  int
}

// streamHandle is the running tile stream of this helper.
type streamHandle struct {
	monitor int
	params  atomic.Pointer[streamParams]
	changed chan struct{} // cap 1: params were replaced
}

func paramsFromMsg(msg StreamStartMsg) *streamParams {
	fps := msg.FPSMax
	if fps <= 0 {
		fps = 15
	}
	quality := msg.Quality
	if quality <= 0 {
		quality = 60
	}
	return &streamParams{interval: time.Second / time.Duration(fps), quality: quality}
}

// startStream begins (or restarts, replacing any running one) the tile
// stream for one monitor, per §A/§E `stream_start {monitor, fps_max,
// quality, keyframe?}`. It also becomes the "current monitor" input events are
// resolved against (see ResolveInputEvents's doc comment on that
// design choice).
//
// `keyframe:false` with a stream already running on the same monitor changes
// fps/quality in place: the loop keeps its previous frame, so no keyframe is
// sent. Absent or true restarts the stream, which begins with a keyframe.
func (r *runner) startStream(parent context.Context, msg StreamStartMsg) {
	params := paramsFromMsg(msg)
	if msg.Keyframe != nil && !*msg.Keyframe {
		r.streamMu.Lock()
		h := r.streamCur
		running := r.streamCancel != nil && h != nil && h.monitor == msg.Monitor
		r.streamMu.Unlock()
		if running {
			h.params.Store(params)
			select {
			case h.changed <- struct{}{}:
			default:
			}
			return
		}
	}
	r.stopStream()
	r.setCurrentMonitor(msg.Monitor)

	ctx, cancel := context.WithCancel(parent)
	h := &streamHandle{monitor: msg.Monitor, changed: make(chan struct{}, 1)}
	h.params.Store(params)
	r.streamMu.Lock()
	r.streamCancel = cancel
	r.streamCur = h
	r.streamMu.Unlock()

	go r.streamLoop(ctx, h)
}

func (r *runner) stopStream() {
	r.streamMu.Lock()
	cancel := r.streamCancel
	r.streamCancel = nil
	r.streamCur = nil
	r.streamMu.Unlock()
	if cancel != nil {
		cancel()
	}
}

func (r *runner) streamLoop(ctx context.Context, h *streamHandle) {
	monitor := h.monitor
	var prev *image.RGBA
	t := time.NewTicker(h.params.Load().interval)
	defer t.Stop()
	cursorT := time.NewTicker(200 * time.Millisecond)
	defer cursorT.Stop()

	frame := func() {
		cur, err := r.capture(monitor)
		if err == nil && cur.Bounds().Empty() {
			err = &ScreenError{Code: "monitors", Step: "empty"}
		}
		if err == nil {
			var tiles []image.Rectangle
			key := prev == nil || prev.Bounds() != cur.Bounds()
			if key {
				tiles = KeyframeStrips(cur.Bounds(), keyframeStripH)
			} else {
				tiles = DiffTiles(prev, cur, 64)
			}
			err = r.sendTiles(ctx, monitor, key, cur, tiles, h.params.Load().quality)
		}
		if ctx.Err() != nil || errors.Is(err, errDeskStopped) {
			return // a cancelled loop or the end of the run: not a failure to report
		}
		if err != nil {
			if r.screenFailed(err) {
				prev = nil // the next good frame is a keyframe: a picture arrives even if the screen has not changed
			}
			return // prev stays otherwise: an unsent frame is not the base of the next
		}
		r.screenFail.ok()
		prev = cur
	}

	frame() // the first frame goes out at once, not after one interval
	for {
		select {
		case <-ctx.Done():
			return
		case <-h.changed:
			t.Reset(h.params.Load().interval)
		case <-cursorT.C:
			var x, y int
			var err error
			if !r.deskDo(func() { x, y, err = r.backend.CursorPos() }) {
				err = errDeskStopped
			}
			if err == nil {
				// CursorPos is virtual-desktop; tiles are monitor-local.
				if lx, ly, ok := CursorToMonitorLocal(r.monitorsSnapshot(), monitor, x, y); ok {
					_ = r.conn.WriteJSON(CursorMsg{T: "cursor", SessionID: r.sessionID, X: lx, Y: ly})
				}
			}
		case <-t.C:
			frame()
		}
	}
}

type encodedTile struct {
	rect image.Rectangle
	jpeg []byte
	err  error
}

// sendTiles JPEG-encodes the tiles of one frame on a bounded worker pool and
// sends them in the order of `tiles` (results are awaited in order, so the
// wire order and the seq numbers do not depend on which encode finishes first).
// The last tile that encoded successfully carries the end-of-frame flag. The error is encode/jpeg when there were
// tiles and none could be encoded; a frame with some bad tiles, or a cancelled ctx, is no error.
func (r *runner) sendTiles(ctx context.Context, monitor int, keyframe bool, cur *image.RGBA, tiles []image.Rectangle, quality int) error {
	if len(tiles) == 0 {
		return nil
	}
	b := cur.Bounds()
	results := make([]chan encodedTile, len(tiles))
	for i := range results {
		results[i] = make(chan encodedTile, 1) // buffered: a worker never blocks, even if the sender gave up
	}
	jobs := make(chan int, len(tiles))
	for i := range tiles {
		jobs <- i
	}
	close(jobs)
	workers := min(maxEncodeWorkers, runtime.NumCPU(), len(tiles))
	for w := 0; w < max(workers, 1); w++ {
		go func() {
			for i := range jobs {
				if ctx.Err() != nil {
					results[i] <- encodedTile{rect: tiles[i], err: ctx.Err()}
					continue
				}
				data, err := EncodeTileJPEG(cur, tiles[i], quality)
				results[i] <- encodedTile{rect: tiles[i], jpeg: data, err: err}
			}
		}()
	}

	var held *encodedTile // sent once the next good tile shows up, or with EOF at the end
	emit := func(t *encodedTile, eof bool) {
		var flags uint8
		if keyframe {
			flags |= TileFlagKeyframe
		}
		if eof {
			flags |= TileFlagEndOfFrame
		}
		h := ScreenTileHeader{
			Flags:   flags,
			Monitor: uint8(monitor),
			Seq:     r.nextSeq(),
			X:       uint16(t.rect.Min.X),
			Y:       uint16(t.rect.Min.Y),
			W:       uint16(t.rect.Dx()),
			H:       uint16(t.rect.Dy()),
			ScreenW: uint16(b.Dx()),
			ScreenH: uint16(b.Dy()),
		}
		_ = r.conn.WriteBinary(EncodeScreenTile(h, t.jpeg))
	}
	for i := range tiles {
		var res encodedTile
		select {
		case res = <-results[i]:
		case <-ctx.Done():
			return nil
		}
		if res.err != nil {
			continue
		}
		if held != nil {
			emit(held, false)
		}
		held = &res
	}
	if held != nil {
		emit(held, true)
		return nil
	}
	if ctx.Err() != nil {
		return nil // the encoders gave up, they did not fail
	}
	return &ScreenError{Code: "encode", Step: "jpeg"}
}

func (r *runner) nextSeq() uint32 {
	return atomic.AddUint32(&r.seq, 1)
}
