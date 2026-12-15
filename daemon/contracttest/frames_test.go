// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package contracttest

import (
	"bytes"
	"encoding/binary"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"sort"
	"strings"
	"sync"
	"testing"

	"github.com/google/uuid"

	"github.com/abt-nz/it-support/daemon/core/link"
	"github.com/abt-nz/it-support/daemon/core/requests"
)

// §B frame codec against the relay's parity vectors (server/tests/vectors).

type frameVectors struct {
	ScreenTile struct {
		Flags    byte   `json:"flags"`
		Monitor  byte   `json:"monitor"`
		Seq      uint32 `json:"seq"`
		X        uint16 `json:"x"`
		Y        uint16 `json:"y"`
		W        uint16 `json:"w"`
		H        uint16 `json:"h"`
		ScreenW  uint16 `json:"screen_w"`
		ScreenH  uint16 `json:"screen_h"`
		JPEGHex  string `json:"jpeg_hex"`
		FrameHex string `json:"frame_hex"`
	} `json:"screen_tile"`
	Chunk struct {
		TransferID string `json:"transfer_id"`
		Offset     uint64 `json:"offset"`
		Last       bool   `json:"last"`
		DataHex    string `json:"data_hex"`
		FrameHex   string `json:"frame_hex"`
	} `json:"chunk"`
}

func loadFrameVectors(t *testing.T) frameVectors {
	var v frameVectors
	loadJSON(t, repoPath(t, "server/tests/vectors/frames_v1.json"), &v)
	return v
}

func mustHex(t testing.TB, s string) []byte {
	t.Helper()
	b, err := hex.DecodeString(s)
	if err != nil {
		t.Fatal(err)
	}
	return b
}

func TestTileEncodeMatchesVector(t *testing.T) {
	v := loadFrameVectors(t).ScreenTile
	got := link.EncodeTile(link.Tile{Flags: v.Flags, Monitor: v.Monitor, Seq: v.Seq, X: v.X, Y: v.Y, W: v.W, H: v.H,
		ScreenW: v.ScreenW, ScreenH: v.ScreenH, JPEG: mustHex(t, v.JPEGHex)})
	if want := mustHex(t, v.FrameHex); !bytes.Equal(got, want) {
		t.Fatalf("EncodeTile\n got %x\nwant %x", got, want)
	}
}

func TestTileDecodeMatchesVector(t *testing.T) {
	v := loadFrameVectors(t).ScreenTile
	tile, err := link.DecodeTile(mustHex(t, v.FrameHex))
	if err != nil {
		t.Fatal(err)
	}
	if tile.Flags != v.Flags || tile.Monitor != v.Monitor || tile.Seq != v.Seq || tile.X != v.X || tile.Y != v.Y ||
		tile.W != v.W || tile.H != v.H || tile.ScreenW != v.ScreenW || tile.ScreenH != v.ScreenH {
		t.Fatalf("header mismatch: %+v vs %+v", tile, v)
	}
	if !bytes.Equal(tile.JPEG, mustHex(t, v.JPEGHex)) {
		t.Fatalf("jpeg %x", tile.JPEG)
	}
	// flags=3: bit0 keyframe, bit1 end-of-frame
	if !tile.Keyframe() || !tile.EndOfFrame() {
		t.Fatalf("flags 3 must be keyframe and end-of-frame")
	}
}

func TestTileFlagBits(t *testing.T) {
	for _, c := range []struct {
		flags    byte
		key, eof bool
	}{{0, false, false}, {1, true, false}, {2, false, true}, {3, true, true}} {
		raw := link.EncodeTile(link.Tile{Flags: c.flags, W: 1, H: 1, ScreenW: 1, ScreenH: 1, JPEG: []byte{0xff}})
		tl, err := link.DecodeTile(raw)
		if err != nil {
			t.Fatal(err)
		}
		if tl.Keyframe() != c.key || tl.EndOfFrame() != c.eof {
			t.Errorf("flags %d: key=%v eof=%v", c.flags, tl.Keyframe(), tl.EndOfFrame())
		}
	}
}

