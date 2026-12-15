// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package helper

import (
	"encoding/binary"
	"fmt"
)

// ScreenTileHeader is the §B SCREEN_TILE wire header (20 bytes, big-endian),
// immediately followed by JPEG bytes.
type ScreenTileHeader struct {
	Flags   uint8 // bit0 keyframe, bit1 end-of-frame
	Monitor uint8
	Seq     uint32
	X, Y    uint16
	W, H    uint16
	ScreenW uint16
	ScreenH uint16
}

const (
	TileFlagKeyframe   uint8 = 1 << 0
	TileFlagEndOfFrame uint8 = 1 << 1

	screenTileHeaderLen = 20
)

// EncodeScreenTile builds a complete §B SCREEN_TILE frame: the 20-byte header
// plus the given JPEG bytes. It is pure byte layout, independent of how the
// JPEG was produced, so it is unit-tested without GDI or a Windows host.
func EncodeScreenTile(h ScreenTileHeader, jpeg []byte) []byte {
	out := make([]byte, screenTileHeaderLen+len(jpeg))
	out[0] = frameKindTile // 0x01
	out[1] = h.Flags
	out[2] = h.Monitor
	out[3] = 0
	binary.BigEndian.PutUint32(out[4:8], h.Seq)
	binary.BigEndian.PutUint16(out[8:10], h.X)
	binary.BigEndian.PutUint16(out[10:12], h.Y)
	binary.BigEndian.PutUint16(out[12:14], h.W)
	binary.BigEndian.PutUint16(out[14:16], h.H)
	binary.BigEndian.PutUint16(out[16:18], h.ScreenW)
	binary.BigEndian.PutUint16(out[18:20], h.ScreenH)
	copy(out[screenTileHeaderLen:], jpeg)
	return out
}

// DecodeScreenTile parses a §B SCREEN_TILE frame (as produced by
// EncodeScreenTile, or received over the wire) back into its header and
// JPEG payload.
func DecodeScreenTile(frame []byte) (ScreenTileHeader, []byte, error) {
	if len(frame) < screenTileHeaderLen {
		return ScreenTileHeader{}, nil, fmt.Errorf("helper: SCREEN_TILE frame too short: %d bytes", len(frame))
	}
	if frame[0] != frameKindTile {
		return ScreenTileHeader{}, nil, fmt.Errorf("helper: not a SCREEN_TILE frame (type 0x%02x)", frame[0])
	}
	h := ScreenTileHeader{
		Flags:   frame[1],
		Monitor: frame[2],
		Seq:     binary.BigEndian.Uint32(frame[4:8]),
		X:       binary.BigEndian.Uint16(frame[8:10]),
		Y:       binary.BigEndian.Uint16(frame[10:12]),
		W:       binary.BigEndian.Uint16(frame[12:14]),
		H:       binary.BigEndian.Uint16(frame[14:16]),
		ScreenW: binary.BigEndian.Uint16(frame[16:18]),
		ScreenH: binary.BigEndian.Uint16(frame[18:20]),
	}
	return h, frame[screenTileHeaderLen:], nil
}
