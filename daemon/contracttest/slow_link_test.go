// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package contracttest

import (
	"context"
	"encoding/base64"
	"encoding/binary"
	"encoding/json"
	"fmt"
	"net"
	"net/http"
	"net/http/httptest"
	"slices"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/abt-nz/it-support/daemon/core/ipc"
	"github.com/abt-nz/it-support/daemon/core/link"
	"github.com/abt-nz/it-support/daemon/core/session"
	"github.com/abt-nz/it-support/daemon/core/winusers"
	"github.com/gorilla/websocket"
)

// The real link and the real session manager on a connection that writes slowly, in real time, with two sessions at once:
// the picture of each stays fresh and whole, and the frames go out in the order of their seqs.

// throttledConn writes at `rate` bytes per second.
type throttledConn struct {
	net.Conn
	rate int
}

func (c throttledConn) Write(b []byte) (int, error) {
	time.Sleep(time.Duration(len(b)) * time.Second / time.Duration(c.rate))
	return c.Conn.Write(b)
}

// pictureRelay is as much of the relay as this needs: enroll, the handshake and a screen_ack for every frame.
type pictureRelay struct {
	srv       *httptest.Server
	connected chan struct{}
	msgs      chan jm

	wmu  sync.Mutex
	conn *websocket.Conn

	mu       sync.Mutex
	lastSeq  uint32
	tiles    int
	streams  map[byte]*relayStream
	problems []string // seqs out of order, frames that are not whole
}

// relayStream is what arrived of one stream.
type relayStream struct {
	captured int64 // capture time (unix ns) of the last complete frame
	number   uint32
	frames   int
	open     int // tiles of the frame that is arriving
}

const tilesPerFrame = 10

func newPictureRelay(t *testing.T) *pictureRelay {
	r := &pictureRelay{connected: make(chan struct{}, 4), msgs: make(chan jm, 64), streams: map[byte]*relayStream{}}
	mux := http.NewServeMux()
	mux.HandleFunc("/support/enroll", func(w http.ResponseWriter, _ *http.Request) {
		_ = json.NewEncoder(w).Encode(jm{"pc_id": "pc_" + strings.Repeat("b", 26), "project_num": "1901",
			"ws_url": "ws" + strings.TrimPrefix(r.srv.URL, "http") + "/support/tunnel", "heartbeat_s": 20})
	})
	mux.HandleFunc("/support/tunnel", r.tunnel)
	r.srv = httptest.NewServer(mux)
	t.Cleanup(r.srv.Close)
	return r
}

func (r *pictureRelay) send(v any) error {
	r.wmu.Lock()
	defer r.wmu.Unlock()
	return r.conn.WriteJSON(v)
}

func (r *pictureRelay) tunnel(w http.ResponseWriter, req *http.Request) {
	up := websocket.Upgrader{}
	c, err := up.Upgrade(w, req, nil)
	if err != nil {
		return
	}
	defer c.Close()
	var hello, proof jm
	if c.ReadJSON(&hello) != nil {
		return
	}
	if c.WriteJSON(jm{"t": "challenge", "nonce": base64.StdEncoding.EncodeToString(make([]byte, 32))}) != nil || c.ReadJSON(&proof) != nil {
		return
	}
	if c.WriteJSON(jm{"t": "welcome", "server_time": float64(time.Now().Unix()), "heartbeat_s": 20, "update": nil}) != nil {
		return
	}
	r.wmu.Lock()
	r.conn = c
	r.wmu.Unlock()
	r.connected <- struct{}{}
	for {
		kind, b, err := c.ReadMessage()
		if err != nil {
			return
		}
		if kind != websocket.BinaryMessage {
			var m jm
			if json.Unmarshal(b, &m) == nil {
				select {
				case r.msgs <- m:
				default:
				}
			}
			continue
		}
		tile, err := link.DecodeTile(b)
		if err != nil {
			continue
		}
		r.take(tile)
		if !tile.EndOfFrame() {
			continue
		}
		if r.send(jm{"t": "screen_ack", "session_id": fmt.Sprintf("s%d", tile.Stream), "seq": tile.Seq}) != nil {
			return
		}
	}
}

