// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build !windows

// Package contract_test checks the helper against PROTOCOL.md
// (§B frames, §E pipe protocol) using exported APIs only.
package contract_test

import (
	"bytes"
	"context"
	"encoding/binary"
	"encoding/json"
	"image"
	"image/color"
	"image/jpeg"
	"net"
	"os"
	"path/filepath"
	"testing"
	"time"

	"github.com/abt-nz/it-support/daemon/helper"

	"github.com/abt-nz/it-support/daemon/brand"
)

// ---- §E framing ----

func TestJSONFrameRoundTripAndWireLayout(t *testing.T) {
	var buf bytes.Buffer
	if err := helper.WriteJSON(&buf, map[string]any{"t": "abort"}); err != nil {
		t.Fatal(err)
	}
	raw := buf.Bytes()
	n := binary.BigEndian.Uint32(raw[:4])
	if int(n) != len(raw)-4 {
		t.Fatalf("u32 len %d != payload %d", n, len(raw)-4)
	}
	if raw[4] != 0x00 {
		t.Fatalf("payload byte0 = %#x, want 0x00", raw[4])
	}
	kind, payload, err := helper.ReadFrame(bytes.NewReader(raw))
	if err != nil {
		t.Fatal(err)
	}
	if kind != 0x00 {
		t.Fatalf("kind %#x", kind)
	}
	var m map[string]any
	if err := json.Unmarshal(payload, &m); err != nil || m["t"] != "abort" {
		t.Fatalf("payload %q err %v", payload, err)
	}
}

func TestBinaryFrameClassification(t *testing.T) {
	tile := helper.EncodeScreenTile(helper.ScreenTileHeader{Seq: 1, W: 2, H: 2, ScreenW: 2, ScreenH: 2}, []byte{1, 2, 3})
	chunk, err := helper.EncodeChunk(helper.ChunkHeader{Flags: helper.ChunkFlagLast}, []byte{9})
	if err != nil {
		t.Fatal(err)
	}
	var buf bytes.Buffer
	if err := helper.WriteBinary(&buf, tile); err != nil {
		t.Fatal(err)
	}
	if err := helper.WriteBinary(&buf, chunk); err != nil {
		t.Fatal(err)
	}
	k, p, err := helper.ReadFrame(&buf)
	if err != nil || k != 0x01 || !bytes.Equal(p, tile) {
		t.Fatalf("tile: kind %#x err %v", k, err)
	}
	k, p, err = helper.ReadFrame(&buf)
	if err != nil || k != 0x02 || !bytes.Equal(p, chunk) {
		t.Fatalf("chunk: kind %#x err %v", k, err)
	}
}

// ---- §B ----

func TestScreenTileHeaderLayout(t *testing.T) {
	h := helper.ScreenTileHeader{
		Flags: helper.TileFlagKeyframe | helper.TileFlagEndOfFrame, Monitor: 2, Seq: 0x01020304,
		X: 0x0A0B, Y: 0x0C0D, W: 64, H: 56, ScreenW: 1920, ScreenH: 1080,
	}
	f := helper.EncodeScreenTile(h, []byte("JPG"))
	if len(f) != 20+3 {
		t.Fatalf("len %d", len(f))
	}
	want := []byte{0x01, 0x03, 2, 0, 1, 2, 3, 4, 0x0A, 0x0B, 0x0C, 0x0D, 0, 64, 0, 56, 0x07, 0x80, 0x04, 0x38}
	if !bytes.Equal(f[:20], want) {
		t.Fatalf("header % x\nwant   % x", f[:20], want)
	}
	if string(f[20:]) != "JPG" {
		t.Fatal("payload")
	}
	got, pl, err := helper.DecodeScreenTile(f)
	if err != nil || got != h || string(pl) != "JPG" {
		t.Fatalf("decode %+v %q %v", got, pl, err)
	}
}