func TestTileWireLayoutIsBigEndian(t *testing.T) {
	raw := link.EncodeTile(link.Tile{Flags: 2, Monitor: 7, Seq: 0x01020304, X: 0x0A0B, Y: 0x0C0D, W: 0x0102, H: 0x0304,
		ScreenW: 0x0780, ScreenH: 0x0438, JPEG: []byte{0xAA, 0xBB}})
	if len(raw) != 20+2 {
		t.Fatalf("len %d, want header 20 + jpeg 2", len(raw))
	}
	if raw[0] != 0x01 || raw[1] != 2 || raw[2] != 7 || raw[3] != 0 {
		t.Fatalf("type/flags/monitor/pad: % x", raw[:4])
	}
	if binary.BigEndian.Uint32(raw[4:8]) != 0x01020304 || binary.BigEndian.Uint16(raw[8:10]) != 0x0A0B ||
		binary.BigEndian.Uint16(raw[10:12]) != 0x0C0D || binary.BigEndian.Uint16(raw[12:14]) != 0x0102 ||
		binary.BigEndian.Uint16(raw[14:16]) != 0x0304 || binary.BigEndian.Uint16(raw[16:18]) != 0x0780 ||
		binary.BigEndian.Uint16(raw[18:20]) != 0x0438 {
		t.Fatalf("field layout wrong: % x", raw[:20])
	}
}

func TestTileDecodeRejectsMalformed(t *testing.T) {
	good := link.EncodeTile(link.Tile{Flags: 1, W: 1, H: 1, ScreenW: 1, ScreenH: 1, JPEG: []byte{1, 2, 3}})
	wrongType := append([]byte(nil), good...)
	wrongType[0] = 0x02
	for name, raw := range map[string][]byte{
		"nil":        nil,
		"empty":      {},
		"short":      good[:19],
		"wrong type": wrongType,
	} {
		if _, err := link.DecodeTile(raw); err == nil {
			t.Errorf("%s: want an error", name)
		} else if !errors.Is(err, link.ErrFrame) {
			t.Errorf("%s: error %v does not wrap link.ErrFrame", name, err)
		}
	}
}

func TestChunkEncodeMatchesVector(t *testing.T) {
	v := loadFrameVectors(t).Chunk
	id := uuid.MustParse(v.TransferID)
	got, err := link.EncodeChunk(id, v.Offset, mustHex(t, v.DataHex), v.Last)
	if err != nil {
		t.Fatal(err)
	}
	if want := mustHex(t, v.FrameHex); !bytes.Equal(got, want) {
		t.Fatalf("EncodeChunk\n got %x\nwant %x", got, want)
	}
}

func TestChunkDecodeMatchesVector(t *testing.T) {
	v := loadFrameVectors(t).Chunk
	c, err := link.DecodeChunk(mustHex(t, v.FrameHex))
	if err != nil {
		t.Fatal(err)
	}
	if uuid.UUID(c.TransferID) != uuid.MustParse(v.TransferID) || c.Offset != v.Offset || c.Last() != v.Last ||
		!bytes.Equal(c.Data, mustHex(t, v.DataHex)) {
		t.Fatalf("chunk mismatch: %+v", c)
	}
}

func TestChunkLimitsAndMalformed(t *testing.T) {
	var id [16]byte
	if _, err := link.EncodeChunk(id, 0, make([]byte, link.ChunkMax), true); err != nil {
		t.Fatalf("262144 bytes is the contract maximum: %v", err)
	}
	if _, err := link.EncodeChunk(id, 0, make([]byte, link.ChunkMax+1), false); err == nil {
		t.Fatal("a chunk over 262144 bytes must be refused")
	}
	if link.ChunkMax != 262144 || link.TileHeaderLen != 20 || link.ChunkHeaderLen != 28 {
		t.Fatalf("constants drifted from §B: %d %d %d", link.ChunkMax, link.TileHeaderLen, link.ChunkHeaderLen)
	}
	good, _ := link.EncodeChunk(id, 5, []byte("x"), false)
	wrong := append([]byte(nil), good...)
	wrong[0] = 0x01
	for name, raw := range map[string][]byte{"nil": nil, "short": good[:27], "wrong type": wrong} {
		if _, err := link.DecodeChunk(raw); err == nil {
			t.Errorf("%s: want an error", name)
		}
	}
	over := append(append([]byte(nil), good[:28]...), make([]byte, link.ChunkMax+1)...)
	if c, err := link.DecodeChunk(over); err == nil {
		t.Errorf("a decoded chunk with %d data bytes exceeds the contract maximum", len(c.Data))
	}
}

