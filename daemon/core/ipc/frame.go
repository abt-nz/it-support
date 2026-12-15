// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

// Package ipc is the service side of the §E service ↔ helper pipe
// (PROTOCOL.md §E): the frame codec and the pipe server that accepts exactly one
// connection, from exactly the helper process the service launched.
//
// Frame: u32 big-endian length + payload. Payload byte0 0x00 means JSON
// follows; a payload starting with 0x01 (SCREEN_TILE) or 0x02 (CHUNK) is a §B
// frame and is forwarded byte for byte.
package ipc

import (
	"encoding/binary"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"sync"
	"sync/atomic"
)

// Frame kinds (§E byte0).
const (
	KindJSON  byte = 0x00
	KindTile  byte = 0x01
	KindChunk byte = 0x02

	// MaxFrame bounds one frame from the helper. A 64x64 JPEG tile or a
	// 256 KiB CHUNK plus header is far below it; anything larger is a
	// protocol error and closes the pipe.
	MaxFrame = 8 << 20
)

// TrayMaxFrame bounds one frame from a tray host (user input, PROTOCOL.md "Service <-> tray host pipe").
const TrayMaxFrame = 64 << 10

// ErrFrame is returned for a malformed frame.
var ErrFrame = errors.New("ipc: malformed frame")

// ErrFrameTooLarge is returned by Recv for a frame above the connection's limit (it wraps ErrFrame).
var ErrFrameTooLarge = fmt.Errorf("%w: frame too large", ErrFrame)

// Frame is one decoded §E frame. For KindJSON, Payload is the JSON text (the
// 0x00 marker stripped). For KindTile/KindChunk, Payload is the whole §B
// frame including its type byte.
type Frame struct {
	Kind    byte
	Payload []byte
}

// ReadFrame reads one frame of at most MaxFrame bytes.
func ReadFrame(r io.Reader) (Frame, error) { return ReadFrameMax(r, MaxFrame) }

// ReadFrameMax reads one frame of at most max bytes (ErrFrameTooLarge above it).
func ReadFrameMax(r io.Reader, max int) (Frame, error) {
	var hdr [4]byte
	if _, err := io.ReadFull(r, hdr[:]); err != nil {
		return Frame{}, err
	}
	n := binary.BigEndian.Uint32(hdr[:])
	if n > uint32(max) {
		return Frame{}, fmt.Errorf("%w: length %d", ErrFrameTooLarge, n)
	}
	if n == 0 {
		return Frame{}, fmt.Errorf("%w: length 0", ErrFrame)
	}
	buf := make([]byte, n)
	if _, err := io.ReadFull(r, buf); err != nil {
		return Frame{}, err
	}
	switch buf[0] {
	case KindJSON:
		return Frame{Kind: KindJSON, Payload: buf[1:]}, nil
	case KindTile, KindChunk:
		return Frame{Kind: buf[0], Payload: buf}, nil
	default:
		return Frame{}, fmt.Errorf("%w: marker 0x%02x", ErrFrame, buf[0])
	}
}

// WriteJSON writes v as a JSON frame.
func WriteJSON(w io.Writer, v any) error {
	b, err := json.Marshal(v)
	if err != nil {
		return err
	}
	p := make([]byte, 1+len(b))
	p[0] = KindJSON
	copy(p[1:], b)
	return writeFrame(w, p)
}

// WriteBinary writes a complete §B frame.
func WriteBinary(w io.Writer, frame []byte) error {
	if len(frame) == 0 || (frame[0] != KindTile && frame[0] != KindChunk) {
		return fmt.Errorf("%w: not a §B frame", ErrFrame)
	}
	return writeFrame(w, frame)
}

func writeFrame(w io.Writer, p []byte) error {
	if len(p) > MaxFrame {
		return fmt.Errorf("%w: outgoing length %d", ErrFrame, len(p))
	}
	buf := make([]byte, 4+len(p))
	binary.BigEndian.PutUint32(buf[:4], uint32(len(p)))
	copy(buf[4:], p)
	_, err := w.Write(buf)
	return err
}

// Conn is an accepted, PID-verified helper connection. Writes are
// serialised; reads must come from one goroutine.
type Conn struct {
	c   net.Conn
	pid int
	mu  sync.Mutex
	max atomic.Int64 // inbound frame limit (0 = MaxFrame)
}

// NewConn wraps an already verified connection (tests use it with net.Pipe).
func NewConn(c net.Conn, pid int) *Conn { return &Conn{c: c, pid: pid} }

// PID is the verified peer process id.
func (c *Conn) PID() int { return c.pid }

// Send writes one JSON message.
func (c *Conn) Send(v any) error {
	c.mu.Lock()
	defer c.mu.Unlock()
	return WriteJSON(c.c, v)
}

// SetMaxFrame limits the inbound frame size (a tray host's frames are user input: TrayMaxFrame).
func (c *Conn) SetMaxFrame(n int) { c.max.Store(int64(n)) }

// Recv reads the next frame; a frame above the limit is ErrFrameTooLarge.
func (c *Conn) Recv() (Frame, error) {
	m := int(c.max.Load())
	if m <= 0 {
		m = MaxFrame
	}
	return ReadFrameMax(c.c, m)
}

// Close closes the pipe.
func (c *Conn) Close() error { return c.c.Close() }
