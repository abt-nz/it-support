// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package ops

import (
	"bytes"
	"io"
	"runtime"
	"strings"
	"testing"
	"unicode/utf8"
)

// injectOEM replaces the OEM code page decoder for one test.
func injectOEM(t *testing.T, f func([]byte, bool) ([]byte, bool)) {
	t.Helper()
	old := oemDecode
	oemDecode = f
	t.Cleanup(func() { oemDecode = old })
}

// cp866 decodes the letters of code page 866; anything else above ASCII is '?'.
func cp866(p []byte, _ bool) ([]byte, bool) {
	out := []byte{}
	for _, b := range p {
		switch {
		case b < 0x80:
			out = append(out, b)
		case b <= 0xAF:
			out = utf8.AppendRune(out, 0x410+rune(b-0x80))
		case b >= 0xE0 && b <= 0xEF:
			out = utf8.AppendRune(out, 0x440+rune(b-0xE0))
		default:
			out = append(out, '?')
		}
	}
	return out, true
}

// toCP866 encodes ASCII and the Russian letters А..я.
func toCP866(s string) []byte {
	out := []byte{}
	for _, r := range s {
		switch {
		case r < 0x80:
			out = append(out, byte(r))
		case r >= 0x410 && r <= 0x43F:
			out = append(out, byte(0x80+r-0x410))
		case r >= 0x440 && r <= 0x44F:
			out = append(out, byte(0xE0+r-0x440))
		default:
			panic("toCP866: " + string(r))
		}
	}
	return out
}

// multiByte is a made-up multi-byte code page: 0x81 starts a character of two
// bytes, 0x90 one of four, 0xFF is never valid. Strict decoding fails on a cut
// or invalid character, as the Windows one does.
func multiByte(p []byte, strict bool) ([]byte, bool) {
	out := []byte{}
	for i := 0; i < len(p); {
		n := 1
		switch p[i] {
		case 0x81:
			n = 2
		case 0x90:
			n = 4
		}
		if i+n > len(p) || p[i] == 0xFF {
			if strict {
				return nil, false
			}
			out = append(out, '?')
			i++
			continue
		}
		switch n {
		case 1:
			out = append(out, p[i])
		case 2:
			out = utf8.AppendRune(out, 0x4E00+rune(p[i+1]))
		case 4:
			out = utf8.AppendRune(out, 0x20000+rune(p[i+3]))
		}
		i += n
	}
	return out, true
}

type clmPipe struct {
	t         *testing.T
	out, errb bytes.Buffer
	o         *clmStdout
	e         *clmStderr
}

const pipeCommand = "Get-Item x"

func newCLMPipe(t *testing.T) *clmPipe {
	t.Helper()
	p := &clmPipe{t: t}
	p.o, p.e = newCLMWriters(pipeCommand, &p.out, &p.errb)
	return p
}

func (p *clmPipe) write(w io.Writer, b []byte) {
	p.t.Helper()
	if n, err := w.Write(b); n != len(b) || err != nil {
		p.t.Fatalf("Write(%d bytes) = %d, %v", len(b), n, err)
	}
}

func (p *clmPipe) flush() { p.o.flush(); p.e.flush() }

// enterCLM feeds the mark, as the wrapper prints it in Constrained Language Mode.
func (p *clmPipe) enterCLM() {
	p.t.Helper()
	p.write(p.o, []byte(clmMark(pipeCommand)+"\n"))
}

// chunkings are s whole, byte by byte and cut in two at every place.
func chunkings(s []byte) [][][]byte {
	var single [][]byte
	for i := range s {
		single = append(single, s[i:i+1])
	}
	all := [][][]byte{{s}, single}
	for i := 1; i < len(s); i++ {
		all = append(all, [][]byte{s[:i], s[i:]})
	}
	return all
}

func TestCLMFullModePassesEveryByte(t *testing.T) {
	injectOEM(t, cp866) // any decoding would show
	mark := clmMark(pipeCommand)
	inputs := map[string]string{
		"text":             "hello\r\nworld\n",
		"invalid utf-8":    "\x80\x81\xff\xfe\x00\xc3",
		"0x1E only":        "\x1e",
		"0x1E text":        "\x1e\x80 record",
		"wrong hash":       "\x1esup-clm 0000000000000000\n\x80\x81",
		"other command":    clmMark("other") + "\r\n\x80",
		"mark not first":   "x" + mark + "\n\x80",
		"mark, no newline": mark + "x\n\x80",
		"mark, CR, text":   mark + "\rx\x80",
		"blank then mark":  "\n" + mark + "\n\x80",
		"clixml":           "#< CLIXML\r\n<Objs Version=\"1.1.0.1\" xmlns=\"http://schemas.microsoft.com/powershell/2004/04\"><S S=\"Error\">a_x000D_</S></Objs>\x80",
		"angle and hash":   "a <",
		"hash":             "#",
	}
	for name, in := range inputs {
		for _, chunks := range [][][]byte{chunkings([]byte(in))[0], chunkings([]byte(in))[1]} {
			p := newCLMPipe(t)
			for _, c := range chunks {
				p.write(p.o, c)
			}
			var sent []byte
			for _, c := range chunks {
				p.write(p.e, c)
				sent = append(sent, c...)
				if !bytes.Equal(p.errb.Bytes(), sent) { // stderr is never held outside CLM
					t.Fatalf("%s: stderr %q after writing %q", name, p.errb.String(), sent)
				}
			}
			p.flush()
			if p.out.String() != in || p.errb.String() != in {
				t.Errorf("%s (%d chunks): stdout %q stderr %q, want %q", name, len(chunks), p.out.String(), p.errb.String(), in)
			}
		}
	}
}