func TestChunkRoundTripFlags(t *testing.T) {
	id := [16]byte(uuid.New())
	for _, last := range []bool{false, true} {
		raw, err := link.EncodeChunk(id, 1<<40, []byte("payload"), last)
		if err != nil {
			t.Fatal(err)
		}
		c, err := link.DecodeChunk(raw)
		if err != nil {
			t.Fatal(err)
		}
		if c.Last() != last || c.Offset != 1<<40 || c.TransferID != id || string(c.Data) != "payload" {
			t.Fatalf("round trip: %+v last=%v", c, last)
		}
	}
}

func TestEndOfFrameMarking(t *testing.T) {
	mk := func(seq uint32) []byte {
		return link.EncodeTile(link.Tile{Flags: 0, Seq: seq, W: 64, H: 64, ScreenW: 64, ScreenH: 64, JPEG: []byte{1}})
	}
	tiles := [][]byte{mk(1), mk(1), mk(1)}
	link.MarkEndOfFrame(tiles)
	for i, raw := range tiles {
		tl, err := link.DecodeTile(raw)
		if err != nil {
			t.Fatal(err)
		}
		if want := i == len(tiles)-1; tl.EndOfFrame() != want {
			t.Errorf("tile %d: end-of-frame=%v, want %v (only the last tile of a frame carries bit1)", i, tl.EndOfFrame(), want)
		}
	}
	link.MarkEndOfFrame(nil) // must not panic

	one := mk(9)
	link.SetTileFlag(one, link.TileFlagKeyframe)
	if tl, _ := link.DecodeTile(one); !tl.Keyframe() || tl.EndOfFrame() {
		t.Fatalf("SetTileFlag keyframe: %+v", tl)
	}
	link.SetTileFlag(one, link.TileFlagEndOfFrame)
	if tl, _ := link.DecodeTile(one); !tl.Keyframe() || !tl.EndOfFrame() {
		t.Fatalf("SetTileFlag must OR the bit in: %+v", tl)
	}
	chunk, _ := link.EncodeChunk([16]byte{}, 0, []byte("a"), false)
	before := append([]byte(nil), chunk...)
	link.SetTileFlag(chunk, link.TileFlagEndOfFrame)
	if !bytes.Equal(before, chunk) {
		t.Fatal("SetTileFlag must leave a CHUNK untouched")
	}
}

// ---- support request frames (PROTOCOL.md §A "Support requests") ----

type recUp struct {
	mu      sync.Mutex
	sent    []map[string]any
	replies []map[string]any
}

func (u *recUp) Send(v any) error {
	b, _ := json.Marshal(v)
	var m map[string]any
	_ = json.Unmarshal(b, &m)
	u.mu.Lock()
	u.sent = append(u.sent, m)
	u.mu.Unlock()
	return nil
}
func (u *recUp) Reply(id string, f map[string]any) error {
	m := map[string]any{"t": "res", "id": id, "ok": true}
	for k, v := range f {
		m[k] = v
	}
	u.mu.Lock()
	u.replies = append(u.replies, m)
	u.mu.Unlock()
	return nil
}
func (u *recUp) ReplyError(id, code string) error {
	u.mu.Lock()
	u.replies = append(u.replies, map[string]any{"t": "res", "id": id, "ok": false, "error": code})
	u.mu.Unlock()
	return nil
}

type recHost struct {
	mu   sync.Mutex
	msgs []map[string]any
}

func (h *recHost) Send(v any) error {
	b, _ := json.Marshal(v)
	var m map[string]any
	_ = json.Unmarshal(b, &m)
	h.mu.Lock()
	h.msgs = append(h.msgs, m)
	h.mu.Unlock()
	return nil
}

