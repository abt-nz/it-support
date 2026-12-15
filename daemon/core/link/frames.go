// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package link

import (
	"encoding/binary"
	"errors"
	"fmt"
)

// §B binary frames (big-endian). Byte-for-byte mirror of the relay's frames.py; the parity vectors in
// server/tests/vectors/frames_v1.json guard the two against drifting.
const (
	FrameScreenTile byte = 0x01
	FrameChunk      byte = 0x02

	TileHeaderLen  = 20
	ChunkHeaderLen = 28
	ChunkMax       = 262144

	TileFlagKeyframe   byte = 0x01 // SCREEN_TILE bit0
	TileFlagEndOfFrame byte = 0x02 // SCREEN_TILE bit1: last tile of a frame; the relay acks its seq
	ChunkFlagLast      byte = 0x01 // CHUNK bit0
)

// ErrFrame is wrapped by every decode error.
var ErrFrame = errors.New("bad frame")

// Tile is a decoded SCREEN_TILE header plus its JPEG payload.
type Tile struct {
	Flags   byte
	Monitor byte
	// Stream is header byte 3: the relay's number of the support session the tile belongs to (feature
	// multi_session; 0 = none). The helper writes 0; the service stamps the session's number before queueing.
	Stream  byte
	Seq     uint32
	X, Y    uint16
	W, H    uint16
	ScreenW uint16
	ScreenH uint16
	JPEG    []byte
}

// Keyframe reports bit0; EndOfFrame reports bit1.
func (t Tile) Keyframe() bool   { return t.Flags&TileFlagKeyframe != 0 }
func (t Tile) EndOfFrame() bool { return t.Flags&TileFlagEndOfFrame != 0 }

// EncodeTile builds a SCREEN_TILE frame: the 20-byte header, then the JPEG bytes.
func EncodeTile(t Tile) []byte {
	out := make([]byte, TileHeaderLen+len(t.JPEG))
	out[0] = FrameScreenTile
	out[1] = t.Flags
	out[2] = t.Monitor
	out[3] = t.Stream
	binary.BigEndian.PutUint32(out[4:8], t.Seq)
	binary.BigEndian.PutUint16(out[8:10], t.X)
	binary.BigEndian.PutUint16(out[10:12], t.Y)
	binary.BigEndian.PutUint16(out[12:14], t.W)
	binary.BigEndian.PutUint16(out[14:16], t.H)
	binary.BigEndian.PutUint16(out[16:18], t.ScreenW)
	binary.BigEndian.PutUint16(out[18:20], t.ScreenH)
	copy(out[TileHeaderLen:], t.JPEG)
	return out
}

// DecodeTile parses a SCREEN_TILE frame. The JPEG slice aliases raw.
func DecodeTile(raw []byte) (Tile, error) {
	if len(raw) < TileHeaderLen || raw[0] != FrameScreenTile {
		return Tile{}, fmt.Errorf("%w: not a SCREEN_TILE", ErrFrame)
	}
	return Tile{
		Flags:   raw[1],
		Monitor: raw[2],
		Stream:  raw[3],
		Seq:     binary.BigEndian.Uint32(raw[4:8]),
		X:       binary.BigEndian.Uint16(raw[8:10]),
		Y:       binary.BigEndian.Uint16(raw[10:12]),
		W:       binary.BigEndian.Uint16(raw[12:14]),
		H:       binary.BigEndian.Uint16(raw[14:16]),
		ScreenW: binary.BigEndian.Uint16(raw[16:18]),
		ScreenH: binary.BigEndian.Uint16(raw[18:20]),
		JPEG:    raw[TileHeaderLen:],
	}, nil
}

// Chunk is a decoded CHUNK frame.
type Chunk struct {
	Flags      byte
	TransferID [16]byte
	Offset     uint64
	Data       []byte
}

// Last reports bit0 (the final chunk of a transfer).
func (c Chunk) Last() bool { return c.Flags&ChunkFlagLast != 0 }

// EncodeChunk builds a CHUNK frame; data must be at most ChunkMax bytes.
func EncodeChunk(transferID [16]byte, offset uint64, data []byte, last bool) ([]byte, error) {
	if len(data) > ChunkMax {
		return nil, fmt.Errorf("%w: chunk payload %d > %d", ErrFrame, len(data), ChunkMax)
	}
	out := make([]byte, ChunkHeaderLen+len(data))
	out[0] = FrameChunk
	if last {
		out[1] = ChunkFlagLast
	}
	copy(out[4:20], transferID[:])
	binary.BigEndian.PutUint64(out[20:28], offset)
	copy(out[ChunkHeaderLen:], data)
	return out, nil
}

// DecodeChunk parses a CHUNK frame. The Data slice aliases raw.
func DecodeChunk(raw []byte) (Chunk, error) {
	if len(raw) < ChunkHeaderLen || raw[0] != FrameChunk {
		return Chunk{}, fmt.Errorf("%w: not a CHUNK", ErrFrame)
	}
	if len(raw)-ChunkHeaderLen > ChunkMax {
		return Chunk{}, fmt.Errorf("%w: chunk payload too large", ErrFrame)
	}
	c := Chunk{Flags: raw[1], Offset: binary.BigEndian.Uint64(raw[20:28]), Data: raw[ChunkHeaderLen:]}
	copy(c.TransferID[:], raw[4:20])
	return c, nil
}

// SetTileFlag sets a flag bit in an encoded SCREEN_TILE frame in place (used to mark the last tile of a
// frame with TileFlagEndOfFrame). It is a no-op on anything that is not a SCREEN_TILE.
func SetTileFlag(frame []byte, flag byte) {
	if len(frame) >= TileHeaderLen && frame[0] == FrameScreenTile {
		frame[1] |= flag
	}
}

// MarkEndOfFrame sets the end-of-frame flag on the last tile of one captured frame. The relay acks only
// end-of-frame tiles, so a frame sent without it would hold a flow-control slot until the stall timeout.
func MarkEndOfFrame(tiles [][]byte) {
	if len(tiles) > 0 {
		SetTileFlag(tiles[len(tiles)-1], TileFlagEndOfFrame)
	}
}
