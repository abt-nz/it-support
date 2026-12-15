// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package quick

import (
	"bytes"
	"encoding/binary"
	"errors"
	"math/rand"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func goodTrailer() Trailer {
	return Trailer{EnrollURL: "https://support.example.com/support", Ticket: "qk_abcDEF0123456789", ProjectNum: "1901", Operator: "Иван Петров"}
}

// exe builds a fake exe: an MZ-looking body followed by the given tail.
func exe(tail []byte) []byte {
	return append([]byte("MZ\x90\x00 fake exe body \x00\x01\x02"), tail...)
}

func parse(t *testing.T, b []byte) (*Trailer, error) {
	t.Helper()
	return ParseTrailer(bytes.NewReader(b), int64(len(b)))
}

// raw builds JSON + length + magic with an explicit length field (so a lying length can be tested).
func raw(json string, length uint32, magic string) []byte {
	out := []byte(json)
	out = binary.LittleEndian.AppendUint32(out, length)
	return append(out, magic...)
}

func TestTrailerRoundTrip(t *testing.T) {
	want := goodTrailer()
	enc, err := Encode(want)
	if err != nil {
		t.Fatal(err)
	}
	if !bytes.HasSuffix(enc, []byte(Magic)) || len(Magic) != 8 {
		t.Fatalf("trailer does not end with the 8-byte magic: %q", enc[len(enc)-10:])
	}
	// u32 LE length sits right before the magic and equals the JSON length
	n := binary.LittleEndian.Uint32(enc[len(enc)-len(Magic)-4:])
	if int(n) != len(enc)-len(Magic)-4 {
		t.Fatalf("length field %d, JSON is %d bytes", n, len(enc)-len(Magic)-4)
	}
	got, err := parse(t, exe(enc))
	if err != nil || got == nil {
		t.Fatalf("parse: %v %v", got, err)
	}
	if *got != want {
		t.Fatalf("got %+v want %+v", *got, want)
	}
}

func TestTrailerAbsentIsNilNil(t *testing.T) {
	cases := map[string][]byte{
		"empty":               {},
		"tiny":                []byte("MZ"),
		"short":               []byte("ABTQK1"),
		"ordinary exe":        exe(nil),
		"magic prefix only":   exe([]byte("ABTQK1\x00")),
		"magic in the middle": append(append(exe(nil), Magic...), []byte("trailing junk after magic")...),
		"wrong magic version": exe(raw(`{"v":1}`, 7, "ABTQK2\x00\x00")),
		"magic w/o NULs":      exe(raw(`{"v":1}`, 7, "ABTQK1  ")),
	}
	for name, b := range cases {
		t.Run(name, func(t *testing.T) {
			got, err := parse(t, b)
			if got != nil || err != nil {
				t.Fatalf("want (nil,nil), got (%+v,%v)", got, err)
			}
		})
	}
}

func TestTrailerStrictRejections(t *testing.T) {
	long := func(n int) string { return strings.Repeat("a", n) }
	// ok wraps a JSON body with its TRUE length; the length cases below lie on purpose.
	ok := func(js string) []byte { return exe(raw(js, uint32(len(js)), Magic)) }
	const full = `{"v":1,"enroll_url":"https://h/s","ticket":"t","project_num":"1","operator":"o"}`
	cases := map[string][]byte{
		"zero length":             exe(raw(``, 0, Magic)),
		"length beyond file":      raw(`{"v":1}`, 1<<30, Magic),
		"length > max":            ok(long(MaxTrailerJSON + 1)),
		"length lies (too short)": exe(raw(full, 5, Magic)),
		"length lies (too long)":  raw(full, 500, Magic),
		"not json":                ok(`not json at all`),
		"json array":              ok(`[1,2,3]`),
		"truncated json":          ok(`{"v":1,"enroll_url":"https://h`),
		"wrong version":           ok(`{"v":2,"enroll_url":"https://h/s","ticket":"t","project_num":"1","operator":"o"}`),
		"missing version":         ok(`{"enroll_url":"https://h/s","ticket":"t","project_num":"1","operator":"o"}`),
		"missing enroll_url":      ok(`{"v":1,"ticket":"t","project_num":"1","operator":"o"}`),
		"missing ticket":          ok(`{"v":1,"enroll_url":"https://h/s","project_num":"1","operator":"o"}`),
		"missing project_num":     ok(`{"v":1,"enroll_url":"https://h/s","ticket":"t","operator":"o"}`),
		"missing operator":        ok(`{"v":1,"enroll_url":"https://h/s","ticket":"t","project_num":"1"}`),
		"blank operator":          ok(`{"v":1,"enroll_url":"https://h/s","ticket":"t","project_num":"1","operator":"   "}`),
		"ticket with space":       ok(`{"v":1,"enroll_url":"https://h/s","ticket":"a b","project_num":"1","operator":"o"}`),
		"ticket with newline":     ok(`{"v":1,"enroll_url":"https://h/s","ticket":"a\nb","project_num":"1","operator":"o"}`),
		"ticket too long":         ok(`{"v":1,"enroll_url":"https://h/s","ticket":"` + long(257) + `","project_num":"1","operator":"o"}`),
		"url too long":            ok(`{"v":1,"enroll_url":"https://h/` + long(520) + `","ticket":"t","project_num":"1","operator":"o"}`),
		"url with control":        ok(`{"v":1,"enroll_url":"https://h/\u0007","ticket":"t","project_num":"1","operator":"o"}`),
		"operator with control":   ok(`{"v":1,"enroll_url":"https://h/s","ticket":"t","project_num":"1","operator":"o\u0000k"}`),
		"operator too long":       ok(`{"v":1,"enroll_url":"https://h/s","ticket":"t","project_num":"1","operator":"` + strings.Repeat("я", 81) + `"}`),
		"project_num bool":        ok(`{"v":1,"enroll_url":"https://h/s","ticket":"t","project_num":true,"operator":"o"}`),
		"ticket wrong type":       ok(`{"v":1,"enroll_url":"https://h/s","ticket":5,"project_num":"1","operator":"o"}`),
	}
	for name, b := range cases {
		t.Run(name, func(t *testing.T) {
			got, err := parse(t, b)
			if got != nil || !errors.Is(err, ErrBadTrailer) {
				t.Fatalf("want (nil, ErrBadTrailer), got (%+v, %v)", got, err)
			}
		})
	}
}

func TestTrailerAcceptsNumericProjectAndIgnoresUnknownFields(t *testing.T) {
	js := `{"v":1,"enroll_url":" https://h/s ","ticket":" tk ","project_num":1901,"operator":" Ann ","future":{"x":1}}`
	got, err := parse(t, exe(raw(js, uint32(len(js)), Magic)))
	if err != nil || got == nil {
		t.Fatalf("%v %v", got, err)
	}
	want := Trailer{EnrollURL: "https://h/s", Ticket: "tk", ProjectNum: "1901", Operator: "Ann"}
	if *got != want {
		t.Fatalf("got %+v want %+v", *got, want)
	}
}

func TestTrailerMaxSizeBoundary(t *testing.T) {
	// A JSON of exactly MaxTrailerJSON bytes parses; one byte more is refused.
	mk := func(total int) []byte {
		base := `{"v":1,"enroll_url":"https://h/s","ticket":"t","project_num":"1","operator":"o","pad":""}`
		pad := total - len(base)
		js := strings.Replace(base, `"pad":""`, `"pad":"`+strings.Repeat("x", pad)+`"`, 1)
		return exe(raw(js, uint32(len(js)), Magic))
	}
	if got, err := parse(t, mk(MaxTrailerJSON)); err != nil || got == nil {
		t.Fatalf("exactly max: %v %v", got, err)
	}
	if got, err := parse(t, mk(MaxTrailerJSON+1)); got != nil || !errors.Is(err, ErrBadTrailer) {
		t.Fatalf("max+1: %v %v", got, err)
	}
}

func TestEncodeRefusesOversize(t *testing.T) {
	tr := goodTrailer()
	tr.Operator = strings.Repeat("x", MaxTrailerJSON)
	if _, err := Encode(tr); !errors.Is(err, ErrBadTrailer) {
		t.Fatalf("err = %v", err)
	}
}

// The trailer is read from the END only: an earlier copy of the magic or a trailer-shaped blob inside the
// exe body must not be taken.
func TestTrailerOnlyAtEOF(t *testing.T) {
	enc, _ := Encode(goodTrailer())
	b := append(append([]byte("MZ"), enc...), []byte("tail of the exe, not a trailer")...)
	if got, err := parse(t, b); got != nil || err != nil {
		t.Fatalf("a trailer in the middle was taken: %+v %v", got, err)
	}
}

func TestTrailerFuzzNeverPanicsAndNeverInvents(t *testing.T) {
	rng := rand.New(rand.NewSource(1))
	valid, _ := Encode(goodTrailer())
	for i := 0; i < 20000; i++ {
		var b []byte
		switch i % 4 {
		case 0: // pure noise
			b = make([]byte, rng.Intn(200))
			rng.Read(b)
		case 1: // noise + magic at the end
			b = make([]byte, rng.Intn(200))
			rng.Read(b)
			b = append(b, Magic...)
		case 2: // a valid trailer with a few flipped bytes
			b = append([]byte(nil), exe(valid)...)
			for k := 0; k < 1+rng.Intn(4); k++ {
				b[rng.Intn(len(b))] ^= byte(1 + rng.Intn(255))
			}
		case 3: // a valid trailer cut short
			b = exe(valid)
			b = b[:rng.Intn(len(b)+1)]
		}
		got, err := parse(t, b)
		if got != nil && err != nil {
			t.Fatalf("both a trailer and an error for %x", b)
		}
		if err != nil && !errors.Is(err, ErrBadTrailer) {
			t.Fatalf("error does not wrap ErrBadTrailer: %v", err)
		}
		if got != nil {
			// whatever parsed must satisfy the field limits
			if got.Ticket == "" || got.EnrollURL == "" || got.Operator == "" || got.ProjectNum == "" || len(got.Ticket) > maxTicketLen {
				t.Fatalf("invalid trailer accepted: %+v from %x", got, b)
			}
		}
	}
}

func FuzzParseTrailer(f *testing.F) {
	valid, _ := Encode(goodTrailer())
	f.Add(exe(valid))
	f.Add([]byte(Magic))
	f.Add(raw(`{}`, 2, Magic))
	f.Fuzz(func(t *testing.T, b []byte) {
		got, err := ParseTrailer(bytes.NewReader(b), int64(len(b)))
		if got != nil && err != nil {
			t.Fatal("both set")
		}
		if err != nil && !errors.Is(err, ErrBadTrailer) {
			t.Fatalf("unwrapped error %v", err)
		}
	})
}

type shortReader struct{ b []byte }

func (s shortReader) ReadAt(p []byte, off int64) (int, error) {
	return 0, errors.New("io error")
}

func TestTrailerUnreadableIsNotQuick(t *testing.T) {
	if got, err := ParseTrailer(shortReader{}, 1000); got != nil || err != nil {
		t.Fatalf("(%v,%v)", got, err)
	}
}

func TestReadTrailerFromFile(t *testing.T) {
	dir := t.TempDir()
	enc, _ := Encode(goodTrailer())
	with := filepath.Join(dir, "with.exe")
	if err := os.WriteFile(with, exe(enc), 0o600); err != nil {
		t.Fatal(err)
	}
	if got, err := ReadTrailer(with); err != nil || got == nil || got.Ticket != goodTrailer().Ticket {
		t.Fatalf("with: %v %v", got, err)
	}
	without := filepath.Join(dir, "without.exe")
	_ = os.WriteFile(without, exe(nil), 0o600)
	if got, err := ReadTrailer(without); got != nil || err != nil {
		t.Fatalf("without: %v %v", got, err)
	}
	if got, err := ReadTrailer(filepath.Join(dir, "missing.exe")); got != nil || err != nil {
		t.Fatalf("missing: %v %v", got, err)
	}
	bad := filepath.Join(dir, "bad.exe")
	_ = os.WriteFile(bad, exe(raw(`{"v":1}`, 7, Magic)), 0o600)
	if got, err := ReadTrailer(bad); got != nil || !errors.Is(err, ErrBadTrailer) {
		t.Fatalf("bad: %v %v", got, err)
	}
}

// The binary the test runs from is an ordinary exe: ReadTrailer(os.Executable()) must say "not quick".
func TestOwnBinaryIsNotQuick(t *testing.T) {
	self, err := os.Executable()
	if err != nil {
		t.Skip(err)
	}
	if got, err := ReadTrailer(self); got != nil || err != nil {
		t.Fatalf("(%v,%v)", got, err)
	}
}