func TestChunkHeaderLayout(t *testing.T) {
	var id [16]byte
	for i := range id {
		id[i] = byte(0xA0 + i)
	}
	h := helper.ChunkHeader{Flags: helper.ChunkFlagLast, TransferID: id, Offset: 0x0102030405060708}
	f, err := helper.EncodeChunk(h, []byte("xyz"))
	if err != nil {
		t.Fatal(err)
	}
	if len(f) != 28+3 || f[0] != 0x02 || f[1] != 1 || f[2] != 0 || f[3] != 0 {
		t.Fatalf("hdr % x", f[:4])
	}
	if !bytes.Equal(f[4:20], id[:]) {
		t.Fatal("transfer id")
	}
	if binary.BigEndian.Uint64(f[20:28]) != 0x0102030405060708 {
		t.Fatal("offset")
	}
	got, pl, err := helper.DecodeChunk(f)
	if err != nil || got != h || string(pl) != "xyz" {
		t.Fatalf("decode %+v %v", got, err)
	}
}

func TestChunkPayloadLimit(t *testing.T) {
	if helper.ChunkMaxPayload != 262144 {
		t.Fatal("max payload")
	}
	if _, err := helper.EncodeChunk(helper.ChunkHeader{}, make([]byte, 262144)); err != nil {
		t.Fatalf("exact max must be accepted: %v", err)
	}
	if _, err := helper.EncodeChunk(helper.ChunkHeader{}, make([]byte, 262145)); err == nil {
		t.Fatal("over max must be rejected")
	}
}

func TestDecodeRejectsTruncatedAndWrongType(t *testing.T) {
	if _, _, err := helper.DecodeScreenTile([]byte{1, 0, 0}); err == nil {
		t.Fatal("short tile")
	}
	if _, _, err := helper.DecodeChunk([]byte{2, 0, 0}); err == nil {
		t.Fatal("short chunk")
	}
	c, _ := helper.EncodeChunk(helper.ChunkHeader{}, nil)
	if _, _, err := helper.DecodeScreenTile(c); err == nil {
		t.Fatal("chunk decoded as tile")
	}
}

// ---- tile diff / jpeg ----

func TestDiffTilesGeometry(t *testing.T) {
	a := image.NewRGBA(image.Rect(0, 0, 1920, 1080))
	all := helper.DiffTiles(nil, a, 64)
	if len(all) != 30*17 {
		t.Fatalf("nil prev: %d tiles, want %d", len(all), 30*17)
	}
	last := all[len(all)-1]
	if last.Max.X != 1920 || last.Max.Y != 1080 || last.Dy() != 56 {
		t.Fatalf("last tile not clipped: %v", last)
	}
	b := image.NewRGBA(a.Bounds())
	if d := helper.DiffTiles(a, b, 64); len(d) != 0 {
		t.Fatalf("identical: %d", len(d))
	}
	b.SetRGBA(70, 130, color.RGBA{255, 0, 0, 255})
	d := helper.DiffTiles(a, b, 64)
	if len(d) != 1 || d[0] != image.Rect(64, 128, 128, 192) {
		t.Fatalf("one pixel: %v", d)
	}
	b.SetRGBA(1919, 1079, color.RGBA{1, 2, 3, 255})
	if d := helper.DiffTiles(a, b, 64); len(d) != 2 {
		t.Fatalf("two changes: %v", d)
	}
}

func TestEncodeTileJPEG(t *testing.T) {
	img := image.NewRGBA(image.Rect(0, 0, 200, 100))
	for x := 0; x < 200; x++ {
		for y := 0; y < 100; y++ {
			img.SetRGBA(x, y, color.RGBA{uint8(x), uint8(y), 7, 255})
		}
	}
	data, err := helper.EncodeTileJPEG(img, image.Rect(64, 64, 128, 100), 60)
	if err != nil {
		t.Fatal(err)
	}
	im, err := jpeg.Decode(bytes.NewReader(data))
	if err != nil {
		t.Fatal(err)
	}
	if b := im.Bounds(); b.Dx() != 64 || b.Dy() != 36 {
		t.Fatalf("cropped size %v", b)
	}
}

// ---- keymap / coordinates ----

func TestCodeToVK(t *testing.T) {
	cases := map[string]uint16{
		"KeyA": 0x41, "KeyZ": 0x5A, "Digit0": 0x30, "Digit9": 0x39, "Enter": 0x0D, "Escape": 0x1B,
		"Space": 0x20, "Backspace": 0x08, "Tab": 0x09, "ArrowLeft": 0x25, "ArrowUp": 0x26,
		"ArrowRight": 0x27, "ArrowDown": 0x28, "F1": 0x70, "F12": 0x7B, "Delete": 0x2E,
		"ShiftLeft": 0xA0, "ControlLeft": 0xA2, "AltLeft": 0xA4, "MetaLeft": 0x5B,
	}
	for code, want := range cases {
		got, ok := helper.CodeToVK(code)
		if !ok || got != want {
			t.Errorf("%s = %#x ok=%v, want %#x", code, got, ok, want)
		}
	}
	if _, ok := helper.CodeToVK("NoSuchKey"); ok {
		t.Error("unknown code must report ok=false")
	}
}