func keysOf(m map[string]any) string {
	var k []string
	for key := range m {
		k = append(k, key)
	}
	sort.Strings(k)
	return strings.Join(k, ",")
}

func relayFrame(t *testing.T, raw string) link.Message {
	var m struct {
		T  string `json:"t"`
		ID string `json:"id"`
	}
	if err := json.Unmarshal([]byte(raw), &m); err != nil {
		t.Fatal(err)
	}
	return link.Message{T: m.T, ID: m.ID, Raw: json.RawMessage(raw)}
}

// The D->R frames carry exactly the contract's keys, and the R->D frames of the contract's examples are
// consumed and turned into the tray messages.
func TestSupportRequestFramesMatchTheContract(t *testing.T) {
	const sid = "S-1-5-21-1-2-3-1001"
	up := &recUp{}
	rt := requests.New(requests.Config{Up: up, PCName: "PC1"})
	host := &recHost{}
	ref := rt.Attach(requests.Identity{SID: sid, Login: `PC1\ann`, WTS: 2}, host, "Ann Lee", "ACME")
	rt.OnConnected(link.Welcome{Features: []string{link.FeatureSupportRequests}})
	if got := up.sent; len(got) != 1 || got[0]["t"] != "request_sync" || keysOf(got[0]) != "t,user" || keysOf(got[0]["user"].(map[string]any)) != "login,sid" {
		t.Fatalf("request_sync: %v", got)
	}
	rt.FromTray(ref, []byte(`{"t":"chat_send","cmid":"4f0c9e3a-1111-4222-8333-444455556666","text":"printer is on fire"}`))
	if len(up.sent) != 2 || up.sent[1]["t"] != "request_msg" {
		t.Fatalf("request_msg: %v", up.sent)
	}
	if k := keysOf(up.sent[1]); k != "at,cmid,company,full_name,t,text,user" {
		t.Fatalf("request_msg keys %s", k)
	}
	// R->D, the contract's examples
	rt.HandleRelay(relayFrame(t, `{"t":"request_ack","cmid":"4f0c9e3a-1111-4222-8333-444455556666","ok":true,"request_id":"rq_00112233445566778899","msg_id":1,"at":"2026-01-01T00:00:00Z","opened":true,"state":"open"}`))
	rt.HandleRelay(relayFrame(t, `{"t":"request_thread","user":{"sid":"`+sid+`"},"request_id":"rq_00112233445566778899","state":"open","messages":[{"id":1,"from":"user","text":"printer is on fire","at":"x","full_name":"Ann Lee","status":"stored"},{"id":2,"from":"support","text":"on it","at":"y","operator":"Bob","kind":"manual","shown":false}],"last_id":2,"seen_upto":1}`))
	rt.HandleRelay(relayFrame(t, `{"t":"request_reply","id":"r-1","user":{"sid":"`+sid+`","login":"PC1\\ann"},"request_id":"rq_00112233445566778899","msg":{"id":3,"from":"support","text":"fixed?","at":"z","operator":"Bob","kind":"ai"}}`))
	rt.HandleRelay(relayFrame(t, `{"t":"request_state","user":{"sid":"`+sid+`"},"request_id":"rq_00112233445566778899","state":"closed","seen_upto":1,"reason":"support"}`))
	var types []string
	for _, m := range host.msgs {
		types = append(types, m["t"].(string))
	}
	if got := strings.Join(types, " "); got != "tray_config tray_config chat_ack chat_thread chat_msg chat_state" {
		t.Fatalf("tray messages: %s", got)
	}
	var shown map[string]any
	for _, m := range up.sent {
		if m["t"] == "request_shown" {
			shown = m
		}
	}
	if shown == nil || keysOf(shown) != "request_id,t,upto_msg_id,user" || shown["upto_msg_id"] != float64(2) || keysOf(shown["user"].(map[string]any)) != "sid" {
		t.Fatalf("request_shown: %v", shown)
	}
	if len(up.replies) != 1 || up.replies[0]["ok"] != true || fmt.Sprint(up.replies[0]["shown"]) != "1" || up.replies[0]["id"] != "r-1" {
		t.Fatalf("res of request_reply: %v", up.replies)
	}
}
