// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package ops

import (
	"bytes"
	"io"
	"sync"
	"sync/atomic"
)

// The output of a PowerShell command. On stderr the host may write CLIXML
// (Windows PowerShell 5.1 does when the stream is redirected): it is turned into
// plain text in every language mode. In Constrained Language Mode PowerShell
// also cannot be told to write UTF-8, so it writes the console output code page
// (by default the OEM one). The wrapper announces that mode with clmMark as the
// first stdout line (pswrap.go); only after that line are the streams decoded
// from that code page. Without it stdout is passed on as it came, and so is
// whatever on stderr is not CLIXML. The writers sit before headTail, so
// offsets, totals, the cap and truncation count the converted text.

// oemDecode converts bytes of the OEM code page to UTF-8 (oem_windows.go,
// oem_other.go). With strict it reports false for input that is not valid,
// otherwise it always succeeds. A variable: tests put another code page in.
var oemDecode = systemOEMDecode

// oemStream decodes a stream that arrives in pieces.
type oemStream struct {
	held []byte // the start of a character cut by the end of a piece
}

// decode returns the text of p and what was held before. Unless final, up to 3
// trailing bytes are held back when only the input without them is valid
// (double-byte code pages, UTF-8 as the OEM page).
func (s *oemStream) decode(p []byte, final bool) []byte {
	buf := append(s.held, p...)
	s.held = nil
	if len(buf) == 0 {
		return nil
	}
	if out, ok := oemDecode(buf, true); ok {
		return out
	}
	if !final {
		for k := 1; k <= 3 && k <= len(buf); k++ {
			if out, ok := oemDecode(buf[:len(buf)-k], true); ok {
				s.held = append([]byte(nil), buf[len(buf)-k:]...)
				return out
			}
		}
	}
	out, _ := oemDecode(buf, false)
	return out
}

// clmState is shared by the two streams of one command: on is set by the mark
// on stdout.
type clmState struct{ on atomic.Bool }

// clmStdout removes the mark line and decodes what follows it.
type clmStdout struct {
	mu      sync.Mutex
	dst     io.Writer
	st      *clmState
	mark    []byte
	held    []byte // the stream so far, while it may still become the mark line
	decided bool   // whether the stream starts with the mark line is known
	dec     oemStream
}

// clmStderr turns CLIXML on stderr into text, and decodes the stream first once
// the mark was seen.
type clmStderr struct {
	mu  sync.Mutex
	dst io.Writer
	st  *clmState
	dec oemStream
	xml clixmlText
}

// newCLMWriters wraps the two sinks of one PowerShell command.
func newCLMWriters(command string, stdout, stderr io.Writer) (*clmStdout, *clmStderr) {
	st := &clmState{}
	return &clmStdout{dst: stdout, st: st, mark: []byte(clmMark(command))}, &clmStderr{dst: stderr, st: st}
}

// cutMarkLine looks for the mark line at the start of b: found, with rest the
// bytes after it, or partial when b may still become it.
func cutMarkLine(b, mark []byte) (rest []byte, found, partial bool) {
	for _, eol := range []string{"\n", "\r\n"} {
		line := append(append([]byte(nil), mark...), eol...)
		if rest, ok := bytes.CutPrefix(b, line); ok {
			return rest, true, false
		}
		partial = partial || bytes.HasPrefix(line, b)
	}
	return nil, false, partial
}

func (w *clmStdout) Write(p []byte) (int, error) {
	w.mu.Lock()
	defer w.mu.Unlock()
	n := len(p)
	if !w.decided {
		w.held = append(w.held, p...)
		rest, found, partial := cutMarkLine(w.held, w.mark)
		switch {
		case found:
			w.st.on.Store(true)
			p = rest
		case partial:
			return n, nil
		default:
			p = w.held
		}
		w.decided, w.held = true, nil
	}
	if w.st.on.Load() {
		p = w.dec.decode(p, false)
	}
	return n, writeSome(w.dst, p)
}

// flush hands on what is held: the stream has ended, or the job is settled.
func (w *clmStdout) flush() {
	w.mu.Lock()
	defer w.mu.Unlock()
	if len(w.held) > 0 { // it began like the mark line and never became it
		_ = writeSome(w.dst, w.held)
		w.decided, w.held = true, nil
	}
	if w.st.on.Load() {
		_ = writeSome(w.dst, w.dec.decode(nil, true))
	}
}

func (w *clmStderr) Write(p []byte) (int, error) {
	w.mu.Lock()
	defer w.mu.Unlock()
	n := len(p)
	if w.st.on.Load() {
		p = w.dec.decode(p, false)
	}
	return n, writeSome(w.dst, w.xml.convert(p, false))
}

func (w *clmStderr) flush() {
	w.mu.Lock()
	defer w.mu.Unlock()
	var p []byte
	if w.st.on.Load() {
		p = w.dec.decode(nil, true)
	}
	_ = writeSome(w.dst, w.xml.convert(p, true))
}

func writeSome(dst io.Writer, p []byte) error {
	if len(p) == 0 {
		return nil
	}
	_, err := dst.Write(p)
	return err
}