func TestNormalizeSingleMonitor(t *testing.T) {
	m := []helper.Monitor{{I: 0, X: 0, Y: 0, W: 1920, H: 1080, Primary: true}}
	x, y, err := helper.NormalizeToVirtualDesktop(m, 0, 0, 0)
	if err != nil || x != 0 || y != 0 {
		t.Fatalf("origin %d,%d %v", x, y, err)
	}
	x, y, err = helper.NormalizeToVirtualDesktop(m, 0, 1919, 1079)
	// last pixel maps to within one pixel step of the far edge (65535/1920 ~ 34)
	if err != nil || x < 65535-70 || y < 65535-70 {
		t.Fatalf("far corner %d,%d %v (want ~65535)", x, y, err)
	}
	x, _, _ = helper.NormalizeToVirtualDesktop(m, 0, 960, 0)
	if x < 32000 || x > 33500 {
		t.Fatalf("middle %d", x)
	}
}

func TestNormalizeMultiMonitorNegativeOffset(t *testing.T) {
	// secondary monitor left of primary: virtual desktop spans x -1920..1919
	m := []helper.Monitor{
		{I: 0, X: 0, Y: 0, W: 1920, H: 1080, Primary: true},
		{I: 1, X: -1920, Y: 0, W: 1920, H: 1080},
	}
	x, _, err := helper.NormalizeToVirtualDesktop(m, 1, 0, 0)
	if err != nil || x != 0 {
		t.Fatalf("left edge of secondary: %d %v", x, err)
	}
	x, _, _ = helper.NormalizeToVirtualDesktop(m, 0, 0, 0)
	if x < 32000 || x > 33500 {
		t.Fatalf("primary origin should be mid of virtual desktop, got %d", x)
	}
	x, _, _ = helper.NormalizeToVirtualDesktop(m, 0, 1919, 0)
	if x < 65535-70 {
		t.Fatalf("right edge %d", x)
	}
	if _, _, err := helper.NormalizeToVirtualDesktop(m, 5, 0, 0); err == nil {
		t.Fatal("unknown monitor index must error")
	}
}

func TestResolveInputEventsSkipsBadOnes(t *testing.T) {
	m := []helper.Monitor{{I: 0, W: 100, H: 100, Primary: true}}
	out, err := helper.ResolveInputEvents(m, 0, []helper.InputEvent{
		{K: "move", X: 99, Y: 99},
		{K: "key", Code: "NoSuchKey", Down: true},
		{K: "bogus"},
		{K: "key", Code: "KeyA", Down: true},
		{K: "down", B: "left"},
		{K: "text", S: "hi"},
	})
	if err != nil {
		t.Fatal(err)
	}
	if len(out) != 4 {
		t.Fatalf("got %d events: %+v", len(out), out)
	}
	if out[0].Kind != "move" || out[0].AbsX < 65535-1000 || out[0].AbsY < 65535-1000 {
		t.Fatalf("move %+v", out[0])
	}
	if out[1].Kind != "key" || out[1].VK != 0x41 || !out[1].KeyDown {
		t.Fatalf("key %+v", out[1])
	}
}

// ---- consent countdown ----

func TestConsentTimeoutIsDeny(t *testing.T) {
	c := helper.NewConsentCountdown()
	start := time.Now()
	if r := c.Wait(context.Background(), 80*time.Millisecond); r != helper.ConsentTimeout {
		t.Fatalf("got %q", r)
	}
	if time.Since(start) < 70*time.Millisecond {
		t.Fatal("returned early")
	}
	if helper.ConsentTimeout != "timeout" || helper.ConsentGranted != "granted" || helper.ConsentDenied != "denied" {
		t.Fatal("result strings")
	}
	c.Grant() // no-op after resolution
}

