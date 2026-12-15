// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package helper

import (
	"encoding/binary"
	"fmt"
)

// ChunkHeader is the §B CHUNK wire header (28 bytes, big-endian), followed by
// at most 262144 bytes of payload. The helper only emits CHUNK frames itself
// for a `screenshot` reply (§E S→H `screenshot` has no other H→S response
// type listed, and §E says a pipe payload starting 0x01/0x02 is a raw §B
// frame — this is the design choice that lets a PNG travel helper→service
// without a new message type).
type ChunkHeader struct {
	Flags      uint8 // bit0 last
	TransferID [16]byte
	Offset     uint64
}

const (
	ChunkFlagLast uint8 = 1 << 0

	chunkHeaderLen  = 28
	ChunkMaxPayload = 262144
)

// EncodeChunk builds a complete §B CHUNK frame. data must be at most
// ChunkMaxPayload bytes; the caller is responsible for splitting a larger
// transfer into several chunks.
func EncodeChunk(h ChunkHeader, data []byte) ([]byte, error) {
	if len(data) > ChunkMaxPayload {
		return nil, fmt.Errorf("helper: CHUNK payload %d exceeds max %d", len(data), ChunkMaxPayload)
	}
	out := make([]byte, chunkHeaderLen+len(data))
	out[0] = frameKindChunk // 0x02
	out[1] = h.Flags
	out[2] = 0
	out[3] = 0
	copy(out[4:20], h.TransferID[:])
	binary.BigEndian.PutUint64(out[20:28], h.Offset)
	copy(out[chunkHeaderLen:], data)
	return out, nil
}

// DecodeChunk parses a §B CHUNK frame back into its header and payload.
func DecodeChunk(frame []byte) (ChunkHeader, []byte, error) {
	if len(frame) < chunkHeaderLen {
		return ChunkHeader{}, nil, fmt.Errorf("helper: CHUNK frame too short: %d bytes", len(frame))
	}
	if frame[0] != frameKindChunk {
		return ChunkHeader{}, nil, fmt.Errorf("helper: not a CHUNK frame (type 0x%02x)", frame[0])
	}
	h := ChunkHeader{
		Flags:  frame[1],
		Offset: binary.BigEndian.Uint64(frame[20:28]),
	}
	copy(h.TransferID[:], frame[4:20])
	return h, frame[chunkHeaderLen:], nil
}