// take notes one tile: its place in the order of the seqs, and with the end of a frame whether the picture is whole.
func (r *pictureRelay) take(tile link.Tile) {
	r.mu.Lock()
	defer r.mu.Unlock()
	if r.tiles > 0 && int32(tile.Seq-r.lastSeq) <= 0 {
		r.problems = append(r.problems, fmt.Sprintf("seq %d after %d", tile.Seq, r.lastSeq))
	}
	r.tiles, r.lastSeq = r.tiles+1, tile.Seq
	st := r.streams[tile.Stream]
	if st == nil {
		st = &relayStream{}
		r.streams[tile.Stream] = st
	}
	st.open++
	if !tile.EndOfFrame() {
		return
	}
	number := binary.BigEndian.Uint32(tile.JPEG[10:14])
	if st.open != tilesPerFrame {
		r.problems = append(r.problems, fmt.Sprintf("stream %d: frame %d of %d tiles", tile.Stream, number, st.open))
	}
	if !tile.Keyframe() && number != st.number+1 {
		r.problems = append(r.problems, fmt.Sprintf("stream %d: the difference %d after frame %d", tile.Stream, number, st.number))
	}
	st.captured, st.number = int64(binary.BigEndian.Uint64(tile.JPEG[2:10])), number
	st.frames, st.open = st.frames+1, 0
}

// picture is the age of what the relay has of a stream, and the number of complete frames of it.
func (r *pictureRelay) picture(stream byte) (lag time.Duration, frames int) {
	r.mu.Lock()
	defer r.mu.Unlock()
	st := r.streams[stream]
	if st == nil || st.frames == 0 {
		return 0, 0
	}
	return time.Since(time.Unix(0, st.captured)), st.frames
}

func (r *pictureRelay) found() []string {
	r.mu.Lock()
	defer r.mu.Unlock()
	return slices.Clone(r.problems)
}

func (r *pictureRelay) accepted(t *testing.T, id string) {
	t.Helper()
	for {
		select {
		case msg := <-r.msgs:
			if msg["t"] == "res" && msg["id"] == id {
				if msg["ok"] != true {
					t.Fatalf("session_start: %v", msg)
				}
				return
			}
		case <-time.After(5 * time.Second):
			t.Fatal("no answer to session_start")
		}
	}
}

// fullStarts is how many stream_start messages that ask for a full picture the helper got.
func fullStarts(h *fakeHelper) (n int) {
	for _, m := range h.got("stream_start") {
		if m["keyframe"] != false {
			n++
		}
	}
	return n
}

// leftThePC: the service has told the helper that the frame ending in seq is gone.
func leftThePC(h *fakeHelper, seq uint32) bool {
	return slices.ContainsFunc(h.got("frame_left"), func(m jm) bool {
		left, _ := m["seq"].(float64)
		return uint32(left) >= seq
	})
}

// capturePictures is a helper that captures 15 times a second, tilesPerFrame tiles of 2 kB, each with the capture time
// and the number of the frame: a full picture after each stream_start that asks for one, then differences. A paced one
// waits for frame_left before the next difference; the other runs free, as a helper of an older version does.
func capturePictures(h *fakeHelper, paced bool, stop <-chan struct{}) {
	tick := time.NewTicker(time.Second / 15)
	defer tick.Stop()
	var seq, number, awaited uint32
	served := 0
	for {
		select {
		case <-tick.C:
		case <-stop:
			return
		}
		asked := fullStarts(h)
		full := asked != served
		if asked == 0 || (paced && !full && !leftThePC(h, awaited)) {
			continue
		}
		served = asked
		number++
		now := time.Now().UnixNano()
		for i := range tilesPerFrame {
			seq++
			jpeg := make([]byte, 2000)
			jpeg[0], jpeg[1] = 0xff, 0xd8
			binary.BigEndian.PutUint64(jpeg[2:10], uint64(now))
			binary.BigEndian.PutUint32(jpeg[10:14], number)
			var flags byte
			if full {
				flags = link.TileFlagKeyframe
			}
			if i == tilesPerFrame-1 {
				flags |= link.TileFlagEndOfFrame
			}
			f := ipc.Frame{Kind: ipc.KindTile, Payload: link.EncodeTile(link.Tile{Flags: flags, Seq: seq, Y: uint16(i * 64),
				W: 64, H: 64, ScreenW: 1920, ScreenH: 1080, JPEG: jpeg})}
			select {
			case h.in <- f:
			case <-stop:
				return
			}
		}
		awaited = seq
	}
}