func TestConsentGrantDeny(t *testing.T) {
	c := helper.NewConsentCountdown()
	go func() { time.Sleep(20 * time.Millisecond); c.Grant() }()
	if r := c.Wait(context.Background(), 5*time.Second); r != helper.ConsentGranted {
		t.Fatalf("got %q", r)
	}
	c = helper.NewConsentCountdown()
	go func() { time.Sleep(20 * time.Millisecond); c.Deny() }()
	if r := c.Wait(context.Background(), 5*time.Second); r != helper.ConsentDenied {
		t.Fatalf("got %q", r)
	}
}

func TestConsentAnsweredBeforeWaitAndFirstWins(t *testing.T) {
	c := helper.NewConsentCountdown()
	c.Deny()
	c.Grant()
	if r := c.Wait(context.Background(), time.Second); r != helper.ConsentDenied {
		t.Fatalf("first answer must win, got %q", r)
	}
}

func TestConsentCtxCancelIsTimeout(t *testing.T) {
	c := helper.NewConsentCountdown()
	ctx, cancel := context.WithCancel(context.Background())
	go func() { time.Sleep(20 * time.Millisecond); cancel() }()
	start := time.Now()
	if r := c.Wait(ctx, 10*time.Second); r != helper.ConsentTimeout {
		t.Fatalf("got %q", r)
	}
	if time.Since(start) > 2*time.Second {
		t.Fatal("did not return on cancel")
	}
}

// ---- Run over the stub transport (unix socket at the pipe path) ----

type peer struct {
	t      *testing.T
	conn   net.Conn
	done   chan error
	cancel context.CancelFunc
}

func startHelper(t *testing.T, sid string) *peer {
	t.Helper()
	dir, err := os.MkdirTemp("/tmp", "hp")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { os.RemoveAll(dir) })
	path := filepath.Join(dir, brand.PipePrefix()+sid+".sock")
	ln, err := net.Listen("unix", path)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { ln.Close() })
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan error, 1)
	go func() { done <- helper.Run(ctx, path) }()
	_ = ln.(*net.UnixListener).SetDeadline(time.Now().Add(10 * time.Second))
	conn, err := ln.Accept()
	if err != nil {
		cancel()
		t.Fatalf("helper never dialled: %v", err)
	}
	t.Cleanup(func() { conn.Close(); cancel() })
	return &peer{t: t, conn: conn, done: done, cancel: cancel}
}

func (p *peer) send(v any) {
	p.t.Helper()
	if err := helper.WriteJSON(p.conn, v); err != nil {
		p.t.Fatal(err)
	}
}

// showIndicator sends indicator_show; the helper refuses stream, input,
// screenshot and clipboard messages until the indicator is up (fail closed).
func (p *peer) showIndicator() {
	p.t.Helper()
	p.send(helper.IndicatorShowMsg{T: "indicator_show", Operator: "Ann", Kind: "manual"})
}

func (p *peer) read() (byte, []byte) {
	p.t.Helper()
	_ = p.conn.SetReadDeadline(time.Now().Add(10 * time.Second))
	k, pl, err := helper.ReadFrame(p.conn)
	if err != nil {
		p.t.Fatalf("read: %v", err)
	}
	return k, pl
}

// readJSON returns the next JSON frame with "t"==want, skipping binary frames
// and cursor/monitors noise.
func (p *peer) readJSON(want string) map[string]any {
	p.t.Helper()
	for i := 0; i < 500; i++ {
		k, pl := p.read()
		if k != 0x00 {
			continue
		}
		var m map[string]any
		if err := json.Unmarshal(pl, &m); err != nil {
			p.t.Fatalf("bad json %q", pl)
		}
		if m["t"] == want {
			return m
		}
	}
	p.t.Fatalf("no %q frame", want)
	return nil
}