func TestCLMStdoutMarkPrefixIsHeldUntilFlush(t *testing.T) {
	mark := clmMark(pipeCommand)
	prefixes := []string{mark + "\r"}
	for i := 1; i <= len(mark); i++ {
		prefixes = append(prefixes, mark[:i])
	}
	for _, in := range prefixes {
		p := newCLMPipe(t)
		p.write(p.o, []byte(in))
		if p.out.Len() != 0 {
			t.Fatalf("%q was passed on before it could be told from the mark", in)
		}
		p.o.flush()
		if p.out.String() != in {
			t.Errorf("flush gave %q, want %q", p.out.String(), in)
		}
	}
}

func TestCLMStdoutFirstDifferenceReleasesAtOnce(t *testing.T) {
	mark := clmMark(pipeCommand)
	p := newCLMPipe(t)
	p.write(p.o, []byte(mark[:5]))
	p.write(p.o, []byte("X"))
	if p.out.String() != mark[:5]+"X" {
		t.Fatalf("stdout %q", p.out.String())
	}
	// decided for good: a later mark is ordinary output
	p.write(p.o, []byte("\n"+mark+"\n"))
	if p.out.String() != mark[:5]+"X\n"+mark+"\n" {
		t.Fatalf("stdout %q", p.out.String())
	}
}

func TestCLMMarkRemovedAndOutputDecoded(t *testing.T) {
	injectOEM(t, cp866)
	for _, nl := range []string{"\n", "\r\n"} {
		full := append([]byte(clmMark(pipeCommand)+nl), toCP866("Привет, мир\r\n")...)
		for _, chunks := range chunkings(full) {
			p := newCLMPipe(t)
			for _, c := range chunks {
				p.write(p.o, c)
			}
			p.write(p.e, toCP866("Ошибка\n"))
			p.flush()
			if p.out.String() != "Привет, мир\r\n" || p.errb.String() != "Ошибка\n" {
				t.Fatalf("nl %q, %d chunks, first %q: stdout %q stderr %q", nl, len(chunks), chunks[0], p.out.String(), p.errb.String())
			}
		}
		p := newCLMPipe(t)
		p.write(p.o, []byte(clmMark(pipeCommand)+nl))
		p.write(p.e, toCP866("да"))
		p.flush()
		if p.out.Len() != 0 || p.errb.String() != "да" {
			t.Errorf("mark alone (%q): stdout %q stderr %q", nl, p.out.String(), p.errb.String())
		}
	}
}

func TestCLMStderrBeforeTheMarkStaysRaw(t *testing.T) {
	injectOEM(t, cp866)
	p := newCLMPipe(t)
	p.write(p.e, []byte("\x80|"))
	if p.errb.String() != "\x80|" {
		t.Fatalf("stderr %q", p.errb.String())
	}
	p.enterCLM()
	p.write(p.e, []byte("\x80"))
	p.flush()
	if p.errb.String() != "\x80|А" {
		t.Fatalf("stderr %q", p.errb.String())
	}
}

func TestCLMMultiByteCharactersSplitAcrossWrites(t *testing.T) {
	injectOEM(t, multiByte)
	in := []byte("a\x81\x41\x81\x42b\x90\x41\x42\x43c")
	decoded, _ := multiByte(in, true)
	want := string(decoded)
	for _, chunks := range chunkings(in) {
		p := newCLMPipe(t)
		p.enterCLM()
		for _, c := range chunks {
			p.write(p.o, c)
			p.write(p.e, c)
			// no half character is ever decoded
			if !strings.HasPrefix(want, p.out.String()) || !strings.HasPrefix(want, p.errb.String()) {
				t.Fatalf("after %q of %d chunks: stdout %q stderr %q", c, len(chunks), p.out.String(), p.errb.String())
			}
		}
		p.flush()
		if p.out.String() != want || p.errb.String() != want {
			t.Fatalf("%d chunks, first %q: stdout %q stderr %q, want %q", len(chunks), chunks[0], p.out.String(), p.errb.String(), want)
		}
	}
}

func TestCLMCutOrInvalidBytesAreNotLost(t *testing.T) {
	injectOEM(t, multiByte)
	p := newCLMPipe(t)
	p.enterCLM()
	p.write(p.o, []byte("ok\x81"))
	p.write(p.e, []byte("ok\x81"))
	if p.out.String() != "ok" || p.errb.String() != "ok" {
		t.Fatalf("before flush: stdout %q stderr %q", p.out.String(), p.errb.String())
	}
	p.flush()
	if p.out.String() != "ok?" || p.errb.String() != "ok?" {
		t.Fatalf("after flush: stdout %q stderr %q", p.out.String(), p.errb.String())
	}
	// a late write (a background program) still arrives
	p.write(p.o, []byte(" late"))
	p.write(p.e, []byte(" late"))
	p.flush()
	if p.out.String() != "ok? late" || p.errb.String() != "ok? late" {
		t.Fatalf("after a late write: stdout %q stderr %q", p.out.String(), p.errb.String())
	}

	p = newCLMPipe(t)
	p.enterCLM()
	p.write(p.o, []byte("abc\xffdefghij"))
	p.flush()
	if p.out.String() != "abc?defghij" {
		t.Fatalf("stdout %q", p.out.String())
	}
}

func TestCLMSystemDecoderOffWindowsIsIdentity(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("uses the OEM code page there")
	}
	for _, strict := range []bool{true, false} {
		if got, ok := systemOEMDecode([]byte("\x80\xffa"), strict); !ok || string(got) != "\x80\xffa" {
			t.Errorf("strict=%v: %q %v", strict, got, ok)
		}
	}
}