func TestSlowRealLinkStaysFresh(t *testing.T) {
	// each helper captures up to 300 kB/s of pictures, the line takes 60 kB/s for both; with a wait of 1 s instead of
	// 3 s a picture that only queues up is told apart within a few seconds
	const rate = 60_000
	const limit = 3 * time.Second // the wait, a full picture of both sessions on the line, and slack for a busy runner
	relay := newPictureRelay(t)
	var slowDials atomic.Int32
	l, err := link.New(link.Config{
		StateDir:   t.TempDir(),
		EnrollURL:  relay.srv.URL + "/support",
		InstallKey: func() string { return "sample-install-key-1" },
		Version:    "261101-test",
		Hello: func() link.HelloInfo {
			return link.HelloInfo{Hostname: "PC-1", OS: link.OSInfo{Name: "Windows 11", Build: "22631"}}
		},
		Dialer: &websocket.Dialer{HandshakeTimeout: 10 * time.Second, NetDialContext: func(ctx context.Context, network, addr string) (net.Conn, error) {
			c, err := (&net.Dialer{}).DialContext(ctx, network, addr)
			if err != nil {
				return nil, err
			}
			slowDials.Add(1)
			return throttledConn{Conn: c, rate: rate}, nil
		}},
		MinBackoff: 10 * time.Millisecond,
		MaxBackoff: 50 * time.Millisecond,
	})
	if err != nil {
		t.Fatal(err)
	}
	launcher := &targetLauncher{fakeLauncher: &fakeLauncher{user: true, scripts: []helperScript{happy}}, defWin: 9, defOK: true,
		users: []winusers.User{
			{WinSession: 9, SID: csid + "1001", Login: `EXAMPLE\aaron`, State: "active", Console: true},
			{WinSession: 18, SID: csid + "1002", Login: `EXAMPLE\alice`, State: "active"},
		}}
	timeouts := fastTimeouts()
	timeouts.FrameMaxWait = time.Second
	m := session.New(l, launcher, timeouts, t.Logf)
	t.Cleanup(m.Close)
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan error, 1)
	go func() { done <- l.Run(ctx, m) }()
	t.Cleanup(func() {
		cancel()
		select {
		case <-done:
		case <-time.After(5 * time.Second):
			t.Error("Run did not stop")
		}
	})

	select {
	case <-relay.connected:
	case <-time.After(5 * time.Second):
		t.Fatal("no tunnel connection")
	}
	if slowDials.Load() == 0 {
		t.Fatal("the link did not dial through the throttled connection")
	}
	for n, start := range []struct {
		id, sid, tail string
		win           int
	}{{"r1", "s1", "1001", 9}, {"r2", "s2", "1002", 18}} {
		if err := relay.send(jm{"t": "session_start", "id": start.id, "session_id": start.sid, "mode": "ask", "kind": "manual",
			"operator": jm{"name": "Ivan Operator"}, "purpose": "fix printer", "consent_timeout_s": 1,
			"target": target(start.tail, start.win), "stream": n + 1}); err != nil {
			t.Fatal(err)
		}
		relay.accepted(t, start.id)
	}
	helpers := []*fakeHelper{launcher.helper(0), launcher.helper(1)}
	for i, h := range helpers {
		if err := relay.send(jm{"t": "screen_config", "session_id": fmt.Sprintf("s%d", i+1), "monitor": 0, "fps_max": 15,
			"quality": 60, "keyframe": true}); err != nil {
			t.Fatal(err)
		}
		waitFor(t, 2*time.Second, "stream_start", func() bool { return len(h.got("stream_start")) > 0 })
		if got := h.got("stream_start")[0]; got["paced"] != true {
			t.Errorf("stream_start without paced: %v", got)
		}
	}

	stop := make(chan struct{})
	var capturing sync.WaitGroup
	capturing.Go(func() { capturePictures(helpers[0], true, stop) })
	capturing.Go(func() { capturePictures(helpers[1], false, stop) })
	defer func() {
		close(stop)
		capturing.Wait()
	}()

	waitFor(t, 4*time.Second, "a frame of each stream", func() bool {
		_, one := relay.picture(1)
		_, two := relay.picture(2)
		return one > 0 && two > 0
	})
	var worst [2]time.Duration
	for end := time.Now().Add(5 * time.Second); time.Now().Before(end); time.Sleep(50 * time.Millisecond) {
		for i := range worst {
			lag, _ := relay.picture(byte(i + 1))
			worst[i] = max(worst[i], lag)
		}
	}
	for i, lag := range worst {
		_, frames := relay.picture(byte(i + 1))
		t.Logf("stream %d: %d frames, largest lag %v", i+1, frames, lag)
		if lag > limit {
			t.Errorf("stream %d: the picture was %v old, want at most %v", i+1, lag, limit)
		}
		if frames < 4 {
			t.Errorf("stream %d: %d frames in five seconds", i+1, frames)
		}
		// the numbers the session logs: the link counted the writes and the acks under the session's stream
		if st := l.ScreenStats(byte(i + 1)); st.WrittenBytes == 0 || st.AckedBytes == 0 || st.Write <= 0 {
			t.Errorf("screen statistics of stream %d: %+v", i+1, st)
		}
	}
	if problems := relay.found(); len(problems) > 0 {
		t.Errorf("%d problems at the relay, the first: %v", len(problems), problems[:min(5, len(problems))])
	}
	if len(helpers[0].got("frame_left")) == 0 {
		t.Error("the paced helper was told of no frame that left")
	}
}