func TestRunHelloFirst(t *testing.T) {
	p := startHelper(t, "sess-42")
	k, pl := p.read()
	if k != 0x00 {
		t.Fatalf("first frame kind %#x, want JSON hello", k)
	}
	var h helper.HelloMsg
	if err := json.Unmarshal(pl, &h); err != nil {
		t.Fatal(err)
	}
	if h.T != "hello" {
		t.Fatalf("t=%q", h.T)
	}
	if h.Pid != os.Getpid() && h.Pid <= 0 {
		t.Fatalf("pid %d", h.Pid)
	}
	if h.SessionID != "sess-42" {
		t.Fatalf("session_id %q", h.SessionID)
	}
	if h.Desktop != "default" && h.Desktop != "winlogon" {
		t.Fatalf("desktop %q", h.Desktop)
	}
	if len(h.Monitors) == 0 {
		t.Fatal("no monitors")
	}
	prim := 0
	for _, m := range h.Monitors {
		if m.W <= 0 || m.H <= 0 {
			t.Fatalf("bad monitor %+v", m)
		}
		if m.Primary {
			prim++
		}
	}
	if prim != 1 {
		t.Fatalf("%d primary monitors", prim)
	}
	// raw key names per §E
	var raw map[string]any
	_ = json.Unmarshal(pl, &raw)
	for _, k := range []string{"pid", "session_id", "desktop", "monitors"} {
		if _, ok := raw[k]; !ok {
			t.Errorf("hello lacks %q", k)
		}
	}
}

func TestRunStubAutoConsent(t *testing.T) {
	p := startHelper(t, "s1")
	p.readJSON("hello")
	p.send(helper.ConsentRequestMsg{T: "consent_request", Operator: "Ann", Mode: "ask", Kind: "manual", Purpose: "help", TimeoutS: 5})
	m := p.readJSON("consent_result")
	if m["result"] != "granted" {
		t.Fatalf("stub auto-consent: %v", m)
	}
}

func TestRunStreamTiles(t *testing.T) {
	p := startHelper(t, "s2")
	hello := p.readJSON("hello")
	mons := hello["monitors"].([]any)
	sw := int(mons[0].(map[string]any)["w"].(float64))
	sh := int(mons[0].(map[string]any)["h"].(float64))
	p.showIndicator()
	p.send(helper.StreamStartMsg{T: "stream_start", Monitor: 0, FPSMax: 10, Quality: 50})
	sawKey, sawEnd := false, false
	for i := 0; i < 2000 && !sawEnd; i++ {
		k, pl := p.read()
		if k != 0x01 {
			continue
		}
		h, jp, err := helper.DecodeScreenTile(pl)
		if err != nil {
			t.Fatal(err)
		}
		if !sawKey && h.Flags&helper.TileFlagKeyframe == 0 {
			t.Fatal("first tile is not a keyframe")
		}
		sawKey = true
		if int(h.ScreenW) != sw || int(h.ScreenH) != sh {
			t.Fatalf("screen %dx%d, hello said %dx%d", h.ScreenW, h.ScreenH, sw, sh)
		}
		if int(h.X)+int(h.W) > sw || int(h.Y)+int(h.H) > sh {
			t.Fatalf("tile out of screen: %+v", h)
		}
		im, err := jpeg.Decode(bytes.NewReader(jp))
		if err != nil {
			t.Fatalf("tile jpeg: %v", err)
		}
		if im.Bounds().Dx() != int(h.W) || im.Bounds().Dy() != int(h.H) {
			t.Fatalf("jpeg %v vs header %dx%d", im.Bounds(), h.W, h.H)
		}
		sawEnd = h.Flags&helper.TileFlagEndOfFrame != 0
	}
	if !sawEnd {
		t.Fatal("no end-of-frame tile")
	}
	p.send(helper.StreamStopMsg{T: "stream_stop"})
}

func TestRunScreenshotChunks(t *testing.T) {
	p := startHelper(t, "s3")
	p.readJSON("hello")
	p.showIndicator()
	tid := [16]byte{1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16}
	p.send(helper.ScreenshotMsg{T: "screenshot", Monitor: 0, TransferID: "01020304-0506-0708-090a-0b0c0d0e0f10"})
	var png []byte
	var off uint64
	for i := 0; i < 5000; i++ {
		k, pl := p.read()
		if k != 0x02 {
			continue
		}
		h, data, err := helper.DecodeChunk(pl)
		if err != nil {
			t.Fatal(err)
		}
		if h.TransferID != tid {
			t.Fatalf("transfer id % x", h.TransferID)
		}
		if h.Offset != off {
			t.Fatalf("offset %d want %d", h.Offset, off)
		}
		if len(data) > helper.ChunkMaxPayload {
			t.Fatal("chunk too big")
		}
		png = append(png, data...)
		off += uint64(len(data))
		if h.Flags&helper.ChunkFlagLast != 0 {
			if len(png) < 8 || string(png[1:4]) != "PNG" {
				t.Fatalf("not a PNG: % x", png[:min(8, len(png))])
			}
			return
		}
	}
	t.Fatal("no last chunk")
}

