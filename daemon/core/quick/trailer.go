// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

// Package quick is the quick-support mode of the daemon exe (one-time connection link; the client
// runs the exe WITHOUT admin rights and installs nothing).
//
// The relay serves the very same signed exe with a small trailer appended at download time
// (GET /dist/quick?k=). The trailer is the ONLY switch into this mode (there is no --quick flag, so no way
// to get the mode without a ticket) and carries the enrollment URL, the one-time ticket and the name of the
// operator who issued the link. In this mode the process:
//
//   - writes nothing to disk, the registry or the SCM (device key and enrollment live in memory, logs in a
//     ring buffer), has no updater and no autostart;
//   - shows a window naming the operator before any network call (launching the exe is the consent to
//     that operator) and keeps the normal indicator with the Abort button during the session;
//   - enrolls with the ticket, serves exactly one session (joins allowed), runs exec with the user's own
//     rights, and exits when the relay ends the run (revoke), the window is closed, or on Ctrl+C.
package quick

import (
	"bytes"
	"encoding/binary"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"strings"
	"unicode"
)

// Trailer layout, at the very end of the exe:
//
//	JSON{v:1, enroll_url, ticket, project_num, operator}   (1..MaxTrailerJSON bytes)
//	u32 little-endian: length of that JSON
//	Magic (8 bytes)
const (
	Magic          = "ABTQK1\x00\x00"
	MaxTrailerJSON = 4096
	trailerVersion = 1

	maxTicketLen   = 256
	maxOperatorLen = 80
	maxURLLen      = 512
)

// ErrBadTrailer wraps every reason a trailer that carries the magic is refused.
var ErrBadTrailer = errors.New("quick: malformed trailer")

// Trailer is the parsed, validated trailer.
type Trailer struct {
	EnrollURL  string
	Ticket     string
	ProjectNum string
	Operator   string
}

type rawTrailer struct {
	V          int      `json:"v"`
	EnrollURL  string   `json:"enroll_url"`
	Ticket     string   `json:"ticket"`
	ProjectNum flexText `json:"project_num"`
	Operator   string   `json:"operator"`
}

// flexText accepts a JSON string or number (the relay may write project_num either way).
type flexText string

func (f *flexText) UnmarshalJSON(b []byte) error {
	var s string
	if json.Unmarshal(b, &s) == nil {
		*f = flexText(s)
		return nil
	}
	var n json.Number
	d := json.NewDecoder(bytes.NewReader(b))
	d.UseNumber()
	if err := d.Decode(&n); err != nil {
		return err
	}
	*f = flexText(n.String())
	return nil
}

// ParseTrailer reads the trailer from the last bytes of a file of the given size. It returns (nil, nil)
// when the file does not end with the magic (an ordinary exe), and an error wrapping ErrBadTrailer when it
// does but the rest is not exactly a valid trailer (strict: magic, length in range, JSON with every field
// present and well formed, nothing else required; unknown JSON fields are ignored).
func ParseTrailer(r io.ReaderAt, size int64) (*Trailer, error) {
	const tail = int64(4 + len(Magic))
	if size < tail {
		return nil, nil
	}
	var end [4 + len(Magic)]byte
	if _, err := r.ReadAt(end[:], size-tail); err != nil {
		return nil, nil // unreadable: not a quick exe
	}
	if string(end[4:]) != Magic {
		return nil, nil
	}
	n := int64(binary.LittleEndian.Uint32(end[:4]))
	if n < 1 || n > MaxTrailerJSON || n > size-tail {
		return nil, fmt.Errorf("%w: length %d", ErrBadTrailer, n)
	}
	buf := make([]byte, n)
	if _, err := r.ReadAt(buf, size-tail-n); err != nil {
		return nil, fmt.Errorf("%w: read: %v", ErrBadTrailer, err)
	}
	var raw rawTrailer
	if err := json.Unmarshal(buf, &raw); err != nil {
		return nil, fmt.Errorf("%w: json: %v", ErrBadTrailer, err)
	}
	if raw.V != trailerVersion {
		return nil, fmt.Errorf("%w: version %d", ErrBadTrailer, raw.V)
	}
	t := &Trailer{
		EnrollURL:  strings.TrimSpace(raw.EnrollURL),
		Ticket:     strings.TrimSpace(raw.Ticket),
		ProjectNum: strings.TrimSpace(string(raw.ProjectNum)),
		Operator:   strings.TrimSpace(raw.Operator),
	}
	switch {
	case t.EnrollURL == "" || len(t.EnrollURL) > maxURLLen || hasControl(t.EnrollURL):
		return nil, fmt.Errorf("%w: enroll_url", ErrBadTrailer)
	case t.Ticket == "" || len(t.Ticket) > maxTicketLen || hasControl(t.Ticket) || strings.ContainsAny(t.Ticket, " \t"):
		return nil, fmt.Errorf("%w: ticket", ErrBadTrailer)
	case t.ProjectNum == "" || len(t.ProjectNum) > 32 || hasControl(t.ProjectNum):
		return nil, fmt.Errorf("%w: project_num", ErrBadTrailer)
	case t.Operator == "" || len([]rune(t.Operator)) > maxOperatorLen || hasControl(t.Operator):
		return nil, fmt.Errorf("%w: operator", ErrBadTrailer)
	}
	return t, nil
}

func hasControl(s string) bool {
	return strings.IndexFunc(s, unicode.IsControl) >= 0
}

// ReadTrailer reads the trailer of the executable at path (os.Executable()).
func ReadTrailer(path string) (*Trailer, error) {
	f, err := os.Open(path)
	if err != nil {
		return nil, nil // cannot even read ourselves: not a quick exe
	}
	defer f.Close()
	st, err := f.Stat()
	if err != nil {
		return nil, nil
	}
	return ParseTrailer(f, st.Size())
}

// Encode builds the trailer bytes for t (the relay does the same in Python; this is the reference and the
// test helper).
func Encode(t Trailer) ([]byte, error) {
	b, err := json.Marshal(map[string]any{
		"v": trailerVersion, "enroll_url": t.EnrollURL, "ticket": t.Ticket,
		"project_num": t.ProjectNum, "operator": t.Operator,
	})
	if err != nil {
		return nil, err
	}
	if len(b) > MaxTrailerJSON {
		return nil, fmt.Errorf("%w: %d bytes", ErrBadTrailer, len(b))
	}
	out := append([]byte(nil), b...)
	out = binary.LittleEndian.AppendUint32(out, uint32(len(b)))
	return append(out, Magic...), nil
}
