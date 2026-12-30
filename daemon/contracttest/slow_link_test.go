// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package contracttest

import (
	"context"
	"encoding/base64"
	"encoding/binary"
	"encoding/json"
	"net"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/abt-nz/it-support/daemon/core/ipc"
	"github.com/abt-nz/it-support/daemon/core/link"
	"github.com/abt-nz/it-support/daemon/core/session"
	"github.com/gorilla/websocket"
)

// The real link and the real session manager on a connection that writes slowly, in real time. It shows that the model
// of core/session/slow_line_test.go behaves like the real link: the picture gets later and later (today's fault).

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
	captured  atomic.Int64 // capture time (unix ns) of the last complete frame that arrived

	wmu  sync.Mutex
	conn *websocket.Conn
}

func newPictureRelay(t *testing.T) *pictureRelay {
	r := &pictureRelay{connected: make(chan struct{}, 4), msgs: make(chan jm, 64)}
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
		if err != nil || !tile.EndOfFrame() {
			continue
		}
		r.captured.Store(int64(binary.BigEndian.Uint64(tile.JPEG[2:10])))
		if r.send(jm{"t": "screen_ack", "session_id": "s1", "seq": tile.Seq}) != nil {
			return
		}
	}
}

func (r *pictureRelay) lag(t *testing.T) time.Duration {
	t.Helper()
	at := r.captured.Load()
	if at == 0 {
		t.Fatal("no frame reached the relay")
	}
	return time.Since(time.Unix(0, at))
}

// capturePictures pushes 15 frames a second of 10 tiles of 2 kB, each tile with its capture time, until stop.
func capturePictures(h *fakeHelper, stop <-chan struct{}) {
	tick := time.NewTicker(time.Second / 15)
	defer tick.Stop()
	for {
		now := time.Now().UnixNano()
		for i := range 10 {
			jpeg := make([]byte, 2000)
			jpeg[0], jpeg[1] = 0xff, 0xd8
			binary.BigEndian.PutUint64(jpeg[2:10], uint64(now))
			flags := byte(link.TileFlagKeyframe)
			if i == 9 {
				flags |= link.TileFlagEndOfFrame
			}
			f := ipc.Frame{Kind: ipc.KindTile, Payload: link.EncodeTile(link.Tile{Flags: flags, W: 64, H: 64, ScreenW: 1920, ScreenH: 1080, JPEG: jpeg})}
			select {
			case h.in <- f:
			case <-stop:
				return
			}
		}
		select {
		case <-tick.C:
		case <-stop:
			return
		}
	}
}

func TestSlowRealLinkLags(t *testing.T) {
	// 300 kB/s of pictures into 60 kB/s
	const rate = 60_000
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
	launcher := &fakeLauncher{user: true, scripts: []helperScript{happy}}
	m := session.New(l, launcher, fastTimeouts(), t.Logf)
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
	if err := relay.send(jm{"t": "session_start", "id": "r1", "session_id": "s1", "mode": "ask", "kind": "manual",
		"operator": jm{"name": "Ivan Operator"}, "purpose": "fix printer", "consent_timeout_s": 1}); err != nil {
		t.Fatal(err)
	}
	for answered := false; !answered; {
		select {
		case msg := <-relay.msgs:
			if msg["t"] == "res" && msg["id"] == "r1" {
				if msg["ok"] != true {
					t.Fatalf("session_start: %v", msg)
				}
				answered = true
			}
		case <-time.After(5 * time.Second):
			t.Fatal("no answer to session_start")
		}
	}
	if err := relay.send(jm{"t": "screen_config", "session_id": "s1", "monitor": 0, "fps_max": 15, "quality": 60, "keyframe": true}); err != nil {
		t.Fatal(err)
	}
	h := launcher.helper(0)
	waitFor(t, 2*time.Second, "stream_start", func() bool { return len(h.got("stream_start")) > 0 })

	stop, captured := make(chan struct{}), make(chan struct{})
	go func() {
		defer close(captured)
		capturePictures(h, stop)
	}()
	defer func() {
		close(stop)
		<-captured
	}()

	time.Sleep(time.Second)
	early := relay.lag(t)
	time.Sleep(3 * time.Second)
	later := relay.lag(t)
	t.Logf("lag after 1 s %v, after 4 s %v", early, later)
	if later-early < time.Second {
		t.Errorf("the lag grew by %v from %v, want at least 1 s", later-early, early)
	}
	// the numbers the session logs: the link counted the writes and the acks under the session's stream, 0
	if st := l.ScreenStats(0); st.WrittenBytes == 0 || st.AckedBytes == 0 || st.Write <= 0 {
		t.Errorf("screen statistics of stream 0: %+v", st)
	}
}