func TestRunClipboardRoundTrip(t *testing.T) {
	p := startHelper(t, "s4")
	p.readJSON("hello")
	p.showIndicator()
	p.send(helper.ClipSetMsg{T: "clip_set", Req: "set-1", Text: "héllo\nworld"})
	p.send(helper.ClipGetMsg{T: "clip_get", Req: "get-1"})
	if m := p.readJSON("clip_set_result"); m["req"] != "set-1" || m["error"] != nil {
		t.Fatalf("clip_set_result %v", m)
	}
	m := p.readJSON("clip")
	if m["req"] != "get-1" || m["text"] != "héllo\nworld" || m["error"] != nil {
		t.Fatalf("clip %v", m)
	}
}

func TestRunSurvivesIndicatorAndInput(t *testing.T) {
	p := startHelper(t, "s5")
	p.readJSON("hello")
	p.send(helper.IndicatorShowMsg{T: "indicator_show", Operator: "Ann", Kind: "ai"})
	p.send(helper.InputMsg{T: "input", Ev: []helper.InputEvent{{K: "move", X: 5, Y: 5}, {K: "key", Code: "Bogus", Down: true}}})
	p.send(helper.IndicatorHideMsg{T: "indicator_hide"})
	p.send(map[string]any{"t": "unknown_future_message"})
	// still alive: with the indicator shown again, the clipboard answers
	p.showIndicator()
	p.send(helper.ClipGetMsg{T: "clip_get"})
	p.readJSON("clip")
}

// Fail closed: with no indicator shown, stream_start and screenshot are ignored and the clipboard messages are
// refused with not_done. The second clip_get proves that the refused clip_set changed nothing.
func TestRunIgnoresEverythingUntilIndicatorShown(t *testing.T) {
	p := startHelper(t, "s8")
	p.readJSON("hello")
	p.send(helper.ClipSetMsg{T: "clip_set", Req: "early-set", Text: "secret"})
	p.send(helper.StreamStartMsg{T: "stream_start", Monitor: 0, FPSMax: 20, Quality: 50})
	p.send(helper.ScreenshotMsg{T: "screenshot", Monitor: 0, TransferID: "01020304-0506-0708-090a-0b0c0d0e0f10"})
	p.send(helper.ClipGetMsg{T: "clip_get", Req: "early-get"})
	time.Sleep(400 * time.Millisecond)
	p.showIndicator()
	p.send(helper.ClipGetMsg{T: "clip_get", Req: "get"})
	// Everything the helper sends before the answer to the last clip_get holds no tile and no chunk.
	refused := 0
	for i := 0; i < 500; i++ {
		k, pl := p.read()
		if k == 0x01 || k == 0x02 {
			t.Fatalf("binary frame %#x sent before the indicator was shown", k)
		}
		var m map[string]any
		if err := json.Unmarshal(pl, &m); err != nil {
			t.Fatal(err)
		}
		if m["t"] != "clip" && m["t"] != "clip_set_result" {
			continue
		}
		switch m["req"] {
		case "early-set", "early-get":
			if m["error"] != "not_done" || m["t"] == "clip" && m["text"] != "" {
				t.Fatalf("before the indicator: %v, want not_done", m)
			}
			refused++
		case "get":
			if m["error"] != nil || m["text"] != "" {
				t.Fatalf("clip_set before the indicator must change nothing: %v", m)
			}
			if refused != 2 {
				t.Fatalf("%d requests refused before the indicator, want 2", refused)
			}
			return
		default:
			t.Fatalf("an answer to no request: %v", m)
		}
	}
	t.Fatal("no clip answer")
}

func TestRunReturnsWhenPipeCloses(t *testing.T) {
	p := startHelper(t, "s6")
	p.readJSON("hello")
	p.conn.Close()
	select {
	case <-p.done:
	case <-time.After(10 * time.Second):
		t.Fatal("Run did not return after pipe close")
	}
}

func TestRunReturnsOnCtxCancel(t *testing.T) {
	p := startHelper(t, "s7")
	p.readJSON("hello")
	p.cancel()
	select {
	case <-p.done:
	case <-time.After(3 * time.Second):
		t.Fatal("Run did not return after ctx cancel")
	}
}
